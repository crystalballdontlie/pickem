#!/usr/bin/env python3
"""
Nightly update for the NBA over/under pool.

1. Pulls every final regular-season game from balldontlie (free tier) and
   counts wins/losses per team.
2. Cross-checks those records against ESPN's public standings endpoint.
3. Scores everyone's over/under picks and writes site/data/pool.json,
   which the static site reads.

Standard library only, so the GitHub Action needs no pip install.

Usage:
  BALLDONTLIE_API_KEY=... python scripts/update.py
  python scripts/update.py --fixtures tests/fixtures      # offline test run
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BDL_GAMES_URL = "https://api.balldontlie.io/v1/games"
ESPN_STANDINGS_URL = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"

# Free tier allows 5 requests/minute; 13s between calls stays safely under it.
BDL_REQUEST_GAP_SECONDS = 13

# Canonical NBA abbreviations -> (display name, conference)
TEAMS = {
    "ATL": ("Atlanta Hawks", "East"), "BOS": ("Boston Celtics", "East"),
    "BKN": ("Brooklyn Nets", "East"), "CHA": ("Charlotte Hornets", "East"),
    "CHI": ("Chicago Bulls", "East"), "CLE": ("Cleveland Cavaliers", "East"),
    "DAL": ("Dallas Mavericks", "West"), "DEN": ("Denver Nuggets", "West"),
    "DET": ("Detroit Pistons", "East"), "GSW": ("Golden State Warriors", "West"),
    "HOU": ("Houston Rockets", "West"), "IND": ("Indiana Pacers", "East"),
    "LAC": ("LA Clippers", "West"), "LAL": ("Los Angeles Lakers", "West"),
    "MEM": ("Memphis Grizzlies", "West"), "MIA": ("Miami Heat", "East"),
    "MIL": ("Milwaukee Bucks", "East"), "MIN": ("Minnesota Timberwolves", "West"),
    "NOP": ("New Orleans Pelicans", "West"), "NYK": ("New York Knicks", "East"),
    "OKC": ("Oklahoma City Thunder", "West"), "ORL": ("Orlando Magic", "East"),
    "PHI": ("Philadelphia 76ers", "East"), "PHX": ("Phoenix Suns", "West"),
    "POR": ("Portland Trail Blazers", "West"), "SAC": ("Sacramento Kings", "West"),
    "SAS": ("San Antonio Spurs", "West"), "TOR": ("Toronto Raptors", "East"),
    "UTA": ("Utah Jazz", "West"), "WAS": ("Washington Wizards", "East"),
}

# ESPN and people typing picks use other codes; map them to the canonical ones.
ALIASES = {
    "GS": "GSW", "NO": "NOP", "NOR": "NOP", "NY": "NYK", "SA": "SAS",
    "UTAH": "UTA", "WSH": "WAS", "PHO": "PHX", "BRK": "BKN", "BRO": "BKN",
    "CHO": "CHA", "LA": "LAC",
}


def norm_team(code: str) -> str:
    c = (code or "").strip().upper()
    return ALIASES.get(c, c)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_json(url: str, headers: dict | None = None, retries: int = 5) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "nba-ou-pool/1.0", **(headers or {})})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise SystemExit(
                    "balldontlie returned 401: the API key is missing or invalid. "
                    "Set the BALLDONTLIE_API_KEY repository secret."
                ) from e
            if e.code == 429 or e.code >= 500:
                wait = 30 * (attempt + 1)
                print(f"  HTTP {e.code} from {url.split('?')[0]}; retrying in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except urllib.error.URLError as e:
            wait = 10 * (attempt + 1)
            print(f"  network error ({e.reason}); retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"Giving up on {url.split('?')[0]} after {retries} attempts")


# --------------------------------------------------------------------------- #
# balldontlie: primary source
# --------------------------------------------------------------------------- #
def fetch_bdl_games(season: int, api_key: str) -> list[dict]:
    """All games for the season from the 'regular' and 'ist' (NBA Cup) feeds,
    de-duplicated by id. Cup group/knockout games count in the standings; the
    Cup championship game does not, and is filtered out in count_records()."""
    games: dict[int, dict] = {}
    first = True
    for season_type in ("regular", "ist"):
        cursor = None
        while True:
            params = [("seasons[]", season), ("season_type", season_type), ("per_page", 100)]
            if cursor:
                params.append(("cursor", cursor))
            url = f"{BDL_GAMES_URL}?{urllib.parse.urlencode(params)}"
            if not first:
                time.sleep(BDL_REQUEST_GAP_SECONDS)
            first = False
            try:
                page = http_json(url, {"Authorization": api_key})
            except urllib.error.HTTPError as e:
                if season_type == "ist" and e.code == 400:
                    print("  'ist' season_type not accepted; relying on the regular feed", file=sys.stderr)
                    break
                raise
            for g in page.get("data", []):
                games[g["id"]] = g
            cursor = (page.get("meta") or {}).get("next_cursor")
            print(f"  balldontlie {season_type}: {len(games)} games so far")
            if not cursor:
                break
    return list(games.values())


def is_final(game: dict) -> bool:
    state = game.get("status_state")
    if state:
        return state == "final"
    return str(game.get("status", "")).lower().startswith("final")


def counts_in_standings(game: dict) -> bool:
    if game.get("postseason"):
        return False
    if (game.get("ist_stage") or "").lower() == "championship":
        return False  # NBA Cup final doesn't count toward the 82-game record
    return is_final(game)


def count_records(games: list[dict]) -> tuple[dict[str, dict], str | None]:
    rec = {abbr: {"w": 0, "l": 0} for abbr in TEAMS}
    last_date = None
    seen: set = set()
    for g in games:
        if g.get("id") in seen or not counts_in_standings(g):
            continue
        seen.add(g.get("id"))
        home = norm_team(g["home_team"]["abbreviation"])
        away = norm_team(g["visitor_team"]["abbreviation"])
        hs, vs = g.get("home_team_score") or 0, g.get("visitor_team_score") or 0
        if home not in rec or away not in rec or hs == vs:
            continue
        winner, loser = (home, away) if hs > vs else (away, home)
        rec[winner]["w"] += 1
        rec[loser]["l"] += 1
        d = g.get("date", "")[:10]
        if d and (last_date is None or d > last_date):
            last_date = d
    return rec, last_date


# --------------------------------------------------------------------------- #
# ESPN: cross-check only
# --------------------------------------------------------------------------- #
def _walk_entries(node):
    if isinstance(node, dict):
        if isinstance(node.get("entries"), list):
            yield from node["entries"]
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _walk_entries(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_entries(v)


def parse_espn(doc: dict) -> dict[str, dict]:
    out = {}
    for entry in _walk_entries(doc):
        abbr = norm_team((entry.get("team") or {}).get("abbreviation", ""))
        if abbr not in TEAMS or abbr in out:
            continue
        stats = {s.get("name"): s.get("value") for s in entry.get("stats", []) if isinstance(s, dict)}
        if stats.get("wins") is None or stats.get("losses") is None:
            continue
        out[abbr] = {"w": int(stats["wins"]), "l": int(stats["losses"])}
    return out


def fetch_espn(season: int) -> dict[str, dict] | None:
    # ESPN labels seasons by the year they end (2026-27 -> 2027)
    url = f"{ESPN_STANDINGS_URL}?season={season + 1}"
    try:
        return parse_espn(http_json(url, retries=3))
    except Exception as e:  # the check is best-effort; never fail the run over it
        print(f"  ESPN check unavailable: {e}", file=sys.stderr)
        return None


def cross_check(primary: dict, espn: dict | None) -> dict:
    if not espn or len(espn) < len(TEAMS):
        return {"status": "unavailable", "mismatches": []}
    mismatches = [
        {"team": t, "balldontlie": f"{primary[t]['w']}-{primary[t]['l']}",
         "espn": f"{espn[t]['w']}-{espn[t]['l']}"}
        for t in sorted(TEAMS)
        if (primary[t]["w"], primary[t]["l"]) != (espn[t]["w"], espn[t]["l"])
    ]
    return {"status": "mismatch" if mismatches else "match", "mismatches": mismatches}


def settle_mismatches(check: dict, previous: dict | None) -> dict:
    """ESPN often posts a final score minutes before balldontlie does, so a run right after a
    game can disagree briefly. Only report a team once it disagreed on the previous run too;
    newer disagreements are kept under "recent" so the next run can confirm them."""
    raw = check.get("mismatches", [])
    if not raw:
        return {"status": check["status"], "mismatches": [], "recent": []}
    prev = (previous or {}).get("check") or {}
    seen_before = {m["team"] for m in prev.get("mismatches", []) + prev.get("recent", [])}
    confirmed = [m for m in raw if m["team"] in seen_before]
    recent = [m for m in raw if m["team"] not in seen_before]
    return {"status": "mismatch" if confirmed else "settling", "mismatches": confirmed, "recent": recent}


# --------------------------------------------------------------------------- #
# Pool inputs
# --------------------------------------------------------------------------- #
def _csv_rows(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as f:
        lines = [ln for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
    return list(csv.DictReader(lines))


def load_lines(path: Path) -> dict[str, float]:
    lines = {}
    for row in _csv_rows(path):
        team = norm_team(row.get("team", ""))
        if team not in TEAMS:
            raise SystemExit(f"lines.csv: unknown team code '{row.get('team')}'")
        lines[team] = float(row["line"])
    missing = sorted(set(TEAMS) - set(lines))
    if missing:
        print(f"  warning: no line set for {', '.join(missing)}", file=sys.stderr)
    return lines


PICK_WORDS = {"O": "over", "OVER": "over", "U": "under", "UNDER": "under"}


def load_picks(path: Path) -> list[dict]:
    people = []
    for row in _csv_rows(path):
        name = (row.pop("name", "") or "").strip()
        lock_raw = row.pop("locks", "") or ""
        if not name:
            continue
        picks = {}
        for col, val in row.items():
            if col is None:
                continue
            team = norm_team(col)
            if team not in TEAMS:
                raise SystemExit(f"picks.csv: unknown team column '{col}'")
            v = (val or "").strip().upper()
            if v:
                if v not in PICK_WORDS:
                    raise SystemExit(f"picks.csv: {name} has '{val}' for {team}; use O or U")
                picks[team] = PICK_WORDS[v]
        lock_notes: list[str] = []
        people.append({"name": name, "picks": picks, "locks": parse_locks(lock_raw, name, lock_notes)})
        for w in lock_notes:
            print(f"  note: {w}", file=sys.stderr)
    return people


# --------------------------------------------------------------------------- #
# Google Form responses (published as CSV from the linked Google Sheet)
# --------------------------------------------------------------------------- #
NICKNAMES = {
    "ATL": "Hawks", "BOS": "Celtics", "BKN": "Nets", "CHA": "Hornets", "CHI": "Bulls",
    "CLE": "Cavaliers", "DAL": "Mavericks", "DEN": "Nuggets", "DET": "Pistons",
    "GSW": "Warriors", "HOU": "Rockets", "IND": "Pacers", "LAC": "Clippers",
    "LAL": "Lakers", "MEM": "Grizzlies", "MIA": "Heat", "MIL": "Bucks",
    "MIN": "Timberwolves", "NOP": "Pelicans", "NYK": "Knicks", "OKC": "Thunder",
    "ORL": "Magic", "PHI": "76ers", "PHX": "Suns", "POR": "Trail Blazers",
    "SAC": "Kings", "SAS": "Spurs", "TOR": "Raptors", "UTA": "Jazz", "WAS": "Wizards",
}
_NUMBER = re.compile(r"(?<![\w.])(\d{1,2}(?:\.\d)?)(?![\w.])")


def team_in_header(header: str) -> str | None:
    """Which team a form question is about, e.g. 'Atlanta Hawks: 41.5 wins' -> ATL.
    Also handles grid questions, whose columns look like 'Picks [Atlanta Hawks]'."""
    h = header.lower()
    found = [abbr for abbr, nick in NICKNAMES.items()
             if re.search(rf"(?<![a-z]){re.escape(nick.lower())}(?![a-z])", h)]
    return found[0] if len(found) == 1 else None


def line_in_header(header: str) -> float | None:
    nums = _NUMBER.findall(header)
    return float(nums[-1]) if nums else None


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "nba-ou-pool/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8-sig")
        except urllib.error.URLError as e:
            if attempt == 2:
                raise SystemExit(f"Couldn't download the Google Form responses: {e}") from e
            time.sleep(10)
    return ""


CITY_WORDS = {
    "atlanta": "ATL", "boston": "BOS", "brooklyn": "BKN", "charlotte": "CHA", "chicago": "CHI",
    "cleveland": "CLE", "dallas": "DAL", "denver": "DEN", "detroit": "DET", "golden state": "GSW",
    "houston": "HOU", "indiana": "IND", "memphis": "MEM", "miami": "MIA", "milwaukee": "MIL",
    "minnesota": "MIN", "new orleans": "NOP", "new york": "NYK", "oklahoma city": "OKC",
    "orlando": "ORL", "philadelphia": "PHI", "philly": "PHI", "phoenix": "PHX", "portland": "POR",
    "sacramento": "SAC", "san antonio": "SAS", "toronto": "TOR", "utah": "UTA", "washington": "WAS",
    "sixers": "PHI", "cavs": "CLE", "mavs": "DAL", "wolves": "MIN", "blazers": "POR", "dubs": "GSW",
    "okc": "OKC",
}


def teams_in_text(text: str) -> list[str]:
    """Teams named in free text such as 'Wizards over, Boston, NYK'. Nicknames first,
    then city names and common short forms, then team codes."""
    t = " " + re.sub(r"[^a-z0-9 ]", " ", text.lower()) + " "
    found = []
    for abbr, nick in NICKNAMES.items():
        if f" {nick.lower()} " in t:
            found.append(abbr)
    if found:
        return found
    for word, abbr in CITY_WORDS.items():
        if f" {word} " in t and abbr not in found:
            found.append(abbr)
    if found:
        return found
    for tok in re.findall(r"[A-Za-z]{2,4}", text):
        code = norm_team(tok)
        if tok.isupper() and tok != "LA" and code in TEAMS and code not in found:
            found.append(code)
    return found


def parse_locks(raw: str, name: str, warnings: list[str], limit: int = 3) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return []
    locks: list[str] = []
    for piece in re.split(r"[,;/\n]|\band\b|&", raw):
        if not piece.strip():
            continue
        teams = teams_in_text(piece)
        if len(teams) == 1:
            if teams[0] not in locks:
                locks.append(teams[0])
        else:
            warnings.append(f"{name}'s lock '{piece.strip()}' doesn't name one team; it was skipped.")
    if len(locks) > limit:
        warnings.append(f"{name} listed {len(locks)} locks; only the first {limit} count.")
        locks = locks[:limit]
    return locks


def parse_form_csv(text: str, lines: dict[str, float]) -> tuple[list[dict], list[str], int]:
    """Returns (people, warnings, response_count). Each person's latest response wins."""
    if text.lstrip().startswith("<"):
        raise SystemExit(
            "The PICKS_CSV_URL link returned a web page instead of a CSV file. In the responses "
            "sheet use File > Share > Publish to web, choose the responses tab and "
            "'Comma-separated values (.csv)', and copy that link.")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        return [], ["The Google Form has no responses yet."], 0
    header, body = rows[0], [r for r in rows[1:] if any(c.strip() for c in r)]
    warnings: list[str] = []

    name_col = next((i for i, h in enumerate(header) if "name" in h.lower() and not team_in_header(h)), None)
    if name_col is None:
        name_col = next((i for i, h in enumerate(header) if "email" in h.lower()), None)
    if name_col is None:
        raise SystemExit("The form needs a question with 'name' in its title (for example 'Your name').")

    lock_col = next((i for i, h in enumerate(header)
                     if "lock" in h.lower() and i != name_col and not side_bet_def(h)), None)
    lock_limit = 3
    if lock_col is not None:
        m = re.search(r"\b(one|two|three|four|five|\d)\b[^.]*\block", header[lock_col].lower())
        words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
        if m:
            lock_limit = words.get(m.group(1)) or int(m.group(1))

    side_cols = {i: d for i, d in ((i, side_bet_def(h)) for i, h in enumerate(header)) if d}

    team_cols: dict[int, str] = {}
    for i, h in enumerate(header):
        if i in side_cols:
            continue
        # Team questions have short titles ("Atlanta Hawks 43.5"); long ones are side questions.
        abbr = team_in_header(h) if len(h.split()) <= 10 else None
        if i in (name_col, lock_col) or not abbr:
            continue
        if abbr in team_cols.values():
            warnings.append(f"The form has more than one question about the {TEAMS[abbr][0]}; using the first.")
            continue
        team_cols[i] = abbr
        form_line = line_in_header(h)
        if form_line is not None and abbr in lines and form_line != lines[abbr]:
            warnings.append(f"The form shows {form_line} for the {TEAMS[abbr][0]} but lines.csv has "
                            f"{lines[abbr]}. Scoring uses lines.csv.")
    missing = [TEAMS[a][0] for a in sorted(TEAMS) if a not in team_cols.values()]
    if missing:
        warnings.append(f"No form question found for: {', '.join(missing)}.")

    latest: dict[str, dict] = {}
    for r in body:
        name = " ".join((r[name_col] if name_col < len(r) else "").split())
        if not name:
            continue
        picks = {}
        for i, abbr in team_cols.items():
            raw = (r[i] if i < len(r) else "").strip()
            word = raw.split()[0].upper() if raw else ""
            if word in PICK_WORDS:
                picks[abbr] = PICK_WORDS[word]
            elif raw:
                warnings.append(f"{name}'s answer '{raw}' for the {TEAMS[abbr][0]} isn't Over or Under; left blank.")
        lock_raw = r[lock_col] if lock_col is not None and lock_col < len(r) else ""
        entry_warnings: list[str] = []
        locks = parse_locks(lock_raw, name, entry_warnings, lock_limit)
        side = {d["number"]: " ".join(r[i].split()) for i, d in side_cols.items()
                if i < len(r) and r[i].strip()}
        latest[name.casefold()] = {"name": name, "picks": picks, "locks": locks, "side": side,
                                   "notes": entry_warnings}  # later rows replace earlier ones
    people = list(latest.values())
    for p in people:
        warnings.extend(p.pop("notes"))
        missing_lock_picks = [a for a in p["locks"] if a not in p["picks"]]
        if missing_lock_picks:
            warnings.append(f"{p['name']} locked {', '.join(missing_lock_picks)} without picking a side.")
    return people, warnings, len(body)


