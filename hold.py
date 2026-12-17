"""Seat holding through YOUR logged-in browser session.

Why a browser: the site's booking calls need your login. We never see or store your password or OTP.
You log in once yourself in a real browser window (python hold.py login); the session cookies are
saved to auth_state.json and reused headlessly, exactly like the site's own JavaScript does:

    1. GET  <site>/api/auth/token                      -> short-lived bearer token
    2. POST <api>/inventory/api/shows/<id>/lock-seats  {ticketId, bookingId, seatIds}

The hold lasts the show's holdDurationMinutes (2 minutes for the shows we saw). We do NOT extend it;
you must open the link and pay inside that window.

STATUS: the endpoint and payload were read from the site's own JavaScript. They have not been
exercised against a live logged-in session by the author, so the first real hold is the real test.
"""
import json
import os
import queue
import sys
import threading
import time
import uuid
from concurrent.futures import Future

from cineplex import BASE, SITE

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "auth_state.json")

# Shared by the scripts below. The login token comes from the website itself (starcineplex.com), the part
# most likely to be overloaded at launch, so it is fetched ahead of time and kept in the page
# (window.__cxTok) until shortly before it expires. Every network call has a timeout so a hung site can't
# freeze the browser worker.
_JS_TOKEN = """
const getToken = async (force, minLeftMs) => {
  const now = Date.now(), c = window.__cxTok;
  if (!force && c && c.exp - now > minLeftMs) return {token: c.token, cached: true, left: c.exp - now};
  const ctl = new AbortController(), to = setTimeout(() => ctl.abort(), 8000);
  let tr, raw;
  try {
    tr = await fetch('/api/auth/token', {credentials: 'include', cache: 'no-store', signal: ctl.signal});
    if (tr.status === 401) return {error: 'not_logged_in'};
    if (!tr.ok) return {error: 'token_http_' + tr.status};
    raw = await tr.text();
  } catch (e) {
    return {error: 'token_network: ' + e};
  } finally { clearTimeout(to); }
  let token = raw;
  try {
    const j = JSON.parse(raw);
    token = typeof j === 'string' ? j : (j.accessToken || j.access_token || j.token || j.jwt || '');
  } catch (e) {}
  if (!token) return {error: 'no_token_in_response', raw: raw.slice(0, 200)};
  let exp = now + 60000;                       // lifetime unknown: assume a minute
  try {                                         // a JWT says when it expires
    const p = JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
    if (p.exp && p.exp * 1000 - now > 5000) exp = p.exp * 1000;
  } catch (e) {}
  window.__cxTok = {token, exp};
  return {token, cached: false, left: exp - now};
};
"""

_JS_LOCK = """
async ({base, showId, seatIds, ticketId}) => {
""" + _JS_TOKEN + """
  for (let i = 0; i < 2; i++) {
    const t = await getToken(i > 0, 15000);   // second pass: the token was rejected, get a fresh one
    if (t.error) return {error: t.error, raw: t.raw};
    const ctl = new AbortController(), to = setTimeout(() => ctl.abort(), 15000);
    let r, body;
    try {
      r = await fetch(`${base}/inventory/api/shows/${showId}/lock-seats`, {
        method: 'POST', signal: ctl.signal,
        headers: {'Content-Type': 'application/json', 'Accept': 'application/json', 'Authorization': 'Bearer ' + t.token},
        credentials: 'include',
        body: JSON.stringify({ticketId, bookingId: ticketId, seatIds})
      });
      body = (await r.text()).slice(0, 600);
    } catch (e) {
      return {error: 'network: ' + e};
    } finally { clearTimeout(to); }
    if (r.status === 401 && i === 0) { window.__cxTok = null; continue; }
    return {status: r.status, body, tokenCached: t.cached};
  }
}
"""

# keep-alive: make sure a fresh token is cached; also tells us whether we are still logged in
_JS_KEEPALIVE = """
async ({minLeft}) => {
""" + _JS_TOKEN + """
  const t = await getToken(false, minLeft * 1000);
  return t.error ? {error: t.error} : {ok: true, cached: t.cached, left: Math.round(t.left / 1000)};
}
"""

_JS_LOGGED_IN = """
async () => {
  const r = await fetch('/api/auth/token', {credentials: 'include', cache: 'no-store'});
  return r.status;
}
"""


