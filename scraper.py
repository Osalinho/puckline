#!/usr/bin/env python3
"""
PUCKLINE scraper.py
====================

Co robi:
1. Dla każdej z 12 lig pobiera terminarz/wyniki sezonu 2026/27 z 24score.com
   (dwuetapowo: strona -> data_key -> /backend/load_page_data.php).
2. Merguje świeże dane z istniejącym data.json — NADPISUJE tylko sezon 2026-27
   (preseason + mainSeason) danej ligi. Sezony historyczne (wpisane ręcznie)
   i inne ligi zostają nietknięte.
3. Dla meczów, które się rozegrały: zapisuje score/p1/over15/played=true
   (i od tego momentu przestaje dla nich liczyć prognozę — zamrożona jako
   "co model przewidywał przed meczem").
4. Dla meczów jeszcze nierozegranych: przelicza prob/components/homePct/awayPct
   na bazie modelu wielosezonowego (patrz sekcja MODEL).
5. Zapisuje data.json. Jeśli któraś liga padnie (blok/zmiana strony), reszta
   i tak się zapisuje — na końcu skrypt kończy się kodem !=0, żeby Action
   pokazał czerwony X, ale dane pozostałych lig są bezpieczne.

WAŻNE — wymaga kalibracji na żywo:
Sekcje oznaczone `# === WYMAGA KALIBRACJI ===` zawierają parsowanie
konkretnej struktury 24score.com (regex na data_key, parsowanie odpowiedzi
backendu). Napisane wg opisu mechanizmu, ale strona mogła się zmienić od
ostatniego razu. Uruchom z DEBUG=1 (patrz niżej) i podeślij zrzuty z
/tmp/puckline_debug/, jeśli parser nie złapie danych za pierwszym razem.

Użycie:
    python scraper.py                  # wszystkie 12 lig
    python scraper.py --only NHL,AHL   # tylko wybrane ligi
    DEBUG=1 python scraper.py --only NHL   # zrzuca surowe odpowiedzi do /tmp/puckline_debug/
"""

import argparse
import random
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

# ----------------------------------------------------------------------------
# KONFIGURACJA
# ----------------------------------------------------------------------------

DATA_JSON_PATH = os.environ.get("PUCKLINE_DATA_JSON", "data.json")
DEBUG = os.environ.get("DEBUG", "") == "1"
DEBUG_DIR = "/tmp/puckline_debug"

CURRENT_SEASON_KEY = "2026-27"
CURRENT_SEASON_SLUG = "2026-2027"

H2H_WEIGHT = 0.12
H2H_MIN_MATCHES = 2
HIST_DECAY = 0.25
CURRENT_WEIGHT_TAU = 25  # current_weight(n) = 0.9 * (1 - e^(-n/tau))
CURRENT_WEIGHT_MAX = 0.9

# klucz ligi -> {path w URL 24score.com, label do wyświetlenia (None dla NHL/AHL,
# bo index.html traktuje je specjalnie i nie ma dla nich pola "label")}
LEAGUES = {
    "NHL":         {"path": "usa/nhl",                       "label": None},
    "AHL":         {"path": "usa/ahl",                       "label": None},
    "AUSTRIA":     {"path": "austria/erste_bank_eishockey_liga", "label": "Austria Erste Bank Eishockey Liga"},
    "CZECH":       {"path": "czech_republic/extraliga",      "label": "Czech Republic Extraliga"},
    "CZECH_1LIGA": {"path": "czech_republic/1st_liga",        "label": "Czech Republic 1st Liga"},
    "DENMARK":     {"path": "denmark/al-bank_ligaen",        "label": "Denmark AL-Bank Ligaen"},
    "FRANCE":      {"path": "france/ligue_magnus",           "label": "France Ligue Magnus"},
    "FINLAND":     {"path": "finland/sm-liiga",               "label": "Finland SM-Liiga"},
    "FINLAND_MESTIS": {"path": "finland/mestis",               "label": "Finland Mestis"},
    "CANADA_OHL":  {"path": "canada_/ohl",                    "label": "Canada OHL"},
    "GERMANY":     {"path": "germany/del",                    "label": "Germany DEL"},
    "NORWAY":      {"path": "norway/ehl",                     "label": "Norway EHL"},
    "SLOVAKIA":    {"path": "slovakia/st_extraliga",          "label": "Slovakia ST Extraliga"},
    "SWITZERLAND": {"path": "switzerland/nla",                "label": "Switzerland NLA"},
    "SWEDEN":      {"path": "sweden/allsvenskan",             "label": "Sweden Allsvenskan"},
    "SWEDEN_ELITSERIEN": {"path": "sweden/elitserien",         "label": "Sweden Elitserien"},
}

