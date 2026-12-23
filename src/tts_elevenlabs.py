"""Klient ElevenLabs TTS (POST /v1/text-to-speech/{voice_id}/with-timestamps) z cache na dysku.

API zwraca czasy znaków (alignment); składamy z nich czasy słów w tym samym formacie
co tts_inworld.TTSResult, więc reszta potoku (dopasowanie markerów, render) jest wspólna.

Zmienne: ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID, ELEVENLABS_MODEL (domyślnie eleven_multilingual_v2).
NIE zweryfikowane na prawdziwym kluczu w środowisku deweloperskim — format odpowiedzi według dokumentacji.
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path

import requests

from tts_inworld import TTSRequestError, TTSResult, _probe_duration

API_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
DEFAULT_MODEL = os.environ.get("ELEVENLABS_MODEL") or "eleven_multilingual_v2"  # decyzja właściciela 19.10.2026 (po porównaniu z flash)
OUTPUT_FORMAT = "mp3_44100_128"
# pauza po zdaniu robiona przez sam głos (tag SSML <break>, obsługiwany przez multilingual v2 / flash v2.5) —
# z naturalnym oddechem, bez cięcia nagrania (decyzja właściciela 19.10.2026); 0 = bez tagów
SENTENCE_BREAK = float(os.environ.get("SENTENCE_PAUSE", "0.5"))
SENTENCE_RE = re.compile(r"([.!?…][\"'»”)\]]*)(\s+)(?=\S)")
BREAK_RE = re.compile(r"<break\b[^>]*/>")


def with_breaks(text: str) -> str:
    """'Zdanie. Następne' -> 'Zdanie. <break time="0.5s" /> Następne' (bez tagu po ostatnim zdaniu)."""
    if SENTENCE_BREAK <= 0:
        return text
    return SENTENCE_RE.sub(lambda m: f'{m.group(1)} <break time="{SENTENCE_BREAK:g}s" />{m.group(2)}', text)


def strip_break_chars(alignment: dict) -> dict:
    """Gdyby API oddało znaki tagu <break> w alignment — usuwamy je, żeby słowa zgadzały się z tekstem."""
    chars = alignment.get("characters") or []
    joined = "".join(chars)
    spans = [m.span() for m in BREAK_RE.finditer(joined)]
    if not spans:
        return alignment
    drop = {i for a, b in spans for i in range(a, b)}
    keep = [i for i in range(len(chars)) if i not in drop]
    return {k: [alignment[k][i] for i in keep] for k in
            ("characters", "character_start_times_seconds", "character_end_times_seconds") if k in alignment}


def words_from_alignment(alignment: dict) -> tuple[list, list, list]:
    """Znaki z czasami -> (słowa, starty, końce). Słowo = ciąg znaków bez białych znaków."""
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    words, ws, we = [], [], []
    cur, cur_s, cur_e = "", None, None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                words.append(cur), ws.append(cur_s), we.append(cur_e)
            cur, cur_s = "", None
            continue
        if not cur:
            cur_s = s
        cur += ch
        cur_e = e
    if cur:
        words.append(cur), ws.append(cur_s), we.append(cur_e)
    return words, ws, we


FALLBACK_MODEL = "eleven_multilingual_v2"


HISTORY_URL = "https://api.elevenlabs.io/v1/history"


def _find_history_ids(headers, text: str, voice_id: str, since: float) -> list[str]:
    """Wpisy historii z tym tekstem (albo z tym głosem, utworzone od `since`) — gdy API nie dało history-item-id."""
    try:
        resp = requests.get(HISTORY_URL, params={"page_size": 20, "voice_id": voice_id},
                            headers=headers, timeout=30)
        if resp.status_code != 200:
            print(f"::warning::Historia ElevenLabs: lista HTTP {resp.status_code}: {resp.text[:200]}")
            return []
        items = resp.json().get("history") or []
    except Exception as e:  # noqa: BLE001
        print(f"::warning::Historia ElevenLabs: lista {e.__class__.__name__}")
        return []
    same_text = [it["history_item_id"] for it in items
                 if it.get("history_item_id") and (it.get("text") or "").strip() == text.strip()]
    if same_text:
        return same_text
    return [it["history_item_id"] for it in items
            if it.get("history_item_id") and (it.get("date_unix") or 0) >= since - 5]


_PENDING: list[tuple[str, dict]] = []  # (history_item_id, headers) — usuwane przy wyjściu z procesu


def _delete_ids(ids, headers) -> list[str]:
    """Usuwa wpisy; zwraca te, które dały 404 (jeszcze ich nie ma w historii)."""
    missing = []
    for item_id in ids:
        try:
            resp = requests.delete(f"{HISTORY_URL}/{item_id}", headers=headers, timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"::warning::Historia ElevenLabs: usuwanie {e.__class__.__name__}")
            continue
        if resp.status_code == 404:
            missing.append(item_id)
        elif resp.status_code not in (200, 204):
            print(f"::warning::Historia ElevenLabs: usuwanie HTTP {resp.status_code}: {resp.text[:200]}")
    return missing


def _flush_pending() -> None:
    """23.12.2026: DELETE zaraz po generacji dawał 404 history_item_not_found — wpis pojawia się z opóźnieniem.
    Dlatego id zbieramy i usuwamy na końcu procesu (po całym odcinku), z kilkoma ponowieniami."""
    if not _PENDING:
        return
    headers = _PENDING[0][1]
    left = [i for i, _ in _PENDING]
    for wait in (0, 10, 30, 60):
        time.sleep(wait)
        left = _delete_ids(left, headers)
        if not left:
            break
    print(f"Historia ElevenLabs: usunięto {len(_PENDING) - len(left)} z {len(_PENDING)} nagrań")
    if left:
        print(f"::warning::Historia ElevenLabs: {len(left)} nagrań nie pojawiło się w historii (404) — nic do usunięcia")
    _PENDING.clear()


atexit.register(_flush_pending)


def _delete_history(r, headers, text: str = "", voice_id: str = "", since: float = 0.0) -> None:
    """Usuwa wygenerowane nagranie z historii ElevenLabs (decyzja właściciela 16.12.2026, potwierdzona 23.12.2026:
    po generacji nic nie zostaje w kabinecie). Plik jest już w odpowiedzi i w cache. Błąd nie przerywa odcinka,
    ale każde niepowodzenie jest widoczne jako ::warning:: w logu. KEEP_TTS_HISTORY=1 wyłącza.
    Samo usuwanie odbywa się na końcu procesu (_flush_pending)."""
    if os.environ.get("KEEP_TTS_HISTORY") == "1":
        return
    hid = r.headers.get("history-item-id")
    ids = [hid] if hid else []
    if not ids and voice_id:
        for wait in (0, 3, 8):  # historia bywa zapisywana z opóźnieniem
            time.sleep(wait)
            ids = _find_history_ids(headers, text, voice_id, since)
            if ids:
                break
    if not ids:
        print("::warning::Historia ElevenLabs: nie znaleziono wpisu do usunięcia")
        return
    _PENDING.extend((i, dict(headers)) for i in ids)


def synthesize(text: str, cache_dir: Path, voice_id: str, model: str = DEFAULT_MODEL,
               retries: int = 3) -> TTSResult:
    """Jak _synthesize; gdy tańszy model odrzuci żądanie albo nie zwróci alignment — ten sam tekst na FALLBACK_MODEL."""
    try:
        return _synthesize(text, cache_dir, voice_id, model, retries)
    except (TTSRequestError, RuntimeError) as e:
        if model == FALLBACK_MODEL or not ("model" in str(e).lower() or "alignment" in str(e)):
            raise
        print(f"::warning::ElevenLabs {model}: {str(e)[:200]} — powtarzam na {FALLBACK_MODEL}")
        return _synthesize(text, cache_dir, voice_id, FALLBACK_MODEL, retries)


def _synthesize(text: str, cache_dir: Path, voice_id: str, model: str, retries: int) -> TTSResult:
    api_key = os.environ.get("ELEVENLABS_API_KEY")
    if not api_key:
        raise RuntimeError("Brak ELEVENLABS_API_KEY")

    cache_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(["elevenlabs", with_breaks(text), voice_id, model]).encode()).hexdigest()[:16]
    audio_path = cache_dir / f"el_{key}.mp3"
    meta_path = cache_dir / f"el_{key}.json"

    if not (audio_path.exists() and meta_path.exists()):
        body = {"text": with_breaks(text), "model_id": model}
        headers = {"xi-api-key": api_key, "Content-Type": "application/json"}
        url = API_URL.format(voice_id=voice_id)
        last_err = None
        for attempt in range(retries):
            try:
                started = time.time()
                r = requests.post(url, params={"output_format": OUTPUT_FORMAT}, json=body,
                                  headers=headers, timeout=180)
                if r.status_code == 429 or r.status_code >= 500:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
                if r.status_code >= 400:  # zły klucz, głos, brak środków — ponawianie nic nie da
                    raise TTSRequestError(f"HTTP {r.status_code}: {r.text[:500]} (voice_id={voice_id!r}, model={model!r})")
                data = r.json()
                _delete_history(r, headers, body["text"], voice_id, started)
                break
            except TTSRequestError:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(2 ** (attempt + 1))
        else:
            raise RuntimeError(f"ElevenLabs TTS nie odpowiedział: {last_err}")

        words, starts, ends = words_from_alignment(strip_break_chars(data.get("alignment") or {}))
        if not words:
            raise RuntimeError("Odpowiedź ElevenLabs bez alignment — synchronizacja niemożliwa")
        audio_path.write_bytes(base64.b64decode(data["audio_base64"]))
        meta_path.write_text(json.dumps({"words": words, "starts": starts, "ends": ends},
                                        ensure_ascii=False), encoding="utf-8")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return TTSResult(audio_path, _probe_duration(audio_path), meta["words"], meta["starts"], meta["ends"])
