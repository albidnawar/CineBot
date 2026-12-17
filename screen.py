"""Where is the SCREEN banner over each hall's seat map?

"Middle seats" means the seats straight in line with the SCREEN (স্ক্রিন) banner on the booking page.
The banner is not exactly over the middle of the seat columns, and the offset differs per hall, so
we measure it once per hall from the real page and remember it in hall_centres.json.

How: open the public seat page, read the banner's centre x and every seat's x, fit a straight line
x = a*column + b through the seats (using the API's column numbers), and solve for the column whose
x equals the banner centre. Needs no login, only a show of that hall that is open for booking.
"""
import json
import os
import threading
from datetime import date

import cineplex as c

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "hall_centres.json")
_lock = threading.Lock()
_busy = set()

_JS = r"""() => {
  const area = e => { const r = e.getBoundingClientRect(); return r.width * r.height; };
  const cs = [...document.querySelectorAll('*')].filter(e => /SCREEN/i.test(e.innerText || '')
             && (e.innerText || '').length < 40 && area(e) > 0).sort((a, b) => area(a) - area(b));
  if (!cs.length) return null;
  const r = cs[0].getBoundingClientRect();
  const seats = [...document.querySelectorAll('[aria-label^="Row"]')].map(e => {
    const q = e.getBoundingClientRect(); const m = /Row (\w+) seat (\w+)/.exec(e.getAttribute('aria-label') || '');
    return m ? {label: m[2], x: q.x + q.width / 2} : null; }).filter(Boolean);
  return {banner: r.x + r.width / 2, seats};
}"""


def load():
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def get_centre(hall_id):
    """Column number (can be fractional) straight under the SCREEN banner, or None if not measured yet."""
    e = load().get(hall_id)
    return e["centre"] if e else None


def measure(show_id):
    """Open the seat page of one show and return the banner's position in column units."""
    from playwright.sync_api import sync_playwright
    import hold
    with sync_playwright() as p:
        b = hold.launch(p, headless=True)
        try:
            pg = b.new_page(viewport={"width": 1400, "height": 1000})
            pg.goto(f"{c.SITE}/shows/{show_id}/seats", wait_until="networkidle")
            pg.wait_for_timeout(2000)
            d = pg.evaluate(_JS)
        finally:
            b.close()
    if not d or len(d["seats"]) < 10:
        raise RuntimeError("seat map or SCREEN banner not found on the page")
    api = {s["label"]: s for s in c.get_availability(show_id)["seats"]}
    pts = [(api[s["label"]]["column"], s["x"]) for s in d["seats"]
           if s["label"] in api and api[s["label"]].get("width", 1) == 1]
    n = len(pts)
    mx, my = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    a = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx          # pixels per column (negative if mirrored)
    b0 = my - a * mx
    worst = max(abs(a * col + b0 - x) for col, x in pts)
    if abs(a) < 10 or worst > abs(a) * 0.6:
        raise RuntimeError(f"seat positions don't fit a straight grid (worst error {worst:.0f}px)")
    return (d["banner"] - b0) / a


def calibrate(show):
    """Measure one hall (from a bookable show) and save it."""
    centre = measure(show["id"])
    with _lock:
        data = load()
        data[show["hallId"]] = {"centre": round(centre, 3), "venueId": show["venueId"],
                                "measured": date.today().isoformat()}
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
    return centre


def calibrate_missing(shows, log=print):
    """For every hall in `shows` that has no saved measurement, measure it (needs a bookable show).
    Runs in the calling thread; the app calls it from a background thread."""
    known = load()
    todo = {}
    for s in shows:
        if s["hallId"] not in known and s["hallId"] not in _busy and c.is_bookable_online(s):
            todo.setdefault(s["hallId"], s)
    for hid, s in todo.items():
        _busy.add(hid)
        try:
            log(f"measuring where the SCREEN is over hall {hid[:6]} ...")
            log(f"hall {hid[:6]}: screen is over column {calibrate(s):.2f}")
        except Exception as e:  # noqa: BLE001
            log(f"could not measure hall {hid[:6]}: {e}")
        finally:
            _busy.discard(hid)