# --------------------------------------------------------------------------- #
# Side bets
# --------------------------------------------------------------------------- #
SIDE_BET_ANTE = 5
AUTO_SIDE_BETS = {1: "slowest_first_win", 2: "first_to_20"}


def side_bet_def(header: str) -> dict | None:
    """'$5 Side Bet #2 - Out the Gate Excellence / *Who will be the first team to 20 wins?' ->
    {number: 2, title: 'Out the Gate Excellence', question: 'Who will be the first team to 20 wins?'}"""
    m = re.search(r"side bet\s*#\s*(\d+)\s*[-\u2013\u2014:]?\s*([^\n]*)", header, re.I)
    if not m:
        return None
    q = next((ln.strip().lstrip("*").strip() for ln in header.splitlines() if ln.strip().startswith("*")), "")
    return {"number": int(m.group(1)), "title": m.group(2).strip() or f"Side bet #{m.group(1)}", "question": q}


def side_bet_defs(text: str) -> list[dict]:
    try:
        header = next(csv.reader(io.StringIO(text, newline="")))
    except StopIteration:
        return []
    defs = [d for d in (side_bet_def(h) for h in header) if d]
    return sorted({d["number"]: d for d in defs}.values(), key=lambda d: d["number"])


def team_game_logs(games: list[dict]) -> dict[str, list[dict]]:
    """Each team's counted regular-season games in order: [{date, won, wins_after}]."""
    seen, rows = set(), []
    for g in games:
        if g.get("id") in seen or not counts_in_standings(g):
            continue
        seen.add(g.get("id"))
        hs, vs = g.get("home_team_score") or 0, g.get("visitor_team_score") or 0
        if hs == vs:
            continue
        rows.append(g)
    rows.sort(key=lambda g: (g.get("datetime") or g.get("date") or "", g.get("id") or 0))
    logs: dict[str, list[dict]] = {a: [] for a in TEAMS}
    for g in rows:
        home = norm_team(g["home_team"]["abbreviation"])
        away = norm_team(g["visitor_team"]["abbreviation"])
        if home not in logs or away not in logs:
            continue
        home_won = g["home_team_score"] > g["visitor_team_score"]
        for team, won in ((home, home_won), (away, not home_won)):
            prev = logs[team][-1]["wins_after"] if logs[team] else 0
            logs[team].append({"date": (g.get("date") or "")[:10], "won": won, "wins_after": prev + won})
    return logs


