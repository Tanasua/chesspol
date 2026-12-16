"""Kilka głosów na język (decyzja właściciela 16.12.2026): każdy odcinek czyta inny lektor, żeby kanał nie brzmiał
jednostajnie. Pierwszy w puli — głos z sekretu ELEVENLABS_VOICE_ID_<JĘZYK> (jak dotąd), dalej głosy z biblioteki
ElevenLabs (profesjonalne, natywne). Wybór stały dla odcinka (hash id partii), więc cache TTS działa.

Głos z biblioteki, którego nie ma w "My Voices" konta, dodajemy automatycznie (GET /v1/shared-voices -> POST
/v1/voices/add/{public_owner_id}/{voice_id}); gdy się nie uda — wracamy do głosu z sekretu.
"""
from __future__ import annotations

import hashlib
import os

import requests

API = "https://api.elevenlabs.io/v1"

# kod kanału -> [(voice_id, nazwa w bibliotece)]; dobór 16.12.2026 (narracja/edukacja, najczęściej używane)
LIBRARY = {
    "pl": [("H5xTcsAIeS5RAykjz57a", "Alex - Professional Narration Polish"),
           ("N0GCuK2B0qwWozQNTS8F", "Magdalena | PL"),
           ("g8ZOdhoD9R6eYKPTjKbE", "Tomasz Zborek")],
    "en": [("MFZUKuGQUsGJPQjTS4wC", "Warm, Grounded Storyteller"),
           ("G17SuINrv2H9FC6nvetn", "Christopher - Smooth, calm and very English"),
           ("ZF6FPAbjXT4488VcRRnw", "Amelia - young and enthusiastic")],
    "hi": [("FmBhnvP58BK0vz65OOj7", "Viraj - Energetic & Clear Hindi Narrator"),
           ("zgqefOY5FPQ3bB7OZTVR", "Niraj - Hindi Narrator"),
           ("1qEiC6qsybMkmnNdVMbK", "Monika Sogam - Hindi Modulated Voice")],
    "uk": [("Ntd0iVwICtUtA6Fvx27M", "Evgeniy Shevchenko - Professional Voiceover"),
           ("0ZQZuw8Sn4cU0rN1Tm2K", "Yaroslava"),
           ("TEyBWD5tAHAWqAGEv6yI", "Yevhen Professional")],
    "ru": [("ogi2DyUAKJb7CEdqqvlU", "Stanislav"),
           ("TUQNWEvVPBLzMBSVDPUA", "Alex Bell - News Broadcasting / Multilingual"),
           ("ymDCYd8puC7gYjxIamPt", "TatanaLuke")],
    "tr": [("DpEiQMnL9WxMsymCsjPY", "Emrullah"),
           ("uvU9jrgGLWNPeNA4NgNT", "İrem - Professional Female Voice for Global Multilingual Projects"),
           ("mF7tIc9VLrznhGooGjaT", "Seyfullah Kartal")],
    # "de": kanał wstrzymany 16.12.2026 (stary kanał niemiecki to teraz newsowy DREI MINUTEN)
}


def pool(code: str, default: str) -> list:
    """[(voice_id, nazwa|None)] — głos z sekretu + biblioteka (bez duplikatów). VOICE_ROTATION=0 wyłącza rotację."""
    items = [(default, None)] if default else []
    if os.environ.get("VOICE_ROTATION", "1") != "0":
        items += [v for v in LIBRARY.get(code, []) if v[0] != default]
    return items


def pick(code: str, episode_key: str, default: str) -> tuple:
    p = pool(code, default)
    if not p:
        return default, None
    n = int(hashlib.sha256(f"{code}:{episode_key}".encode()).hexdigest(), 16)
    return p[n % len(p)]


def ensure(voice_id: str, name: str | None, api_key: str) -> bool:
    """Czy głos jest dostępny na koncie; głos z biblioteki dodaje do "My Voices". Błędy -> False (bez wyjątku)."""
    h = {"xi-api-key": api_key}
    try:
        if requests.get(f"{API}/voices/{voice_id}", headers=h, timeout=30).status_code == 200:
            return True
        if not name:
            return False
        r = requests.get(f"{API}/shared-voices", headers=h, timeout=30,
                         params={"search": name, "page_size": 50})
        owner = next((v.get("public_owner_id") for v in (r.json().get("voices") or [])
                      if v.get("voice_id") == voice_id), None) if r.ok else None
        if not owner:
            return False
        r = requests.post(f"{API}/voices/add/{owner}/{voice_id}", headers=h, json={"new_name": name[:40]}, timeout=60)
        return r.ok
    except Exception as e:  # noqa: BLE001
        print(f"::warning::Głos {voice_id}: {e.__class__.__name__}: {str(e)[:150]}")
        return False


def choose(code: str, episode_key: str, default: str) -> str:
    """Głos dla odcinka: z rotacji, a gdy niedostępny — głos z sekretu."""
    vid, name = pick(code, episode_key, default)
    key = os.environ.get("ELEVENLABS_API_KEY", "")
    if vid == default or not key:
        return default or vid
    if ensure(vid, name, key):
        print(f"Lektor: {name} ({vid})")
        return vid
    print(f"::warning::Głos z biblioteki {name} ({vid}) niedostępny — zostaje głos z sekretu")
    return default