def launch(p, headless):
    """Use the installed Google Chrome; fall back to Playwright's Chromium if Chrome isn't found."""
    try:
        return p.chromium.launch(channel="chrome", headless=headless)
    except Exception as e:  # noqa: BLE001
        print(f"Google Chrome not available ({str(e).splitlines()[0]}), using bundled Chromium.")
        return p.chromium.launch(headless=headless)


def login():
    """Open a visible Chrome window, let the user log in, then save the session."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = launch(p, headless=False)
        ctx = b.new_context()
        pg = ctx.new_page()
        pg.goto(SITE)
        print("A browser window opened. Log in to Star Cineplex there (phone/OTP etc.).")
        input("When you are logged in, come back here and press Enter... ")
        status = pg.evaluate(_JS_LOGGED_IN)
        if status != 200:
            print(f"Warning: /api/auth/token answered {status}, so the site may not see you as logged in.")
        ctx.storage_state(path=STATE)
        b.close()
    print(f"Session saved to {STATE}. Keep that file private.")


CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]
DEBUG_PORT = 9222


def login_chrome():
    """Log in using a normal Chrome window (no automation flags), then copy the session.

    Starts your installed Chrome with a local debugging port and its own profile folder, opens the
    site, and waits for you to log in. Then it attaches, saves the cookies to auth_state.json and
    leaves the window alone. Close that Chrome window afterwards (the debugging port stays open
    to local programs while it is running).
    """
    import subprocess
    from playwright.sync_api import sync_playwright
    exe = next((p for p in CHROME_PATHS if os.path.exists(p)), None)
    if not exe:
        sys.exit("Could not find chrome.exe. Edit CHROME_PATHS in hold.py.")
    profile = os.path.join(HERE, "chrome-profile")
    subprocess.Popen([exe, f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={profile}",
                      "--no-first-run", "--no-default-browser-check", SITE])
    print("Chrome opened on the Star Cineplex site. Log in there yourself.")
    input("When you are fully logged in, come back here and press Enter... ")
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}")
        ctx = b.contexts[0]
        pg = next((x for x in ctx.pages if "starcineplex.com" in x.url), None) or ctx.new_page()
        if "starcineplex.com" not in pg.url:
            pg.goto(SITE)
        status = pg.evaluate(_JS_LOGGED_IN)
        ctx.storage_state(path=STATE)
        b.close()  # disconnects only; the Chrome window stays open
    if status == 200:
        print(f"Logged in. Session saved to {STATE}. You can close that Chrome window now.")
    else:
        print(f"Saved, but /api/auth/token answered {status}, so the site may not see you as logged in. "
              "Make sure you are logged in in that window, then run this again.")


class BrowserWorker(threading.Thread):
    """Keeps one headless browser (with your session) alive. Playwright's sync API must stay in one
    thread, so all work is queued to this thread."""

    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.ready = threading.Event()
        self.error = None
        self.p = None          # Playwright instance (lives in the worker thread)
        self.windows = []      # visible checkout windows we opened; kept so they stay open

    def submit(self, fn, *a):
        f = Future()
        self.q.put((fn, a, f))
        return f

    def run(self):
        try:
            from playwright.sync_api import sync_playwright
            if not os.path.exists(STATE):
                self.error = "no_session_file"
                return
            with sync_playwright() as p:
                self.p = p
                browser = launch(p, headless=True)
                ctx = browser.new_context(storage_state=STATE)
                page = ctx.new_page()
                page.goto(SITE, wait_until="domcontentloaded")
                self.ready.set()
                while True:
                    fn, a, fut = self.q.get()
                    try:
                        fut.set_result(fn(page, ctx, *a))
                    except Exception as e:  # noqa: BLE001
                        fut.set_exception(e)
        except Exception as e:  # noqa: BLE001
            self.error = str(e)


def _do_status(page, ctx):
    return page.evaluate(_JS_LOGGED_IN)


def _do_lock(page, ctx, show_id, seat_ids, ticket_id):
    res = page.evaluate(_JS_LOCK, {"base": BASE, "showId": show_id, "seatIds": seat_ids, "ticketId": ticket_id})
    if res.get("status") == 200:
        ctx.storage_state(path=STATE)  # keep refreshed cookies
    return res


def _do_keepalive(page, ctx, min_left):
    res = page.evaluate(_JS_KEEPALIVE, {"minLeft": min_left})
    if res.get("ok") and not res.get("cached"):
        ctx.storage_state(path=STATE)  # a fresh token was fetched: keep the refreshed cookies too
    return res


def keepalive(worker, min_left=60, timeout=20):
    """Keep a fresh login token cached in the browser (so a hold doesn't have to ask the website for one
    at the busiest moment) and report the login state: 'ok', 'not_logged_in', 'token_http_503', ..."""
    if not worker.ready.is_set():
        return worker.error or "browser_not_ready"
    res = worker.submit(_do_keepalive, min_left).result(timeout)
    return "ok" if res.get("ok") else res.get("error", "unknown")


def check_login(worker, timeout=30):
    if not worker.ready.wait(timeout):
        return worker.error or "browser_not_ready"
    return "ok" if worker.submit(_do_status).result(timeout) == 200 else "not_logged_in"


def lock_seats(worker, show_id, seat_ids, timeout=40):
    """Returns dict: ok, expires_at, ticket_id, error."""
    if not worker.ready.wait(timeout):
        return {"ok": False, "error": worker.error or "browser_not_ready"}
    ticket_id = str(uuid.uuid4())
    t0 = time.perf_counter()
    res = worker.submit(_do_lock, show_id, seat_ids, ticket_id).result(timeout)
    ms = int((time.perf_counter() - t0) * 1000)
    if res.get("error"):
        return {"ok": False, "error": res["error"], "ms": ms}
    if res.get("status") == 200:
        try:
            body = json.loads(res["body"])
        except Exception:  # noqa: BLE001
            body = {}
        return {"ok": True, "ticket_id": ticket_id, "ms": ms, "token_cached": res.get("tokenCached"),
                "expires_at": body.get("expiresAt") or body.get("ExpiresAt")}
    return {"ok": False, "error": f"HTTP {res.get('status')}: {res.get('body', '')[:200]}", "ms": ms}


DRAFT_KEY = "tenant-direct-checkout"  # sessionStorage key the site's checkout page reads


def open_checkout(worker, show_id, seat_ids, seat_labels, ticket_id, expires_at, timeout=60):
    """Open a visible Chrome window on THIS PC, logged in as you, with the site's own checkout draft
    already saved, then go to /checkout. The checkout page only recognises a hold when this draft is
    in the same browser tab's sessionStorage, which is why a plain link to the seats page shows the
    held seats as 'sold'. Returns the page URL, or raises."""
    from datetime import datetime, timedelta, timezone
    if not expires_at:
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    draft = {"showId": show_id, "seatIds": seat_ids, "seatLabels": seat_labels,
             "lockTicketId": ticket_id, "holdExpiresAt": expires_at}

    def task(page, ctx):
        b = launch(worker.p, headless=False)
        c2 = b.new_context(storage_state=STATE, no_viewport=True)
        pg = c2.new_page()
        pg.goto(SITE, wait_until="domcontentloaded")
        pg.evaluate("([k, d]) => sessionStorage.setItem(k, JSON.stringify(d))", [DRAFT_KEY, draft])
        pg.goto(f"{SITE}/checkout?lang=en", wait_until="domcontentloaded")
        pg.bring_to_front()
        worker.windows.append((b, c2, pg))  # keep references so the window is not closed
        return pg.url

    return worker.submit(task).result(timeout)


def open_page(url, browser="default"):
    """Open a page in a normal, visible browser on this PC (no automation, no bot window), so a real
    person can pass the site's security check and tap the seats themselves.
    browser="default": your default browser (log in there if the site asks).
    browser="bot": Chrome with the bot's own profile folder (chrome-profile), where you already logged in
    with `python hold.py login-chrome`. Returns a short description of what was opened."""
    import subprocess
    import webbrowser
    if browser == "bot":
        exe = next((p for p in CHROME_PATHS if os.path.exists(p)), None)
        profile = os.path.join(HERE, "chrome-profile")
        if exe and os.path.isdir(profile):
            subprocess.Popen([exe, f"--user-data-dir={profile}", "--no-first-run",
                              "--no-default-browser-check", url])
            return "Chrome (bot profile)"
    if not webbrowser.open(url, new=2):
        raise RuntimeError("no browser could be opened")
    return "your default browser"


if __name__ == "__main__":
    arg =sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "login":
        login()
    elif arg == "login-chrome":
        login_chrome()
    else:
        print("Usage: python hold.py login-chrome   (recommended: your normal Chrome)\n"
              "       python hold.py login          (automation-controlled window)")
