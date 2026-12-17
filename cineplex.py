"""Core helpers for the Star Cineplex seat bot: API client, matching, seat picking.

All public endpoints used here need no login:
  GET /catalog/api/venues          branches
  GET /catalog/api/movies          movie catalogue (also upcoming titles)
  GET /inventory/api/shows         every show visible for online sale (about today + 2 days)
  GET /inventory/api/shows/<id>/availability   per-seat status for one show
"""
import re
from datetime import date, datetime, timedelta, timezone

import requests

BASE = "https://api.kichole.com"
SITE = "https://starcineplex.com"
UA = {"User-Agent": "Mozilla/5.0"}

try:
    from zoneinfo import ZoneInfo
    DHAKA = ZoneInfo("Asia/Dhaka")
except Exception:  # tzdata missing on some Windows installs
    DHAKA = timezone(timedelta(hours=6))


DEFAULT_TIMEOUT = 15   # seconds; app.py lowers it for a few minutes around launch so a stuck request can't stall a check


def _get(path, timeout=None):
    r = requests.get(BASE + path, headers=UA, timeout=timeout or DEFAULT_TIMEOUT)
    r.raise_for_status()
    return r.json()


def tr(value):
    """Titles/names come as {'en': .., 'bn': ..} or plain strings."""
    if isinstance(value, dict):
        return value.get("en") or value.get("bn") or ""
    return value or ""


def get_venues():
    return [{"id": v["id"], "name": tr(v["name"]), "city": v.get("cityName")}
            for v in _get("/catalog/api/venues") if v.get("isActive", True)]


def get_movies():
    return [{"id": m["id"], "title": tr(m["title"]), "releaseDate": m.get("releaseDate"),
             "nowShowing": m.get("isNowShowing"), "upcoming": m.get("isUpcoming")}
            for m in _get("/catalog/api/movies")]


def get_shows():
    return _get("/inventory/api/shows")


def get_show(show_id):
    return _get(f"/inventory/api/shows/{show_id}")


def get_availability(show_id):
    return _get(f"/inventory/api/shows/{show_id}/availability")