def _team_list(abbrs) -> str:
    names = [TEAMS[a][0] for a in abbrs]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def auto_side_bet(kind: str, logs: dict[str, list[dict]]) -> dict:
    """Result and per-team status for the bets the game results can settle."""
    if kind == "slowest_first_win":
        first = {a: next((i + 1 for i, g in enumerate(log) if g["won"]), None) for a, log in logs.items()}
        winless = [a for a, n in first.items() if n is None]
        status = {}
        for a, log in logs.items():
            status[a] = (f"first win in game {first[a]}" if first[a]
                         else f"still winless (0-{len(log)})" if log else "hasn't played")
        if not any(logs.values()):
            return {"final": False, "teams": [], "summary": "Starts on opening night.", "status": status}
        if winless:
            longest = sorted(winless, key=lambda a: -len(logs[a]))
            return {"final": False, "teams": [], "status": status,
                    "summary": f"Still winless: " + ", ".join(f"{TEAMS[a][0]} (0-{len(logs[a])})" for a in longest) + "."}
        worst = max(first.values())
        teams = sorted(a for a, n in first.items() if n == worst)
        return {"final": True, "teams": teams, "status": status,
                "summary": f"{_team_list(teams)}: first win came in game {worst}."}

    if kind == "first_to_20":
        dated = []
        for a, log in logs.items():
            hit = next((g["date"] for g in log if g["wins_after"] >= 20), None)
            if hit:
                dated.append((hit, a))
        wins = {a: (log[-1]["wins_after"] if log else 0) for a, log in logs.items()}
        status = {a: f"{wins[a]} wins" for a in logs}
        if dated:
            day = min(d for d, _ in dated)
            teams = sorted(a for d, a in dated if d == day)
            note = " on the same night" if len(teams) > 1 else ""
            return {"final": True, "teams": teams, "status": status,
                    "summary": f"{_team_list(teams)} reached 20 wins first{note} ({day})."}
        top = max(wins.values()) if wins else 0
        if top == 0:
            return {"final": False, "teams": [], "status": status, "summary": "Starts on opening night."}
        leaders = sorted(a for a, w in wins.items() if w == top)
        return {"final": False, "teams": [], "status": status,
                "summary": f"Closest: {_team_list(leaders)} with {top} wins."}
    raise ValueError(kind)


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split())