FIXTURES_URL_TMPL = "https://en.24score.com/ice_hockey/{path}/{season}/regular_season/fixtures/"
BACKEND_URL_TMPL = "https://en.24score.com/backend/load_page_data.php?data_key={key}"

HEADERS_PAGE = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}


# ----------------------------------------------------------------------------
# WARSTWA SIECIOWA / PARSOWANIE 24score.com  === WYMAGA KALIBRACJI ===
# ----------------------------------------------------------------------------

def debug_dump(name, content):
    if not DEBUG:
        return
    os.makedirs(DEBUG_DIR, exist_ok=True)
    path = os.path.join(DEBUG_DIR, name)
    mode = "wb" if isinstance(content, (bytes, bytearray)) else "w"
    with open(path, mode, encoding=None if mode == "wb" else "utf-8") as f:
        f.write(content)
    print(f"  [debug] zapisano {path}", file=sys.stderr)


def extract_data_key(html: str) -> str:
    """
    Szuka data_key w HTML-u strony fixtures. Strona ładuje tabelę meczów
    przez AJAX pod /backend/load_page_data.php?data_key=XXXXX — sam klucz
    jest gdzieś zaszyty w inline <script> na stronie.

    Próbujemy kilku wzorców, bo dokładna nazwa zmiennej JS nie jest pewna
    bez podglądu strony na żywo. Jeśli żaden nie trafi, podnosimy wyjątek
    z fragmentem HTML w logu, żeby łatwo dograć właściwy regex.
    """
    patterns = [
        r'data_key["\']?\s*[:=]\s*["\']([a-zA-Z0-9_-]+)["\']',
        r'load_page_data\.php\?data_key=([a-zA-Z0-9_-]+)',
        r'dataKey["\']?\s*[:=]\s*["\']([a-zA-Z0-9_-]+)["\']',
    ]
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    raise RuntimeError(
        "Nie znaleziono data_key w HTML-u strony. Strona mogła zmienić "
        "mechanizm ładowania danych — potrzebny świeży podgląd źródła strony."
    )


def fetch_league_season_raw(session: requests.Session, league_key: str, season_slug: str):
    """
    Dwuetapowe pobranie: (1) strona fixtures -> data_key, (2) backend -> dane meczów.
    Zwraca surową listę meczów w formacie:
        {"home": str, "away": str, "date": "DD.MM.YYYY", "sortDate": "YYYY-MM-DD",
         "played": bool, "score": "H:A" | None, "p1": "H:A" | None}
    """
    conf = LEAGUES[league_key]
    page_url = FIXTURES_URL_TMPL.format(path=conf["path"], season=season_slug)

    resp = session.get(page_url, headers=HEADERS_PAGE, timeout=25)
    resp.raise_for_status()
    debug_dump(f"{league_key}_{season_slug}_page.html", resp.text)

    data_key = extract_data_key(resp.text)

    backend_url = BACKEND_URL_TMPL.format(key=data_key)
    backend_headers = dict(HEADERS_PAGE)
    backend_headers.update({
        "X-Requested-With": "XMLHttpRequest",
        "Referer": page_url,
        "Accept": "application/json, text/javascript, */*; q=0.01",
    })
    bresp = session.get(backend_url, headers=backend_headers, timeout=25)
    bresp.raise_for_status()
    debug_dump(f"{league_key}_{season_slug}_backend.raw", bresp.content)

    return parse_backend_response(bresp)


def parse_backend_response(resp: requests.Response):
    """
    Parsuje odpowiedź /backend/load_page_data.php. Próbuje najpierw JSON,
    potem HTML fragment (typowe dla tego typu AJAX-owych "widgetów tabeli").

    === WYMAGA KALIBRACJI ===
    Dokładny kształt odpowiedzi nie jest znany bez live-testu. Poniżej
    zaimplementowane są dwie sensowne ścieżki + haczyki na typowe warianty;
    jeśli żadna nie zadziała, ustaw DEBUG=1 i podeślij zawartość
    *_backend.raw — dopiszę wtedy dokładny parser pod realny format.
    """
    # Ścieżka A: JSON
    try:
        data = resp.json()
        return parse_matches_from_json(data)
    except (ValueError, json.JSONDecodeError):
        pass

    # Ścieżka B: HTML fragment
    html = resp.text
    return parse_matches_from_html(html)