def hold_policy(show_id):
    """The site's public rules for holding seats on a show ({} if it can't be read). When
    turnstileRequired is true the site wants a person to pass its security check (Cloudflare Turnstile)
    before a hold: a program can't do that, so the bot hands the last step to you instead."""
    try:
        p = _get(f"/inventory/api/shows/{show_id}/hold-policy")
        return p if isinstance(p, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def needs_human_check(policy):
    return bool(policy) and policy.get("turnstileRequired") is True


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def match_movies(movies, query):
    """Every word typed must appear in the title ('avengers doom' matches 'Avengers: Doomsday')."""
    words = _norm(query).split()
    if not words:
        return []
    return [m for m in movies if all(w in _norm(m["title"]) for w in words)]


def show_start(show):
    return datetime.strptime(f"{show['date']} {show['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=DHAKA)


def is_bookable_online(show, now=None):
    """Closed shows still report free seats in the API, so check the sales cutoff ourselves."""
    now = now or datetime.now(DHAKA)
    if show.get("status") != "Selling":
        return False
    if show.get("effectiveSalesChannel") == "Counter":
        return False
    cutoff = show.get("effectiveOnlineSalesCutoffMinutes")
    if cutoff is None:
        cutoff = show.get("onlineSalesCutoffMinutes")
    if cutoff is None:
        cutoff = 60
    return now < show_start(show) - timedelta(minutes=cutoff)


def filter_shows(shows, movie_ids, venue_ids, date_from, date_to, now=None, fmt="any"):
    """Shows for the chosen movie(s) and branches, inside the date range, bookable now, with free seats.
    fmt: 'any' keeps 2D and 3D; '3D' keeps only 3D shows."""
    out = []
    want = None if str(fmt).lower() == "any" else str(fmt).upper()
    for s in shows:
        if want and str(s.get("format") or "").upper() != want:
            continue
        if s["movieId"] not in movie_ids or s["venueId"] not in venue_ids:
            continue
        if not (date_from <= s["date"] <= date_to):
            continue
        if not is_bookable_online(s, now):
            continue
        if (s.get("availableSeats") or 0) <= 0:
            continue
        out.append(s)
    return sorted(out, key=lambda s: (s["date"], s["time"], s["venueId"]))


def price_map(show):
    return {p["category"]: p["price"] for p in show.get("pricing", [])}


def taka(paisa):
    return f"৳{paisa / 100:g}"


# --------------------------------------------------------------------------- seat picking

ROW_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # these halls skip the letters I and O


def row_letter(value):
    """Normalise the preferred row: 'd' -> 'D'; an old numeric setting 4 -> 'D' (the 4th row letter)."""
    v = str(value).strip().upper()
    if v.isdigit():
        return ROW_LETTERS[min(max(int(v), 1), len(ROW_LETTERS)) - 1]
    if len(v) == 1 and v.isalpha():
        return v
    raise ValueError("Preferred row must be a letter such as D")


def _rank(row):
    return (len(row) - 1) * 26 + ord(row[-1]) - 65


def _row_order(rows):
    # Row letters skip 'I' in these halls (A..H, J..N); plain alphabetical order = front to back.
    return sorted(set(rows), key=lambda r: (len(r), r))


ANCHOR_MIN = 2    # never take a lone seat in a row: a group sits in blocks of at least 2 (the very last 1 may be alone)


def _runs(seats):
    """Contiguous runs of free seats in one row, left to right (a gap or an aisle ends a run)."""
    runs, cur = [], []
    for s in sorted(seats, key=lambda s: s["column"]):
        if cur and s["column"] == cur[-1]["column"] + cur[-1].get("width", 1):
            cur.append(s)
        else:
            if cur:
                runs.append(cur)
            cur = [s]
    if cur:
        runs.append(cur)
    return runs


def _windows(runs, size):
    """Every block of `size` side-by-side seats."""
    for run in runs:
        for i in range(len(run) - size + 1):
            yield run[i:i + size]


def _span(block):
    return block[0]["column"], block[-1]["column"] + block[-1].get("width", 1)


def _mid(block):
    return sum(s["column"] for s in block) / len(block)


def _lined_up(a, b):
    """0 = one block sits fully inside the other's columns (straight behind it), 1 = they only partly
    overlap, None = no column in common (not 'just behind')."""
    (a0, a1), (b0, b1) = _span(a), _span(b)
    if min(a1, b1) <= max(a0, b0):
        return None
    return 0 if (a0 <= b0 and b1 <= a1) or (b0 <= a0 and a1 <= b1) else 1


def _strict_group(by_row, rows, order, count, centre):
    """First row (in `order`) where the group can sit properly together, as
         (a) all `count` seats in one block, else
         (b) a block of 2 or more in this row and ALL the rest in ONE block in the row right behind it,
             lined up under/over the first block (the row in front only if there is no room behind).
       Returns (seats, row_index, description) or None."""
    lone = min(ANCHOR_MIN, count)
    for ridx in order:
        runs = _runs(by_row.get(rows[ridx], []))
        if not runs:
            continue
        one = min(_windows(runs, count), key=lambda b: abs(_mid(b) - centre), default=None)
        if one:
            return one, ridx, f"{count} together in row {rows[ridx]}"
        opts = []
        for size in range(count - 1, lone - 1, -1):          # biggest block in this row first
            for a in _windows(runs, size):
                for side, r2 in ((0, ridx + 1), (1, ridx - 1)):   # behind first, in front only as a last resort
                    if 0 <= r2 < len(rows):
                        for b in _windows(_runs(by_row.get(rows[r2], [])), count - size):
                            q = _lined_up(a, b)
                            if q is not None:
                                opts.append(((side, q, -size, abs(_mid(a) - centre)), a, b, r2))
        if opts:
            _, a, b, r2 = min(opts, key=lambda o: o[0])
            pos = "right behind" if r2 > ridx else "in front"
            return a + b, ridx, f"{len(a)} in row {rows[ridx]} + {len(b)} {pos} in row {rows[r2]}"
    return None


def _loose_group(by_row, rows, order, count, centre):
    """Last resort inside one show when no tidy group exists but there ARE pairs: a block of 2 or more in
    the earliest possible row, the rest in blocks of 2 or more (a final single seat is fine) in the nearest
    rows behind (then in front), as close to the first block as possible. Returns like _strict_group."""
    lone = min(ANCHOR_MIN, count)
    for ridx in order:
        runs = _runs(by_row.get(rows[ridx], []))
        best = None
        for size in range(count - 1, lone - 1, -1):
            for a in _windows(runs, size):
                got, used, rem, mid = list(a), [ridx], count - size, _mid(a)
                for r2 in [ridx + k for k in range(1, 4)] + [ridx - k for k in range(1, 4)]:
                    if rem == 0:
                        break
                    if not 0 <= r2 < len(rows):
                        continue
                    r2runs = _runs(by_row.get(rows[r2], []))
                    for want in range(rem, 0, -1):
                        if want == 1 and rem != 1:
                            break                                  # no lone seat unless it is the very last one
                        pick = min(_windows(r2runs, want), key=lambda b: abs(_mid(b) - mid), default=None)
                        if pick:
                            got += pick
                            used.append(r2)
                            rem -= want
                            break
                if rem == 0:
                    key = (len(used), -size, abs(mid - centre))
                    if best is None or key < best[0]:
                        best = (key, got, used)
        if best:
            _, got, used = best
            return got, ridx, "split into blocks over rows " + ", ".join(rows[i] for i in sorted(set(used)))
    return None


def pick_seats(seats, prices, count, target_row="D", centre=None):
    """Choose `count` seats so a group can sit together. Cheapest price category first, expensive last.

    `target_row` is a row LETTER (A = nearest the screen). Row search order, with preferred row D:
        D, then E, F, G ... toward the back one by one, and only after the last row, C, B, A.
    Within a category, in that row order, the first row that works wins:
        1. all seats side by side in one block (the block closest to `centre`: straight under the SCREEN banner)
        2. else a block of 2 or more here (never a lone seat) + all the rest in one block right behind it,
           lined up with it, so the friends stay together
    A category (or the mixed set of all categories) is only given up when no row has a tidy group.
    Only if nothing tidy exists anywhere in the hall: a looser split into blocks of 2+ over nearby rows.
    If the hall has no pair of seats together at all: nothing is picked ([]), so the caller moves on to the
    next show / hall / branch. Returns (picked_seats, note) or ([], reason).
    """
    rows = _row_order(s["row"] for s in seats)
    n = len(rows)
    if not n:   # the site sent an empty seat map
        return [], "the seat map is empty"
    want = row_letter(target_row)
    # the row with this letter; if this hall has no such row, the nearest one (ties go toward the back)
    target = min(range(n), key=lambda i: (abs(_rank(rows[i]) - _rank(want)), _rank(rows[i]) < _rank(want)))
    order = [target] + list(range(target + 1, n)) + list(range(target - 1, -1, -1))
    if centre is None:
        # Not measured (see screen.py). The SCREEN banner sat 0.35 of a seat right of the middle of the
        # whole map in all three Bali Arcade halls we measured, so use that until the hall is measured.
        cols = [s["column"] for s in seats]
        centre = (min(cols) + max(cols)) / 2 + 0.35

    free = [s for s in seats if s["status"] == "Available" and not s.get("onlineLocked")]
    if len(free) < count:
        return [], f"only {len(free)} seat(s) free, need {count}"

    def where(ridx):
        if ridx == target:
            return "your preferred row" if rows[ridx] == want else f"the nearest row to {want}"
        if ridx < target:
            k = target - ridx
            return f"{k} row{'s' if k > 1 else ''} closer to the screen"
        k = ridx - target
        return f"{k} row{'s' if k > 1 else ''} behind your preferred row"

    categories = sorted({s["category"] for s in free}, key=lambda c: prices.get(c, float("inf")))
    pools = [(cat, [s for s in free if s["category"] == cat]) for cat in categories]
    if len(categories) > 1:
        pools.append(("mixed categories", free))   # keeping friends together beats saving a few taka
    for finder in (_strict_group, _loose_group):
        for label, pool in pools:
            by_row = {}
            for s in pool:
                by_row.setdefault(s["row"], []).append(s)
            got = finder(by_row, rows, order, count, centre)
            if got:
                seats_, ridx, how = got
                return seats_, f"{how}, {label}, {where(ridx)}"
    need = min(ANCHOR_MIN, count)
    return [], f"no {need} seats together to start a group of {count}"


def describe_seats(seats, prices):
    def key(s):
        digits = re.sub(r"\D", "", s["label"])
        return (s["row"], int(digits) if digits else 0)
    labels = ", ".join(s["label"] for s in sorted(seats, key=key))
    total = sum(prices.get(s["category"], 0) for s in seats)
    cats = ", ".join(sorted({s["category"] for s in seats}))
    return f"{labels} ({cats}, {taka(total)} total)"


def date_range(start, end):
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