def answer_key(answer: str) -> tuple[str, str]:
    teams = teams_in_text(answer)
    if len(teams) == 1:
        return teams[0], TEAMS[teams[0]][0]
    return "text:" + _norm(answer), answer


def answer_matches(answer: str, result: str) -> bool:
    """Same team, or for player/coach answers the same name (a last name alone counts)."""
    a_team, r_team = teams_in_text(answer), teams_in_text(result)
    if len(r_team) == 1 and len(a_team) == 1:
        return a_team == r_team
    a, r = _norm(answer), _norm(result)
    if not a or not r:
        return False
    return a == r or r.split()[-1] in a.split() or a in r.split()


def load_manual_side_bets(path: Path) -> dict[int, dict]:
    if not path.exists():
        return {}
    out = {}
    for row in _csv_rows(path):
        try:
            n = int((row.get("bet") or "").strip().lstrip("#"))
        except ValueError:
            continue
        result = (row.get("result") or "").strip()
        winners = [w.strip() for w in (row.get("winners") or "").split(";") if w.strip()]
        note = (row.get("note") or "").strip()
        if result or winners:
            out[n] = {"result": result, "winners": winners, "note": note}
    return out


def build_side_bets(defs: list[dict], people: list[dict], games: list[dict], manual: dict[int, dict]) -> list[dict]:
    logs = team_game_logs(games)
    bets = []
    for d in defs:
        n = d["number"]
        entries = [(p["name"], p["side"][n]) for p in people if p.get("side", {}).get(n)]
        auto = AUTO_SIDE_BETS.get(n)
        info = auto_side_bet(auto, logs) if auto else None
        man = manual.get(n)

        result_label, final, winners_by_rule = None, False, None
        if man:  # your entry in side_bets.csv always wins
            final = True
            result_label = man["result"] or None
            if man["winners"]:
                wanted = {w.casefold() for w in man["winners"]}
                winners_by_rule = {name for name, _ in entries if name.casefold() in wanted}
        elif info and info["final"]:
            final = True
            result_label = _team_list(info["teams"])

        def is_winner(name: str, answer: str) -> bool:
            if not final:
                return False
            if winners_by_rule is not None:
                return name in winners_by_rule
            if man and man["result"]:
                return answer_matches(answer, man["result"])
            if info and info["final"]:
                return answer_key(answer)[0] in info["teams"]
            return False

        groups: dict[str, dict] = {}
        for name, answer in entries:
            key, label = answer_key(answer)
            g = groups.setdefault(key, {"label": label, "names": [], "winner": False,
                                        "status": (info["status"].get(key) if info and key in TEAMS else None)})
            g["names"].append(name)
            g["winner"] = g["winner"] or is_winner(name, answer)
        winners = sorted({name for name, answer in entries if is_winner(name, answer)}, key=str.lower)
        pot = SIDE_BET_ANTE * len(entries)

        if man:
            summary = f"Result: {result_label}." if result_label else "Result posted."
            if man.get("note"):
                summary += " " + man["note"].rstrip(".") + "."
        elif info:
            summary = info["summary"]
        else:
            summary = "Result to be posted by the commissioner."
        bets.append({
            "number": n, "title": d["title"], "question": d["question"],
            "automatic": bool(auto) and not man, "final": final, "summary": summary,
            "result": result_label, "entrants": len(entries), "pot": pot,
            "winners": winners, "share": round(pot / len(winners), 2) if winners else None,
            "groups": sorted(groups.values(), key=lambda g: (not g["winner"], -len(g["names"]), g["label"].lower())),
        })
    return bets


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
def team_outlook(w: int, l: int, line: float | None, n_games: int) -> dict:
    gp = w + l
    remaining = max(n_games - gp, 0)
    proj = round(w / gp * n_games, 1) if gp else None
    out = {"gp": gp, "remaining": remaining, "proj": proj, "result": None, "lean": None}
    if line is None:
        return out
    max_w = w + remaining
    # A side is settled once it can no longer change.
    if w > line:
        out["result"] = "over"
    elif max_w < line:
        out["result"] = "under"
    elif remaining == 0 and w == line:
        out["result"] = "push"
    if proj is not None:
        out["lean"] = "over" if proj > line else "under" if proj < line else "even"
    return out