def parse_matches_from_json(data):
    """
    Zakłada strukturę zbliżoną do: {"matches": [{...}, ...]} albo listę
    bezpośrednio. Dopasuj klucze po zobaczeniu prawdziwej odpowiedzi.
    """
    raw_list = None
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
        for key in ("matches", "fixtures", "data", "items", "rows"):
            if key in data and isinstance(data[key], list):
                raw_list = data[key]
                break
    if raw_list is None:
        raise RuntimeError("Nieznana struktura JSON z backendu — potrzebna kalibracja parse_matches_from_json().")

    out = []
    for row in raw_list:
        m = normalize_json_row(row)
        if m:
            out.append(m)
    return out


def normalize_json_row(row: dict):
    """Mapuje jeden wiersz JSON z backendu na nasz format. Nazwy kluczy do potwierdzenia."""
    home = row.get("home_team") or row.get("home") or row.get("team1")
    away = row.get("away_team") or row.get("away") or row.get("team2")
    date_raw = row.get("date") or row.get("match_date") or row.get("start_date")
    if not (home and away and date_raw):
        return None

    sort_date, display_date = normalize_date(date_raw)

    score_full = row.get("score") or row.get("final_score")
    score_p1 = row.get("p1_score") or row.get("period1_score") or row.get("score_1st")
    played = bool(score_full) or str(row.get("status", "")).lower() in ("finished", "ft", "ended")

    return {
        "home": clean_team_name(home),
        "away": clean_team_name(away),
        "date": display_date,
        "sortDate": sort_date,
        "played": played,
        "score": normalize_score(score_full) if played else None,
        "p1": normalize_score(score_p1) if played else None,
    }


TEAM_SEP_RE = re.compile(r"\s*\u2013\s*")  # " – " en dash otoczony spacjami — dokładny separator z 24score.com


