"""Motywy dnia (decyzja właściciela 19.10.2026): inna plansza w każdy dzień publikacji — ta sama w filmie i na okładce,
a okładka dostaje też własną gamę kolorów (tło, akcent).

Plansze: cztery popularne schematy — brązowy (Lichess, #f0d9b5/#b58863), zielony (Chess.com, #eeeed2/#769656),
niebieski (Lichess blue, #dee3e6/#8ca2ad), fioletowy (wzorowany na motywie "purple"; odcienie dobrane przez nas).
Wybór: BOARD_THEME (nazwa) albo dzień tygodnia publikacji (scheduler/news ustawiają BOARD_THEME przed renderem).
"""
from __future__ import annotations

import os
from datetime import datetime

THEMES = {
    "brown": {"light": (240, 217, 181), "dark": (181, 136, 99),
              "cover_bg": (12, 11, 10), "accent": (214, 176, 96), "dim": (150, 140, 122)},
    "green": {"light": (238, 238, 210), "dark": (118, 150, 86),
              "cover_bg": (9, 15, 10), "accent": (156, 204, 101), "dim": (128, 150, 118)},
    "blue": {"light": (222, 227, 230), "dark": (140, 162, 173),
             "cover_bg": (8, 12, 18), "accent": (108, 186, 232), "dim": (122, 140, 156)},
    "yellow": {"light": (246, 236, 199), "dark": (204, 163, 72),  # 16.12.2026: "жовта" дошка (вохра), дібрано нами
               "cover_bg": (16, 13, 6), "accent": (240, 196, 84), "dim": (160, 146, 112),
               "hl": (96, 170, 220, 120)},  # na żółtej planszy żółte podświetlenie ginie — niebieskie
    "purple": {"light": (232, 225, 241), "dark": (125, 98, 158),
               "cover_bg": (14, 9, 19), "accent": (196, 146, 240), "dim": (146, 128, 162)},
}
DAY_THEME = {1: "brown", 3: "green", 5: "blue", 6: "purple"}  # wt / czw / sob / nd (RUBRIC_DAYS)
DEFAULT = "brown"


def for_day(dt: datetime) -> str:
    """Motyw na dzień publikacji (dt w strefie kanału); dni poza grafikiem — brązowy."""
    import os
    if os.environ.get("RUBRIC_BY_WEEK", "1") != "0":  # rubryki co tydzień (16.12.2026): kolor wg rubryki tygodnia
        rot = ("brown", "green", "yellow", "blue", "purple")  # 16.12.2026: plansza co tydzień inna, niezależnie od rubryki
        return rot[(dt.date().toordinal() // 7) % len(rot)]
    return DAY_THEME.get(dt.weekday(), DEFAULT)


# ROTACJA PROJEKTU (decyzja właściciela 16.12.2026): oprócz planszy (wyżej, wg rubryki tygodnia) co tydzień zmienia się
# komplet figur i krój nagłówków — makiety tygodni trochę się różnią. Okres: plansza 5 tyg., figury 3, krój zmienia się
# co 4 tygodnie (cykl 3) -> 60 tygodni, zanim kombinacja się powtórzy, zanim się powtórzą. Ustawia scheduler/news (PIECE_STYLE, HEAD_FONT).
PIECE_STYLES = {  # kolor wypełnienia figur białych / czarnych (kontury bez zmian)
    "classic": ("#ffffff", "#000000"),
    "ivory": ("#f3e7cc", "#3b2a1c"),   # kość słoniowa + heban
    "slate": ("#e4ecf2", "#1e2b38"),   # chłodna biel + grafit
}
HEAD_FONTS = ("playfair", "raleway", "montserrat")  # szeryfowy klasyczny / elegancki bezszeryfowy / geometryczny


def design_for(dt: datetime) -> dict:
    """{board, pieces, font} na tydzień publikacji (dt w strefie kanału). RUBRIC_BY_WEEK=0 — stały projekt jak dawniej."""
    if os.environ.get("RUBRIC_BY_WEEK", "1") == "0":
        return {"board": for_day(dt), "pieces": "classic", "font": "playfair"}
    w = dt.date().toordinal() // 7
    styles = list(PIECE_STYLES)
    return {"board": for_day(dt), "pieces": styles[w % len(styles)], "font": HEAD_FONTS[(w // 4) % len(HEAD_FONTS)]}


def apply(dt: datetime) -> dict:
    """Ustawia zmienne środowiska dla renderu (dziedziczy je main.py) i zwraca projekt."""
    d = design_for(dt)
    os.environ["BOARD_THEME"], os.environ["PIECE_STYLE"], os.environ["HEAD_FONT"] = d["board"], d["pieces"], d["font"]
    return d


def piece_colors() -> tuple:
    return PIECE_STYLES.get(os.environ.get("PIECE_STYLE", "").strip().lower(), PIECE_STYLES["classic"])


def current() -> dict:
    name = os.environ.get("BOARD_THEME", "").strip().lower()
    return THEMES.get(name, THEMES[DEFAULT])


def hex_(rgb: tuple) -> str:
    return "#%02x%02x%02x" % rgb[:3]