def flip_distance(w: int, l: int, line: float | None, n_games: int, outlook: dict) -> dict:
    """How many straight results against a team's current lean would flip its pace to the
    other side of the line. 1 means the next game decides which side it's on ("swing")."""
    out = {"flip_after": None, "flip_on": None, "swing": False}
    gp = w + l
    if line is None or not gp or outlook["result"]:
        return out
    lean = outlook["lean"]
    if lean == "even":
        out.update(flip_after=1, flip_on="either", swing=True)
        return out
    remaining = outlook["remaining"]
    for k in range(1, remaining + 1):
        pace = (w / (gp + k) if lean == "over" else (w + k) / (gp + k)) * n_games
        if (pace < line) if lean == "over" else (pace > line):
            out.update(flip_after=k, flip_on="loss" if lean == "over" else "win", swing=k == 1)
            break
    return out


def score_pick(pick: str | None, outlook: dict) -> str:
    if not pick:
        return "none"
    if outlook["result"]:
        return "push" if outlook["result"] == "push" else ("won" if outlook["result"] == pick else "lost")
    lean = outlook["lean"]
    if lean is None or lean == "even":
        return "even"
    return "on_pace" if lean == pick else "off_pace"


def build_payload(config, records, last_date, check, lines, people) -> dict:
    n = int(config.get("games_per_team", 82))
    teams = []
    outlooks = {}
    for abbr, (name, conf) in TEAMS.items():
        r = records[abbr]
        o = team_outlook(r["w"], r["l"], lines.get(abbr), n)
        o.update(flip_distance(r["w"], r["l"], lines.get(abbr), n, o))
        outlooks[abbr] = o
        over_n = sum(1 for p in people if p["picks"].get(abbr) == "over")
        under_n = sum(1 for p in people if p["picks"].get(abbr) == "under")
        teams.append({"abbr": abbr, "name": name, "conf": conf, "w": r["w"], "l": r["l"],
                      "line": lines.get(abbr), **o, "picked_over": over_n, "picked_under": under_n})
    teams.sort(key=lambda t: (-(t["w"] / t["gp"] if t["gp"] else 0), t["l"], t["abbr"]))

    players = []
    for p in people:
        locks = set(p.get("locks", []))
        states = {abbr: score_pick(p["picks"].get(abbr), outlooks[abbr]) for abbr in TEAMS}
        weight = {abbr: (2 if abbr in locks else 1) for abbr in TEAMS}
        won = sum(s == "won" for s in states.values())
        lost = sum(s == "lost" for s in states.values())
        on_pace = sum(s == "on_pace" for s in states.values())
        points = sum(weight[a] for a, s in states.items() if s == "won")
        pace_points = sum(weight[a] for a, s in states.items() if s == "on_pace")
        # Projected points that tonight's swing games could take away or add.
        swing_risk = sum(weight[a] for a, s in states.items() if outlooks[a]["swing"] and s == "on_pace")
        swing_gain = sum(weight[a] for a, s in states.items() if outlooks[a]["swing"] and s in ("off_pace", "even"))
        players.append({
            "name": p["name"],
            "picks": {a: {"pick": p["picks"].get(a), "state": s, "lock": a in locks,
                          "swing": bool(outlooks[a]["swing"] and p["picks"].get(a))} for a, s in states.items()},
            "locks": sorted(locks),
            "won": won, "lost": lost,
            "pushes": sum(s == "push" for s in states.values()),
            "on_pace": on_pace,
            "points": points,
            "projected": points + pace_points,
            "at_stake": swing_risk + swing_gain,
            "proj_low": points + pace_points - swing_risk,
            "proj_high": points + pace_points + swing_gain,
        })
    players.sort(key=lambda x: (-x["projected"], -x["points"], x["lost"], x["name"].lower()))
    rank = 0
    prev = None
    for i, pl in enumerate(players, 1):
        key = (pl["projected"], pl["points"], pl["lost"])
        if key != prev:
            rank, prev = i, key
        pl["rank"] = rank

    season = int(config["season"])
    return {
        "pool_name": config.get("pool_name", "NBA Over/Under Pool"),
        "demo": bool(config.get("demo", False)),
        "season": season,
        "season_label": f"{season}-{str(season + 1)[-2:]}",
        "games_per_team": n,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "last_game_date": last_date,
        "games_played_total": sum(t["gp"] for t in teams) // 2,
        "check": check,
        "teams": teams,
        "players": players,
    }