def parse_matches_from_html(html: str):
    """
    Realna struktura odpowiedzi /backend/load_page_data.php (potwierdzona na
    żywych zrzutach z DENMARK i FINLAND, 15.09.2026):

        <table class="t1 matches">
          <tr class="odd">
            <td class="date">14.09.2026</td>            <!-- puste (&nbsp;) gdy ten sam dzień co wiersz wyżej -->
            <td class="teams">Odense – Frederikshavn</td>   <!-- separator: en dash U+2013 -->
            <td class="score"><a href="..."><b>0:1</b></a></td>   <!-- <b> puste, gdy mecz jeszcze nierozegrany -->
            <td class="sets">(0:0, 0:0, 0:1)</td>          <!-- (P1, P2, P3[, OT]) — "— —" gdy nierozegrany -->
            <td class="odds">...</td> x3
            <td class="h2h">...</td>
          </tr>
          ...
        </table>

    Tabela zawiera CAŁY sezon (presezon + main season) w jednej liście,
    posortowanej od najnowszej/najdalszej daty do najstarszej.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("table.matches tr")
    if not rows:
        raise RuntimeError(
            "Nie znaleziono <table class='matches'> w odpowiedzi backendu — "
            "struktura strony mogła się zmienić od ostatniej kalibracji."
        )

    out = []
    last_sort_date, last_display_date = None, None

    for row in rows:
        teams_td = row.select_one("td.teams")
        if teams_td is None:
            continue  # wiersz nagłówkowy albo inny, bez danych meczu

        date_td = row.select_one("td.date")
        date_text = date_td.get_text(strip=True) if date_td else ""
        if date_text and date_text != "\xa0":
            try:
                last_sort_date, last_display_date = normalize_date(date_text)
            except ValueError:
                pass  # zostaw ostatnią znaną datę zamiast wywalać cały scrap
        if last_sort_date is None:
            continue  # jeszcze nie natrafiliśmy na żadną datę w tej tabeli

        teams_text = teams_td.get_text(strip=True)
        parts = TEAM_SEP_RE.split(teams_text, maxsplit=1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            continue
        home, away = clean_team_name(parts[0]), clean_team_name(parts[1])

        score_td = row.select_one("td.score")
        b_tag = score_td.select_one("b") if score_td else None
        score_text = b_tag.get_text(strip=True) if b_tag else ""
        score_full = normalize_score(score_text) if score_text else None

        sets_td = row.select_one("td.sets")
        sets_text = sets_td.get_text(strip=True) if sets_td else ""
        p1_score = None
        if sets_text and sets_text not in ("— —", "—", ""):
            inner = sets_text.strip("()")
            periods = [p.strip() for p in inner.split(",")]
            if periods:
                p1_score = normalize_score(periods[0])

        played = bool(score_full) and bool(p1_score)

        out.append({
            "home": home,
            "away": away,
            "date": last_display_date,
            "sortDate": last_sort_date,
            "played": played,
            "score": score_full if played else None,
            "p1": p1_score if played else None,
        })

    if not out:
        raise RuntimeError("Sparsowano 0 meczów z tabeli — struktura HTML mogła się zmienić.")
    return out


def clean_team_name(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()


def normalize_score(raw):
    if not raw:
        return None
    raw = str(raw).strip().replace("-", ":")
    if re.match(r"^\d+\s*:\s*\d+$", raw):
        a, b = raw.split(":")
        return f"{int(a)}:{int(b)}"
    return None


def normalize_date(raw: str):
    """Zwraca (sortDate 'YYYY-MM-DD', display 'DD.MM.YYYY') z różnych formatów wejściowych."""
    raw = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%d"), dt.strftime("%d.%m.%Y")
        except ValueError:
            continue
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})T", raw)  # ISO z czasem, np. z ewentualnego JSON-a
    if m:
        y, mo, d = m.groups()
        return f"{y}-{mo}-{d}", f"{d}.{mo}.{y}"
    raise ValueError(f"Nie rozpoznano formatu daty: {raw!r}")


# ----------------------------------------------------------------------------
# data.json — IO
# ----------------------------------------------------------------------------

def load_data_json(path):
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Nie znaleziono {path}. Scraper aktualizuje istniejący plik, "
            "nie tworzy go od zera — upewnij się, że data.json jest w repo."
        )
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_data_json(path, data):
    data["lastUpdated"] = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


# ----------------------------------------------------------------------------
# MODEL — statystyki drużyn i prognoza Over 1,5 P1
# ----------------------------------------------------------------------------

def compute_over15(match_row):
    if not match_row.get("p1"):
        return None
    h, a = match_row["p1"].split(":")
    return (int(h) + int(a)) >= 2


def current_weight(n: int) -> float:
    return CURRENT_WEIGHT_MAX * (1 - math.exp(-n / CURRENT_WEIGHT_TAU))


# ----------------------------------------------------------------------------
# MODEL v2 (02.10.2026) — ensemble: wskaźnik Over + model tempa goli, skalibrowany
# ----------------------------------------------------------------------------
# Zwalidowany walk-forward na ~12 tys. meczów (sezony 24/25 i 25/26), kontrola na 26/27.
# 1) "wskaźnik Over":  0,4*Overall + 0,4*Rola(dom/wyjazd) + 0,2*Forma(EWMA)   (bez H2H)
# 2) "tempo goli":     lambda = średnia (0,4*tempo + 0,3*tempo_rola + 0,3*tempo_EWMA) obu drużyn,
#                      P(Over 1,5) = 1 - e^-lambda * (1 + lambda)   (Poisson)
# 3) surowo = 0,5*(1) + 0,5*(2), potem kalibracja Platta (surowy model był zbyt pewny siebie).
# Każdy składnik to mieszanka: bieżący sezon (waga rośnie z n) + historia z zanikiem.
EWMA_HALF_LIFE = 5.0
CAL_INTERCEPT = 0.014432
CAL_SLOPE = 0.607177

_HIST_CACHE = {}


def _ewma(vals, hl=EWMA_HALF_LIFE):
    if not vals:
        return None
    n = len(vals)
    num = den = 0.0
    for i, v in enumerate(vals):
        w = 0.5 ** ((n - 1 - i) / hl)
        num += w * v
        den += w
    return num / den


def _mean(vals):
    return sum(vals) / len(vals) if vals else None


def aggregate_current_season_stats(played_matches):
    """
    Statystyki bieżącego sezonu per drużyna z rozegranych meczów (chronologicznie):
    n, over (ułamek 0-1), tempo (średnia goli łącznie w P1 w meczach drużyny),
    to samo osobno dla roli H (dom) i A (wyjazd), oraz EWMA formy (over i tempo).
    Zachowane też stare klucze procentowe (overallPct/homePct/awayPct/recent5Pct).
    """
    per = {}
    for m in sorted(played_matches, key=lambda x: x["sortDate"]):
        if not m.get("p1"):
            continue
        hg, ag = (int(x) for x in m["p1"].split(":"))
        tot = hg + ag
        over = 1.0 if tot >= 2 else 0.0
        per.setdefault(m["home"], []).append(("H", over, tot))
        per.setdefault(m["away"], []).append(("A", over, tot))

    out = {}
    for name, rows in per.items():
        def role_stats(role):
            rr = [r for r in rows if r[0] == role]
            return {"over": _mean([r[1] for r in rr]), "tempo": _mean([r[2] for r in rr])}
        last5 = [r[1] for r in rows[-5:]]
        st = {
            "n": len(rows),
            "over": _mean([r[1] for r in rows]),
            "tempo": _mean([r[2] for r in rows]),
            "H": role_stats("H"),
            "A": role_stats("A"),
            "ewOver": _ewma([r[1] for r in rows]),
            "ewTempo": _ewma([r[2] for r in rows]),
        }
        st["overallPct"] = st["over"] * 100 if st["over"] is not None else None
        st["homePct"] = st["H"]["over"] * 100 if st["H"]["over"] is not None else None
        st["awayPct"] = st["A"]["over"] * 100 if st["A"]["over"] is not None else None
        st["recent5Pct"] = (sum(last5) / len(last5) * 100) if last5 else None
        out[name] = st
    return out


def build_hist_index(league_data):
    """
    Historia z ZAKOŃCZONYCH sezonów liczona z meczów (p1): dla każdej drużyny
    (over, tempo) ogółem oraz w roli H i A; sezony ważone HIST_DECAY**i (najnowszy = 1).
    """
    completed = sorted(
        [k for k, v in league_data["seasons"].items() if v.get("status") == "completed"],
        reverse=True,
    )
    per_season = []
    for sk in completed:
        agg = {}
        for m in league_data["seasons"][sk].get("matches", []):
            if not m.get("p1"):
                continue
            hg, ag = (int(x) for x in m["p1"].split(":"))
            tot = hg + ag
            ov = 1.0 if tot >= 2 else 0.0
            agg.setdefault(m["home"], []).append(("H", ov, tot))
            agg.setdefault(m["away"], []).append(("A", ov, tot))
        per_season.append(agg)

    teams = set()
    for a in per_season:
        teams |= set(a)
    idx = {}
    for t in teams:
        res = {}
        for key, role in (("all", None), ("H", "H"), ("A", "A")):
            acc_o = acc_t = wsum = 0.0
            for i, agg in enumerate(per_season):
                rows = agg.get(t)
                if not rows:
                    continue
                rr = [r for r in rows if role is None or r[0] == role]
                if not rr:
                    continue
                w = HIST_DECAY ** i
                acc_o += w * sum(r[1] for r in rr) / len(rr)
                acc_t += w * sum(r[2] for r in rr) / len(rr)
                wsum += w
            res[key] = (acc_o / wsum, acc_t / wsum) if wsum else (None, None)
        idx[t] = res
    return idx


def _hist_index(league_data):
    key = id(league_data)
    if key not in _HIST_CACHE:
        _HIST_CACHE[key] = build_hist_index(league_data)
    return _HIST_CACHE[key]


def blended_stat(current_val, n, hist_val):
    """current_weight(n) na bieżący sezon, reszta na historię (decay)."""
    if hist_val is None:
        return current_val
    if n == 0 or current_val is None:
        return hist_val
    cw = current_weight(n)
    return cw * current_val + (1 - cw) * hist_val


def team_components(hist_idx, name, role, cur):
    h = hist_idx.get(name) or {"all": (None, None), "H": (None, None), "A": (None, None)}
    n = cur["n"] if cur else 0
    ho, ht = h["all"]
    hro, hrt = h[role]
    c_over = cur["over"] if cur else None
    c_tempo = cur["tempo"] if cur else None
    c_role = cur[role] if cur else {"over": None, "tempo": None}
    c_ewo = cur["ewOver"] if cur else None
    c_ewt = cur["ewTempo"] if cur else None

    o = blended_stat(c_over, n, ho)
    t = blended_stat(c_tempo, n, ht)
    if o is None or t is None:
        return None  # brak danych -> "brak" w UI
    r = blended_stat(c_role["over"], n, hro)
    e = blended_stat(c_ewo, n, ho)
    rt = blended_stat(c_role["tempo"], n, hrt)
    et = blended_stat(c_ewt, n, ht)
    return {
        "n": n, "o": o, "t": t,
        "r": o if r is None else r,
        "e": o if e is None else e,
        "rt": t if rt is None else rt,
        "et": t if et is None else et,
    }


def h2h_lookup(league_data, home, away):
    """Historia bezpośrednich starć z ukończonych sezonów: (pct_over, n)."""
    games = []
    for sk, season in league_data["seasons"].items():
        if season.get("status") != "completed":
            continue
        for m in season.get("matches", []):
            if {m["home"], m["away"]} == {home, away}:
                games.append(m)
    if len(games) < H2H_MIN_MATCHES:
        return None, len(games)
    overs = sum(1 for g in games if g.get("over15"))
    return (overs / len(games) * 100), len(games)


def predict_match(league_data, home, away, current_stats):
    idx = _hist_index(league_data)
    h = team_components(idx, home, "H", current_stats.get(home))
    a = team_components(idx, away, "A", current_stats.get(away))
    if h is None or a is None:
        return None

    side_over = lambda x: 0.4 * x["o"] + 0.4 * x["r"] + 0.2 * x["e"]
    side_tempo = lambda x: 0.4 * x["t"] + 0.3 * x["rt"] + 0.3 * x["et"]

    p_over = 0.5 * side_over(h) + 0.5 * side_over(a)
    lam = 0.5 * side_tempo(h) + 0.5 * side_tempo(a)
    p_goals = 1 - math.exp(-lam) * (1 + lam)

    raw = 0.5 * p_over + 0.5 * p_goals
    rc = min(max(raw, 0.01), 0.99)
    z = math.log(rc / (1 - rc))
    prob = 100 / (1 + math.exp(-(CAL_INTERCEPT + CAL_SLOPE * z)))

    hn = current_stats.get(home, {}).get("n", 0)
    an = current_stats.get(away, {}).get("n", 0)
    both_fresh = (hn == 0 and an == 0)
    r1 = lambda v: round(v, 1)

    return {
        "prob": round(max(0, min(100, prob)), 1),
        "homePct": r1(h["r"] * 100),
        "awayPct": r1(a["r"] * 100),
        "homeOverallPct": r1(h["o"] * 100),
        "awayOverallPct": r1(a["o"] * 100),
        "components": {
            "homeOverall": r1(h["o"] * 100),
            "homeRole": r1(h["r"] * 100),
            "awayOverall": r1(a["o"] * 100),
            "awayRole": r1(a["r"] * 100),
            "h2h": None,
            "expGoals": round(lam, 2),
            "rawProb": r1(raw * 100),
        },
        "modelBasis": ("Model v2: brak jeszcze meczów bieżącego sezonu, "
                        "prognoza w 100% na bazie sezonów historycznych (Over + tempo goli, skalibrowane)"
                        if both_fresh else
                        f"Model v2 (Over + tempo goli, skalibrowany): bieżący sezon ({hn}/{an} meczów gospodarz/gość) + sezony historyczne"),
        "dataSource": "prev_season" if both_fresh else None,
    }


# ----------------------------------------------------------------------------
# MERGE: świeże wyniki -> data.json (tylko sezon 2026-27 danej ligi)
# ----------------------------------------------------------------------------

def merge_league_current_season(league_data, fresh_matches):
    """
    fresh_matches: lista surowych meczów z scrapera (patrz fetch_league_season_raw)
    dla CAŁEGO sezonu 2026/27 danej ligi (presezon + main season razem, jeśli
    dotyczy — podział zostaje taki, jaki już jest zapisany w data.json, wg
    progu daty NHL: 06.10.2026, dla pozostałych lig brak podziału).
    """
    _HIST_CACHE.pop(id(league_data), None)
    season = league_data["seasons"].get(CURRENT_SEASON_KEY)
    if season is None:
        raise RuntimeError(f"Brak sezonu {CURRENT_SEASON_KEY} w istniejącym data.json dla tej ligi.")

    fresh_by_key = {(m["home"], m["away"], m["sortDate"]): m for m in fresh_matches}

    def update_pool(pool):
        if not pool:
            return
        for existing in pool:
            key = (existing["home"], existing["away"], existing["sortDate"])
            fresh = fresh_by_key.get(key)
            if not fresh or not fresh["played"]:
                continue
            over15 = compute_over15(fresh)
            if over15 is None:
                continue  # mecz oznaczony jako rozegrany, ale brak wyniku 1. tercji -> pomijamy na razie
            existing["played"] = True
            existing["score"] = fresh["score"]
            existing["p1"] = fresh["p1"]
            existing["over15"] = over15

    update_pool(season.get("preseason", {}).get("matches"))
    update_pool(season.get("mainSeason", {}).get("matches"))

    all_matches = (season.get("preseason", {}).get("matches") or []) + (season.get("mainSeason", {}).get("matches") or [])
    played = [m for m in all_matches if m.get("played")]

    current_stats = aggregate_current_season_stats(played)

    unplayed = [m for m in all_matches if not m.get("played")]
    for m in unplayed:
        pred = predict_match(league_data, m["home"], m["away"], current_stats)
        if pred is None:
            for k in ("prob", "homePct", "awayPct", "homeOverallPct", "awayOverallPct", "components", "modelBasis", "dataSource"):
                m.pop(k, None)
            continue
        m.update(pred)

    for pool_name in ("preseason", "mainSeason"):
        pool = season.get(pool_name)
        if pool is not None:
            pool["count"] = len(pool.get("matches", []))

    season["lastUpdated"] = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    return len(played)


# ----------------------------------------------------------------------------
# WALIDACJA — nigdy nie zapisujemy data.json, jeśli coś "zniknęło"
# ----------------------------------------------------------------------------

class DataIntegrityError(RuntimeError):
    pass


def validate_data_integrity(original: dict, updated: dict):
    """
    Twarda kontrola przed zapisem: scraper może DODAWAĆ/AKTUALIZOWAĆ dane,
    ale nigdy nie może z data.json zniknąć liga, sezon, ani skurczyć się
    liczba meczów w już istniejącym sezonie/puli. Jeśli coś takiego wykryjemy,
    przerywamy z błędem i NIC nie zapisujemy — lepszy nieaktualny plik niż
    okrojony.
    """
    orig_leagues = set(original.get("leagues", {}).keys())
    upd_leagues = set(updated.get("leagues", {}).keys())
    missing_leagues = orig_leagues - upd_leagues
    if missing_leagues:
        raise DataIntegrityError(f"Zniknęłyby ligi z data.json: {sorted(missing_leagues)}")

    for lg in orig_leagues:
        orig_seasons = set(original["leagues"][lg].get("seasons", {}).keys())
        upd_seasons = set(updated["leagues"][lg].get("seasons", {}).keys())
        missing_seasons = orig_seasons - upd_seasons
        if missing_seasons:
            raise DataIntegrityError(f"[{lg}] zniknęłyby sezony: {sorted(missing_seasons)}")

        for sk in orig_seasons:
            orig_season = original["leagues"][lg]["seasons"][sk]
            upd_season = updated["leagues"][lg]["seasons"][sk]

            if orig_season.get("status") == "completed":
                orig_n = len(orig_season.get("matches", []))
                upd_n = len(upd_season.get("matches", []))
                if upd_n < orig_n:
                    raise DataIntegrityError(
                        f"[{lg}/{sk}] sezon zakończony skurczyłby się z {orig_n} do {upd_n} meczów"
                    )
            else:
                for pool_name in ("preseason", "mainSeason"):
                    orig_pool = orig_season.get(pool_name)
                    upd_pool = upd_season.get(pool_name)
                    if orig_pool is None:
                        continue
                    if upd_pool is None:
                        raise DataIntegrityError(f"[{lg}/{sk}] zniknęłaby pula '{pool_name}'")
                    orig_n = len(orig_pool.get("matches", []))
                    upd_n = len(upd_pool.get("matches", []))
                    if upd_n < orig_n:
                        raise DataIntegrityError(
                            f"[{lg}/{sk}/{pool_name}] terminarz skurczyłby się z {orig_n} do {upd_n} meczów"
                        )


# ----------------------------------------------------------------------------
# MAIN
# ----------------------------------------------------------------------------

FETCH_ATTEMPTS = 3


def fetch_with_retry(session, league_key, season_slug):
    """
    24score.com blokuje/ogranicza zapytania z serwerów GitHuba w sposób losowy (raz pada jedna liga,
    raz inna), więc pojedyncza porażka nie może kończyć sprawy: ponawiamy z rosnącą przerwą i świeżą sesją.
    Zwraca (mecze, sesja) — sesja może być nowa po ponowieniu.
    """
    last_err = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return fetch_league_season_raw(session, league_key, season_slug), session
        except Exception as e:  # sieć, HTTP 403/429/5xx, zmiana struktury strony
            last_err = e
            if attempt < FETCH_ATTEMPTS:
                wait = 4 * attempt + random.uniform(0, 3)
                print(f"[{league_key}] próba {attempt}/{FETCH_ATTEMPTS} nieudana ({type(e).__name__}: {e}) — ponawiam za {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
                session = requests.Session()
    raise last_err


def process_league(session, data, league_key):
    print(f"[{league_key}] pobieram...", file=sys.stderr)
    raw, _ = fetch_with_retry(session, league_key, CURRENT_SEASON_SLUG)
    print(f"[{league_key}] pobrano {len(raw)} meczów, merguję...", file=sys.stderr)
    league_data = data["leagues"].get(league_key)
    if league_data is None:
        raise RuntimeError(f"Ligi {league_key} nie ma jeszcze w data.json — dodaj ją ręcznie (teamMeta + sezony) przed pierwszym scrapem.")
    n_played = merge_league_current_season(league_data, raw)
    print(f"[{league_key}] OK — {n_played} rozegranych meczów w sezonie {CURRENT_SEASON_KEY}.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", help="Przecinkiem oddzielone klucze lig, np. NHL,AHL", default=None)
    args = parser.parse_args()

    only = set(k.strip().upper() for k in args.only.split(",")) if args.only else None
    league_keys = [k for k in LEAGUES if (only is None or k in only)]

    data = load_data_json(DATA_JSON_PATH)
    original_snapshot = json.loads(json.dumps(data))  # głęboka kopia do walidacji "przed/po"
    session = requests.Session()

    failures = {}   # liga -> tekst błędu
    for league_key in league_keys:
        try:
            process_league(session, data, league_key)
        except Exception as e:
            print(f"[{league_key}] BŁĄD: {type(e).__name__}: {e}", file=sys.stderr)
            failures[league_key] = f"{type(e).__name__}: {e}"
        time.sleep(random.uniform(2.0, 3.5))  # uprzejmy, nierówny odstęp między requestami

    # druga runda dla lig, które nie przeszły — po dłuższej przerwie, na świeżej sesji
    if failures:
        print(f"Druga runda dla: {', '.join(failures)} (za 60 s)", file=sys.stderr)
        time.sleep(60)
        session = requests.Session()
        for league_key in list(failures):
            try:
                process_league(session, data, league_key)
                del failures[league_key]
            except Exception as e:
                print(f"[{league_key}] BŁĄD (druga runda): {type(e).__name__}: {e}", file=sys.stderr)
                failures[league_key] = f"{type(e).__name__}: {e}"
            time.sleep(random.uniform(3.0, 5.0))

    try:
        validate_data_integrity(original_snapshot, data)
    except DataIntegrityError as e:
        print(f"KONTROLA INTEGRALNOŚCI NIE PRZESZŁA — data.json NIE ZOSTAŁ ZAPISANY: {e}", file=sys.stderr)
        sys.exit(2)

    save_data_json(DATA_JSON_PATH, data)
    print(f"Zapisano {DATA_JSON_PATH}.", file=sys.stderr)

    if failures:
        print(f"Ligi z błędem (dane NIEZAKTUALIZOWANE): {', '.join(failures)}", file=sys.stderr)
        for lg, err in failures.items():   # pojawia się w panelu Annotations w GitHub Actions
            print(f"::warning title=Scraper {lg}::{err[:300]}")
        sys.exit(1)


if __name__ == "__main__":
    main()
