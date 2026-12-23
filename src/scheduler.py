"""Autopublikacja: co INTERVAL_DAYS dni o PUBLISH_HOUR (strefa PUBLISH_TZ).

Uruchamiany codziennie (GitHub Actions). Utrzymuje BUFFER zaplanowanych odcinków
w przyszłości: bierze następną gotową partię z catalog/games.json, w razie potrzeby
generuje scenariusz (script_gen.py), renderuje (main.py) i wgrywa na YouTube jako
prywatny z publishAt (PUBLISH_MODE=youtube) albo — domyślnie (PUBLISH_MODE=manual) — robi paczkę
do ręcznego uploadu: wideo, okładka, tytuł, opis, tagi i planowana data (src/deliver.py:
out/packages/, GitHub Release, opcjonalnie Telegram).

Partia jest gotowa, gdy: games/<id>.pgn istnieje, pgn_verified == true, disputed != true.

  python src/scheduler.py --plan        # co i kiedy zostanie opublikowane, bez zmian
  python src/scheduler.py               # jeden krok (max MAX_PER_RUN odcinków)
  python src/scheduler.py --no-upload   # wszystko poza uploadem (test)
  python src/scheduler.py --dry-tts     # jak --no-upload, ale bez TTS (cisza)
  CHANNEL=de python src/scheduler.py    # kanał niemiecki: kolejność n_de, state/schedule_de.json, scripts_de/

Kanały (src/lang.py) mają wspólny katalog, ale każdy własną kolejność, stan i scenariusze.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lang import NATIONAL, L, field_, moves_word  # noqa: E402
from phrases import title_hook_for  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
CATALOG = ROOT / "catalog" / "games.json"
STATE = L.state

TZ = ZoneInfo(os.environ.get("PUBLISH_TZ") or L.tz)
PUBLISH_HOUR = int(os.environ.get("PUBLISH_HOUR", "10"))
INTERVAL_DAYS = int(os.environ.get("INTERVAL_DAYS", "1"))  # 1: każdy dozwolony dzień (wt/czw/sob/nd)
BUFFER = int(os.environ.get("BUFFER", "2"))            # ile odcinków trzymać zaplanowanych naprzód
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "1"))
MODERN_YEAR = int(os.environ.get("GAP_MODERN_YEAR", "2010"))  # "współczesna" partia do wypełnienia dziury
# dni publikacji (0 = pon): wt, czw, sob, nd — "praktycznie co drugi dzień" (decyzja właściciela 19.10.2026)
# z 16.12.2026: raz w tygodniu, w sobotę (różna pora — _evening), rubryki rotują co tydzień (rubric_of)
PUBLISH_DAYS = {int(x) for x in os.environ.get("PUBLISH_DAYS", "5").split(",") if x.strip()}
PUBLISH_WINDOW = os.environ.get("PUBLISH_WINDOW", "18:00-21:30")  # okno wieczorne, czas lokalny kanału
PUBLISH_RANDOM = os.environ.get("PUBLISH_RANDOM", "1") != "0"
MIN_LEAD = timedelta(hours=int(os.environ.get("MIN_LEAD_HOURS", "6")))  # zapas na przetworzenie przez YouTube
LOW_QUEUE_WARN = 3
PUBLISH_NOW = os.environ.get("PUBLISH_NOW", "").lower() == "true"  # pierwszy odcinek runu — publicznie od razu
MODE = os.environ.get("PUBLISH_MODE", "manual")  # manual: paczka do ręcznego uploadu; youtube: upload z publishAt


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _evening(day: date) -> time:
    """Losowa (ale powtarzalna: kanał + dzień) godzina wieczorna z okna PUBLISH_WINDOW, co 5 minut —
    każdy kanał i dzień o innej porze (decyzja właściciela 19.10.2026)."""
    import hashlib

    a, b = (int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in PUBLISH_WINDOW.split("-"))
    n = int(hashlib.sha256(f"{L.code}-{day.isoformat()}".encode()).hexdigest(), 16)
    m = a + (n % ((b - a) // 5 + 1)) * 5
    return time(m // 60, m % 60)


def allowed(day: date) -> bool:
    return day.weekday() in PUBLISH_DAYS


def slot_at(day: date) -> datetime:
    """Termin publikacji danego dnia w UTC: losowy wieczór (PUBLISH_RANDOM=1, domyślnie) albo PUBLISH_HOUR."""
    t = _evening(day) if PUBLISH_RANDOM else time(PUBLISH_HOUR)
    return datetime.combine(day, t, tzinfo=TZ).astimezone(timezone.utc)


def start_day(now: datetime, first_day: date | None) -> date:
    """Pierwszy dzień, na który da się jeszcze zaplanować odcinek (zapas MIN_LEAD, nie przed first_day)."""
    earliest = now + MIN_LEAD
    day = max(earliest.astimezone(TZ).date(), first_day) if first_day else earliest.astimezone(TZ).date()
    while slot_at(day) < earliest or not allowed(day):
        day += timedelta(days=1)
    return day


# RUBRYKI WG DNIA (decyzja właściciela 19.10.2026): wt — historia, czw — gwiazda kraju kanału, sob — świeży turniej
# (nowość z Lichess, src/news_watch.py), nd — topowy szachista współczesności. Dni spoza mapy: rubryka "history".
RUBRIC_DAYS = {1: "history", 3: "national", 5: "news", 6: "top"}
DAILY = ("history", "national", "top")  # dni, które wypełnia codzienny scheduler; sobota czeka na nowość
NEWS_FALLBACK = timedelta(hours=int(os.environ.get("NEWS_FALLBACK_HOURS", "24")))  # sobota bez nowości -> zastępstwo
# "topowy szachista współczesności" — wybór redakcyjny (media/ranking), nie twierdzenie o aktualnym rankingu FIDE
TOP_RE = re.compile(r"Carlsen|Nakamura|Caruana|Gukesh|Praggnanandhaa|Firouzja|Erigaisi|Nepomniachtchi|\bDing\b|"
                    r"Abdusattorov|Wesley So|\bSo, W|Giri|Keymer|Anand|Kramnik|Aronian|Karjakin|Duda", re.I)


# RUBRYKI WG TYGODNIA (decyzja właściciela 16.12.2026): jeden odcinek na tydzień, co tydzień inna rubryka —
# historia, gwiazda kraju, świeży turniej, topowy szachista. RUBRIC_BY_WEEK=0 przywraca rubryki wg dnia.
WEEK_ROTATION = ("history", "national", "news", "top")
RUBRIC_BY_WEEK = os.environ.get("RUBRIC_BY_WEEK", "1") != "0"


def rubric_of(day: date) -> str:
    if RUBRIC_BY_WEEK:
        return WEEK_ROTATION[(day.toordinal() // 7) % len(WEEK_ROTATION)]  # ciągły licznik tygodni (bez skoku 53->1)
    return RUBRIC_DAYS.get(day.weekday(), "history")


def next_slot(episodes: list, now: datetime, first_day: date | None,
              rubrics: tuple | None = None) -> tuple[datetime, bool]:
    """Najbliższy wolny termin (co INTERVAL_DAYS dni; tylko dni z rubrykami `rubrics`, gdy podane)
    i czy to dziura przed ostatnim zaplanowanym odcinkiem.
    Dzień jest wolny, gdy żaden odcinek nie stoi bliżej niż INTERVAL_DAYS (przy 1 — po prostu inny dzień).
    """
    booked = sorted(datetime.fromisoformat(e["publish_at"]).astimezone(TZ).date() for e in episodes)
    day = start_day(now, first_day)
    while (not allowed(day) or (rubrics and rubric_of(day) not in rubrics)
           or any(abs((day - b).days) < INTERVAL_DAYS for b in booked)):
        day += timedelta(days=1)
    return slot_at(day), bool(booked) and day < booked[-1]


def ready(game: dict) -> bool:
    return (bool(game.get("pgn_verified")) and not game.get("disputed")
            and (ROOT / "games" / f"{game['id']}.pgn").exists())


def queue(catalog: dict, episodes: list) -> list:
    done = {e["id"] for e in episodes}
    games = [g for g in catalog["games"] if isinstance(g.get(L.order_key), int)]
    return [g for g in sorted(games, key=lambda g: g[L.order_key]) if g["id"] not in done and ready(g)]


WEEKDAYS_UK = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def when_uk(dt: datetime) -> str:
    """Data publikacji dla właściciela, po ukraińsku: 'пт, 02.10.2026 о 10:00 (за Києвом)'."""
    loc = dt.astimezone(TZ)
    if TZ.key == "Europe/Kyiv":
        return f"{WEEKDAYS_UK[loc.weekday()]}, {loc:%d.%m.%Y} о {loc:%H:%M} (за Києвом)"
    kyiv = dt.astimezone(ZoneInfo("Europe/Kyiv"))  # канал для іншого ринку: місцевий час + київський
    city = {"America/New_York": "Нью-Йорком", "Europe/Berlin": "Берліном", "Europe/Warsaw": "Варшавою",
            "Asia/Kolkata": "Колкатою", "Europe/Moscow": "Москвою", "Europe/Istanbul": "Стамбулом"}.get(TZ.key, TZ.key)
    return (f"{WEEKDAYS_UK[loc.weekday()]}, {loc:%d.%m.%Y} о {loc:%H:%M} (за {city}) = "
            f"{WEEKDAYS_UK[kyiv.weekday()]} {kyiv:%H:%M} за Києвом")


def national_queue(national: dict, episodes: list) -> list:
    """Rubryka krajowa: partie najsłynniejszych szachistów kraju kanału (catalog/national_<kraj>.json, pole n)."""
    done = {e["id"] for e in episodes}
    return [g for g in sorted(national.get("games", []), key=lambda g: g.get("n", 999))
            if g["id"] not in done and ready(g)]


def home(game: dict) -> bool:
    """Czy gra gracz z kraju kanału (assets/players/countries.json, kraj w roku partii)."""
    import countries
    want = L.country or L.code
    return any(countries.country(game[s], game.get("year")) == want for s in ("white", "black"))


def top_queue(q: list, nq: list) -> list:
    """Rubryka "top": współczesne (rok >= MODERN_YEAR) partie czołówki z katalogu głównego i krajowego, najnowsze najpierw."""
    games = {g["id"]: g for g in q + nq if g["year"] >= MODERN_YEAR and TOP_RE.search(f"{g['white']} {g['black']}")}
    return sorted(games.values(), key=lambda g: -g["year"])


def pick(rubric: str, q: list, nq: list) -> tuple[str, dict | None]:
    """Partia dla rubryki dnia. Zastępstwa, gdy kolejki brak: national -> top -> history, top -> history,
    history -> national. Kanał hindi: we wt/czw/sob zawsze gracz z Indii (decyzja właściciela) —
    historia najpierw z partii z Indusem, potem rubryka krajowa. Zwraca (rubryka faktyczna, partia) i zdejmuje
    partię ze wszystkich kolejek."""
    hi = L.code == "hi"
    tq = top_queue(q, nq)
    # historia bez współczesnych partii czołówki (te czekają na niedzielę); hindi — tylko partie z Indusem
    hq = [g for g in q if home(g)] if hi else [g for g in q if g not in tq]
    chains = {"history": [("history", hq), ("national", nq)] + ([] if hi else [("top", tq)]),
              "national": [("national", nq)] + ([("top", [g for g in tq if home(g)])] if hi else [])
              + [("history", hq)],
              "top": [("top", tq), ("history", q)],
              "news": ([("national", nq), ("top", [g for g in tq if home(g)])] if hi else [("top", tq), ("national", nq)])
              + [("history", hq)]}
    for actual, src in chains.get(rubric, chains["history"]) + [("history", q)]:
        if src:
            game = src[0]
            for lst in (q, nq):
                if game in lst:
                    lst.remove(game)
            return actual, game
    return "", None


def run(cmd: list) -> None:
    print("$", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=ROOT)


def _ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _chapters(timing: dict) -> list:
    """Rozdziały YouTube: pierwszy 0:00, każdy ≥ 10 s, co najmniej 3 — inaczej brak."""
    out = []
    for ch in timing.get("chapters", []):
        if out and ch["t"] - out[-1]["t"] < 10:
            continue
        out.append(ch)
    if out and timing.get("duration") and timing["duration"] - out[-1]["t"] < 10:
        out.pop()
    return out if len(out) >= 3 and out[0]["t"] == 0 else []


def _yt_title(main: str, white: str, black: str, game: dict, hook: str = "") -> str:
    """Tytuł YouTube (maks. 100 znaków): '<dopisek>: <tytuł> | Nazwisko – Nazwisko (rok)'.
    Tylko nazwiska (w pisowni języka kanału) — na telefonie widać ~40 pierwszych znaków; gdy za długo — bez dopisku,
    na końcu skracamy tytuł."""
    who = f"{white} – {black} ({game['year']})"
    heads = [f"{hook}: {main}" if hook and main else (hook or main)]
    if hook and main:
        heads.append(main)
    for head in heads:
        t = f"{head} | {who}" if head else who
        if len(t) <= 100:
            return t
    suffix = f" | {who}"
    return f"{main[:100 - len(suffix) - 1].rstrip()}…{suffix}"


IMPORTANT_EVENT_RE = re.compile(
    r"world championship|candidates|olympiad|interzonal|championship|world cup|grand chess tour|final|"
    r"mistrzostw|pretendent|olimpiad|międzystref|puchar świata|finał|"
    r"weltmeisterschaft|wm-|kandidaten|olympiade|interzonen|meisterschaft|weltpokal|finale|"
    r"чемпіон|претендент|олімпіад|міжзональн|кубок світу|фінал|"
    r"чемпион|олимпиад|межзональн|кубок мира|финал|"
    r"şampiyon|adaylar|olimpiyat|bölgelerarası|dünya kupası", re.I)


def _event_short(game: dict) -> str:
    """Turniej do tytułu, gdy ważny (MŚ, kandydaci, olimpiada, mistrzostwa, finał) — bez numeru partii i roku."""
    label = (field_(game, "label") or field_(game, "event") or "").split(" · ")[0]
    label = re.sub(r"\b(18|19|20)\d\d\b", "", label).strip(" ,-–")
    return label if label and IMPORTANT_EVENT_RE.search(label) else ""


def yt_title(yt_hook: str, white: str, black: str, game: dict, detail: str = "") -> str:
    """Tytuł YouTube (maks. 100 znaków), INNY niż napis na okładce:
    '<fraza> | Nazwisko – Nazwisko (turniej, rok) — <szczegół>'. Gdy za długo: bez turnieju, potem bez szczegółu.
    Turniej tylko ważny (MŚ, pretendenci, olimpiada, mistrzostwa, puchar świata, finał) — z katalogu, nie od LLM."""
    from players import localize_names

    event = _event_short(game)
    yt_hook, detail = localize_names(yt_hook), localize_names(detail)
    def make(ev: str, det: str) -> str:
        when = f"{ev}, {game['year']}" if ev else f"{game['year']}"
        return f"{yt_hook} | {white} – {black} ({when})" + (f" — {det}" if det else "")

    # pierwszeństwo: szczegół (kto co zrobił) ważniejszy niż nazwa turnieju
    variants = [make(event, detail), make("", detail), make(event, ""), make("", "")]
    for t in variants:
        if len(t) <= 100:
            return t
    return variants[-1][:99].rstrip() + "…"


def cover_text(script: dict, title: str) -> str:
    """Napis na okładce: kicker + title ze scenariusza (tytuł YouTube jest osobny); starsze — początek tytułu."""
    t = f"{(script.get('kicker') or '').strip()} {(script.get('title') or '').strip()}".strip()
    return t if script.get("yt_hook") and t else title.split(" | ")[0]


def describe(game: dict, script: dict, pgn: Path | None = None, timing: dict | None = None) -> tuple[str, str, list]:
    t = L.t
    white, black = field_(game, "white"), field_(game, "black")
    place = field_(game, "site") or ""
    label = (field_(game, "label") or field_(game, "event") or "").replace(" · ", ", ")
    from players import side

    ws, bs = side(game, "white", white)["last"], side(game, "black", black)["last"]
    kicker = (script.get("kicker") or "").strip()
    if (script.get("yt_hook") or "").strip():  # osobny tytuł YouTube (okładka ma kicker + title)
        title = yt_title(script["yt_hook"].strip(), ws, bs, game, (script.get("yt_detail") or "").strip())
    elif kicker:  # starsze scenariusze: "NIESAMOWITE! <tytuł>"
        title = _yt_title(f"{kicker} {script.get('title') or ''}".strip(), ws, bs, game)
    else:
        title = _yt_title(script.get("title") or "", ws, bs, game, title_hook_for(game))

    lines = []
    if script.get("description"):
        lines += [script["description"].strip(), ""]
    lines += [f"{t['white']}: {white}", f"{t['black']}: {black}",
              f"{t['year']}: {game['year']}" + (f" · {place}" if place else ""), label]
    n_moves = 0
    if pgn and pgn.exists():
        import chess.pgn
        with open(pgn, encoding="utf-8") as fh:
            g = chess.pgn.read_game(fh)
        n_moves = (sum(1 for _ in g.mainline_moves()) + 1) // 2
    if game.get("result"):
        lines.append(f"{t['result']}: {game['result']}" + (f" ({n_moves} {moves_word(n_moves)})" if n_moves else ""))

    chapters = _chapters(timing or {})
    if chapters:
        lines += ["", t["chapters"]] + [f"{_ts(c['t'])} {c['title']}" for c in chapters]
    # bez zapisu ruchów i bez listy źródeł zdjęć (decyzja właściciela); autor i licencja zdjęcia są w kadrze
    if game.get("pgn_verified"):
        lines += ["", t["verified"].strip()]
    lines += ["", f"{t['hashtags']} #{game['white'].split()[-1]} #{game['black'].split()[-1]}"]
    description = "\n".join(lines).strip()[:4900]  # limit YouTube: 5000 znaków
    tags = [*t["tags"], white.split()[-1], black.split()[-1], t["year_tag"].format(year=game["year"])]
    return title, description, tags


def produce(game: dict, publish_at: datetime, no_upload: bool, dry_tts: bool = False, number: int = 1,
            now: bool = False) -> dict:
    gid = game["id"]
    pgn = ROOT / "games" / f"{gid}.pgn"
    script_path = L.scripts / f"{gid}.json"
    video = L.out / f"{gid}.mp4"
    py = sys.executable

    import themes
    _d = themes.apply(publish_at.astimezone(TZ))  # plansza, figury i krój nagłówków wg tygodnia (themes.design_for)
    print(f"Projekt tygodnia: plansza {_d['board']}, figury {_d['pieces']}, krój {_d['font']}")
    if not script_path.exists():
        if os.environ.get("SCRIPT_SOURCE", "claude") == "claude":
            # decyzja właściciela 23.12.2026: scenariusze pisze Claude (sesja Claude Code), nie OpenAI
            raise SystemExit(f"::error::Brak scenariusza {script_path.relative_to(ROOT)} — napisze go sesja Claude "
                             f"(script_gen.py --prompt-out / --from-json). SCRIPT_SOURCE=openai przywraca OpenAI.")
        run([py, str(SRC / "script_gen.py"), "--pgn", str(pgn), "--out", str(script_path), "--name", gid])
    run([py, str(SRC / "main.py"), "--pgn", str(pgn), "--script", str(script_path), "--out", str(video)]
        + (["--dry-run"] if dry_tts else []))

    from script_check import sober_style
    script = sober_style(load_json(script_path, {}))  # de: bez klikbajtu (też starsze scenariusze)
    title, description, tags = describe(game, script, pgn, load_json(video.with_suffix(".timing.json"), {}))
    when = when_uk(publish_at)
    episode = {"id": gid, "publish_at": publish_at.isoformat(), "title": title, "mode": MODE}
    if MODE == "manual":
        episode.update(deliver_package(game, pgn, video, title, description, tags, when, number,
                                       remote=not dry_tts, cover_title=cover_text(script, title)))
        print(f"Paczka gotowa: {title} -> {when}")
        return episode
    # youtube: ta sama paczka (okładka + okładka OpenAI, Release) bez plików w Telegramie (decyzja właściciela
    # 19.10.2026: tylko link po premierze — src/announce.py), potem upload i miniatura
    episode.update(deliver_package(game, pgn, video, title, description, tags, when, number,
                                   remote=not dry_tts, cover_title=cover_text(script, title), notify=False))
    if no_upload:
        print(f"[no-upload] {title} -> {when}")
        return episode

    from youtube_upload import set_thumbnail, upload, video_body
    episode["video_id"] = upload(video, video_body(title, description, tags, publish_at, now=now))
    print(f"Wgrano https://youtu.be/{episode['video_id']}: {title} -> {'TERAZ (public)' if now else when}")
    cover_ai, cover = L.out / f"{gid}_cover_ai.jpg", L.out / f"{gid}_cover.jpg"
    thumb = cover_ai if cover_ai.exists() else cover
    try:
        set_thumbnail(episode["video_id"], thumb)
        episode["thumbnail"] = thumb.name
        print(f"Miniatura: {thumb.name}")
    except Exception as e:  # noqa: BLE001 — np. kanał bez weryfikacji telefonem
        print(f"::warning::Miniatura nie ustawiona ({thumb.name}): {e.__class__.__name__}: {str(e)[:300]}")
    return episode


def deliver_package(game: dict, pgn: Path, video: Path, title: str, description: str, tags: list,
                    when: str, number: int, remote: bool = True, tag: str | None = None, badge: str = "",
                    preroll: Path | None = None, cover_title: str | None = None, notify: bool = True) -> dict:
    """notify=False: bez Telegrama (wideo idzie na YouTube; o premierze zawiadamia src/announce.py)."""
    from cover import make_cover
    from deliver import github_release, telegram, write_package
    from pgn_loader import load_game
    from players import side

    g = load_game(pgn)
    tag = tag or f"{L.tag_prefix}ep{number:03d}-{game['id']}"
    from cover_marks import compute as cover_marks

    try:
        marks = cover_marks(g, seed=number or game["id"])
        print("Okładka — znaki:", "; ".join(marks.notes) or "strzałka ostatniego ruchu", f"[{marks.glyph or '-'}]")
    except Exception as e:  # noqa: BLE001 — strzałki to ozdoba, nie blokują odcinka
        print(f"::warning::Okładka — strzałki: {e.__class__.__name__}: {str(e)[:200]}")
        marks = None
    cover = make_cover(g, cover_title or title.split(" | ")[0], side(game, "white", game["white"]),
                       side(game, "black", game["black"]), str(game["year"]), L.out / f"{game['id']}_cover.jpg",
                       badge=badge, marks=marks)
    from cover_ai import enabled as ai_enabled, make_ai_cover
    ai_cover, ai_note = (make_ai_cover(cover, cover.with_name(f"{game['id']}_cover_ai.jpg"))
                         if remote and ai_enabled() else (None, ""))
    if ai_cover:
        print(f"Okładka OpenAI: {ai_cover} ({ai_note})")
    elif ai_note:
        print(f"::warning::Okładka OpenAI: {ai_note[:300]}")
    pkg = write_package(ROOT / "out" / "packages" / tag, video, cover, title, description, tags, when,
                        ai_cover=ai_cover, ai_note=ai_note)
    info = {"package": str((ROOT / "out" / "packages" / tag).relative_to(ROOT))}
    if not remote:
        return info
    try:
        url = github_release(tag, f"{L.flag} #{number} {title.split(' | ')[0]} — {when}", pkg, ROOT)
        if url:
            info["release_url"] = url
            print(f"GitHub Release: {url}")
    except subprocess.CalledProcessError as e:
        print(f"::warning::GitHub Release nie powstał: {e.stderr.strip()[:300]}")
    if not notify:
        return info
    try:
        info["telegram"] = telegram(pkg, title, when, info.get("release_url"), number)
    except Exception as e:  # noqa: BLE001 — Telegram to wygoda, nie blokuje odcinka
        print(f"::warning::Telegram: {e.__class__.__name__}: {str(e)[:200]}")
        info["telegram"] = False
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--dry-tts", action="store_true", help="test: cisza zamiast Inworld (wymusza --no-upload)")
    ap.add_argument("--first-day", help="YYYY-MM-DD pierwszej publikacji (tylko gdy brak historii)")
    ap.add_argument("--game", help="id partii na najbliższy odcinek (z katalogu głównego albo krajowego), poza kolejką")
    args = ap.parse_args()
    if args.dry_tts:
        args.no_upload = True

    catalog = load_json(CATALOG, {"games": []})
    national = load_json(NATIONAL, {"games": []})
    state = load_json(STATE, {"episodes": []})
    episodes = state["episodes"]
    now = datetime.now(timezone.utc)
    first_day = date.fromisoformat(args.first_day or state.get("first_day") or "") \
        if (args.first_day or state.get("first_day")) else None

    q = queue(catalog, episodes)
    nq = national_queue(national, episodes)
    print(f"Kolejka: historia {len(q)}, rubryka krajowa ({NATIONAL.name}) {len(nq)}")
    if len(q) < LOW_QUEUE_WARN:
        print(f"::warning::W kolejce tylko {len(q)} gotowych partii (PGN zweryfikowane)")

    if args.plan:
        eps = list(episodes)
        q2, nq2 = list(q), list(nq)
        for _ in range(12):
            slot, _gap = next_slot(eps, now, first_day)
            day_rubric = rubric_of(slot.astimezone(TZ).date())
            if day_rubric == "news":
                print(f"{slot.astimezone(TZ):%Y-%m-%d %H:%M %Z}  [{L.code}] news     (nowość z Lichess; bez niej — zastępstwo)")
                eps.append({"id": f"news@{slot.date()}", "publish_at": slot.isoformat(), "rubric": "news"})
                continue
            rubric, g = pick(day_rubric, q2, nq2)
            if not g:
                break
            print(f"{slot.astimezone(TZ):%Y-%m-%d %H:%M %Z}  [{L.code}] {rubric:8} {g['id']}"
                  f"{'' if rubric == day_rubric else f'  (zastępstwo za {day_rubric})'}")
            eps.append({"id": g["id"], "publish_at": slot.isoformat(), "rubric": rubric})
        return 0

    made = 0
    while made < MAX_PER_RUN:
        publish_now = PUBLISH_NOW and made == 0 and MODE == "youtube"
        slot, gap = next_slot(episodes, now, first_day, DAILY)
        news_slot, _ = next_slot(episodes, now, first_day, ("news",))
        if news_slot < slot and news_slot - now <= NEWS_FALLBACK:  # sobota, a nowości (news_watch) brak
            print(f"::warning::Brak nowości na {news_slot.astimezone(TZ):%Y-%m-%d} — zastępstwo z katalogu")
            slot = news_slot
        if publish_now:  # odcinek "na dziś": publicznie od razu, dzień dzisiejszy zajęty
            slot, gap = datetime.now(timezone.utc), False
        horizon = start_day(now, first_day) + timedelta(days=BUFFER * INTERVAL_DAYS)
        if not publish_now and slot.astimezone(TZ).date() >= horizon:
            print(f"Zaplanowane naprzód: najbliższy wolny termin {slot.astimezone(TZ):%Y-%m-%d} (bufor {BUFFER}) "
                  "— nic do zrobienia")
            break
        forced = None
        if args.game and made == 0:  # wybór właściciela na najbliższy odcinek
            for rub, src in (("history", q), ("national", nq)):
                forced = next((g for g in src if g["id"] == args.game), None)
                if forced:
                    src.remove(forced)
                    rubric, game = rub, forced
                    break
            if not forced:
                print(f"::error::Partii {args.game} nie ma w kolejce (brak zweryfikowanego PGN albo już była)")
                return 1
        day_rubric = rubric_of(slot.astimezone(TZ).date())
        if not forced:
            rubric, game = pick(day_rubric, q, nq)
        if not game:
            print("::error::Brak gotowych partii — dodaj zweryfikowane PGN (src/pgn_collect.py)")
            return 1
        print(f"{slot.astimezone(TZ):%Y-%m-%d} ({day_rubric}) — {rubric}: {game['id']} ({game['year']})")
        if (os.environ.get("SCRIPT_SOURCE", "claude") == "claude" and not args.dry_tts
                and not (L.scripts / f"{game['id']}.json").exists()):
            # 23.12.2026: scenariusz pisze sesja Claude przed sobotą — do tego czasu spokojnie czekamy (bez błędu)
            print(f"::warning::Czeka na scenariusz {(L.scripts / (game['id'] + '.json')).relative_to(ROOT)} "
                  f"na {slot.astimezone(TZ):%Y-%m-%d} — napisze go sesja Claude")
            break
        episode = produce(game, slot, args.no_upload, args.dry_tts, number=len(episodes) + 1, now=publish_now)
        episode["rubric"] = rubric
        episode["day_rubric"] = day_rubric
        if args.dry_tts or (args.no_upload and MODE != "manual"):
            break  # test — bez zapisu stanu
        episodes.append(episode)
        if args.first_day and not state.get("first_day"):
            state["first_day"] = args.first_day
        save_json(STATE, state)  # zapis po każdym uploadzie — nie wgrywać drugi raz
        made += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