# --------------------------------------------------------------------------- #
# Keeping picks secret until the deadline
# --------------------------------------------------------------------------- #
def picks_hidden_until(config: dict, now: dt.datetime | None = None) -> dt.datetime | None:
    """The reveal time from config.json's hide_picks_until, if it hasn't passed yet."""
    raw = (config.get("hide_picks_until") or "").strip()
    if not raw:
        return None
    try:
        until = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise SystemExit(f"config.json: hide_picks_until must look like 2026-10-20T12:00:00-07:00, not '{raw}'")
    if until.tzinfo is None:
        raise SystemExit("config.json: hide_picks_until needs a time zone offset, e.g. -07:00 for Pacific daylight time")
    now = now or dt.datetime.now(dt.timezone.utc)
    return until if now < until else None


def redact_picks(payload: dict, until: dt.datetime) -> None:
    """Strip everything that would reveal someone's picks; keep who has entered."""
    names = sorted((p["name"] for p in payload["players"]), key=str.lower)
    payload["hidden"] = {"until": until.isoformat(), "entrants": names}
    payload["players"] = []
    for t in payload["teams"]:
        t["picked_over"] = t["picked_under"] = None
    for b in payload.get("side_bets", []):
        b["groups"], b["winners"], b["share"] = [], [], None
    n = len(payload.get("warnings") or [])
    payload["warnings"] = ([f"{n} note{'s' if n != 1 else ''} about entries will show here once picks are revealed."]
                           if n else [])


# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fixtures", type=Path, help="read bdl_games.json / espn.json from this folder instead of the network")
    ap.add_argument("--season", type=int, help="override config.json season (start year, e.g. 2026 for 2026-27)")
    ap.add_argument("--through", help="test mode: only count games on or before this date (YYYY-MM-DD)")
    ap.add_argument("--form-csv", type=Path, help="test: read Google Form responses from this local CSV file")
    ap.add_argument("--out", type=Path, default=ROOT / "site" / "data" / "pool.json")
    ap.add_argument("--root", type=Path, default=ROOT, help="folder holding config.json, lines.csv, picks.csv")
    args = ap.parse_args()

    config = json.loads((args.root / "config.json").read_text())
    if args.season:
        config["season"] = args.season
    season = int(config["season"])
    lines = load_lines(args.root / "lines.csv")
    form_url = os.environ.get("PICKS_CSV_URL", "").strip()
    warnings: list[str] = []
    if args.form_csv or form_url:
        if args.form_csv:
            text = args.form_csv.read_text(encoding="utf-8-sig")
        else:
            print("Fetching picks from the Google Form responses...")
            text = fetch_text(form_url)
        people, warnings, n_responses = parse_form_csv(text, lines)
        side_defs = side_bet_defs(text)
        picks_source = f"{len(people)} entries from the Google Form"
        if n_responses > len(people):
            picks_source += f" ({n_responses - len(people)} earlier resubmissions replaced)"
    else:
        people = load_picks(args.root / "picks.csv")
        side_defs = []
        picks_source = f"{len(people)} entries from picks.csv"
    print(f"  {picks_source}")
    hide_until = picks_hidden_until(config)
    if hide_until:
        print(f"  picks stay hidden until {hide_until.isoformat()}"
              + (f"; {len(warnings)} notes withheld from this public log" if warnings else ""))
    else:
        for w in warnings:
            print(f"  note: {w}")

    if args.fixtures:
        games = json.loads((args.fixtures / "bdl_games.json").read_text())
        espn_path = args.fixtures / "espn.json"
        espn = parse_espn(json.loads(espn_path.read_text())) if espn_path.exists() else None
    else:
        key = os.environ.get("BALLDONTLIE_API_KEY", "").strip()
        if not key:
            raise SystemExit("BALLDONTLIE_API_KEY is not set.")
        print(f"Fetching {season}-{str(season + 1)[-2:]} games from balldontlie...")
        games = fetch_bdl_games(season, key)
        print("Fetching ESPN standings for the cross-check...")
        espn = fetch_espn(season)

    test_note = None
    if args.through:
        try:
            dt.date.fromisoformat(args.through)
        except ValueError:
            raise SystemExit(f"--through must be a date like 2026-01-15, not '{args.through}'")
        games = [g for g in games if (g.get("date") or "")[:10] <= args.through]
        espn = None  # ESPN only has current standings, so it can't check a cutoff date
    if args.through or season != int(json.loads((args.root / "config.json").read_text())["season"]):
        label = f"{season}-{str(season + 1)[-2:]}"
        test_note = f"{label} season" + (f" through {args.through}" if args.through else "")

    records, last_date = count_records(games)
    check = cross_check(records, espn)
    try:
        previous = json.loads(args.out.read_text()) if args.out.exists() else None
    except (OSError, ValueError):
        previous = None
    if previous and (previous.get("season") != season or previous.get("test_note")):
        previous = None  # only compare with the last normal run of this season
    check = settle_mismatches(check, previous)
    if args.through:
        check["status"] = "skipped"
    payload = build_payload(config, records, last_date, check, lines, people)
    payload["test_note"] = test_note
    payload["picks_source"] = picks_source
    payload["warnings"] = warnings[:12]
    payload["side_bets"] = build_side_bets(side_defs, people, games,
                                           load_manual_side_bets(args.root / "side_bets.csv"))
    payload["hidden"] = None
    if hide_until:
        redact_picks(payload, hide_until)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=1) + "\n")
    print(f"Wrote {args.out.relative_to(ROOT) if args.out.is_relative_to(ROOT) else args.out}: "
          f"{payload['games_played_total']} games, {len(people)} players, ESPN check: {check['status']}")
    for m in check["mismatches"]:
        print(f"  MISMATCH {m['team']}: balldontlie {m['balldontlie']} vs ESPN {m['espn']}")
    for m in check.get("recent", []):
        print(f"  (new, rechecked next run) {m['team']}: balldontlie {m['balldontlie']} vs ESPN {m['espn']}")


if __name__ == "__main__":
    main()
