"""Star Cineplex ticket monitor + Telegram booking helper.

Run:   python app.py        (opens http://127.0.0.1:8765)
Flow:  pick movie, dates and branches in the page -> Start.
       When tickets exist, Telegram sends a message with one button per show.
       Tap a button -> the bot holds the best cheapest seats and sends the payment link.
"""
import argparse
import json
import os
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

import alarm
import cineplex as c
import hold
import keep_awake
import netmon
import screen

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(HERE, "settings.json")
SECRETS = os.path.join(HERE, "secrets.json")
PORT = 8765

lock = threading.RLock()
LOG = deque(maxlen=200)
stop_event = threading.Event()
worker = None

S = {
    "running": False,
    "config": {},
    "last_check": None,
    "last_error": None,
    "matched": [],
    "found": [],
    "last_avail": {},      # show_id -> seats at last check (0 = not available)
    "auto_armed": False,   # one-shot auto-hold switch
    "auto_busy": False,
    "auto_last": {},       # show_id -> seats at last check, for the (possibly wider) auto-hold pool
    "auto_wait_since": None,   # when auto-hold started waiting for the first-choice branch (epoch)
    "login_bad": 0,        # consecutive failed login checks (watchdog)
    "login_alert_at": 0,   # when the last "you are logged out" alert went out (0 = none outstanding)
    "retry_ids": set(),    # shows where auto-hold hit a site error: try them again next check
    "auto_rounds": 0,      # how many error-retry rounds auto-hold has used since it was armed
    "tg_token": "",
    "tg_chat": "",
    "seen_chats": {},
    "login": "unknown",
    "active_hold": None,   # (show_id, expires_epoch)
}
_cache = {"movies": (0, []), "venues": (0, []), "horizon": (0, None)}


def log(msg):
    line = f"[{datetime.now(c.DHAKA):%H:%M:%S}] {msg}"
    print(line, flush=True)
    LOG.append(line)


def scrub(text):
    tok = S["tg_token"]
    return str(text).replace(tok, "<token>") if tok else str(text)


# --------------------------------------------------------------------------- persistence

def load_files():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            d = json.load(f)
        S["config"], S["running"] = d.get("config", {}), bool(d.get("running"))
    except (OSError, ValueError):
        pass
    try:
        with open(SECRETS, encoding="utf-8") as f:
            d = json.load(f)
        S["tg_token"], S["tg_chat"] = d.get("token", ""), str(d.get("chat_id", ""))
    except (OSError, ValueError):
        pass
    S["tg_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", S["tg_token"])
    S["tg_chat"] = os.environ.get("TELEGRAM_CHAT_ID", S["tg_chat"])


def save_settings():
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump({"config": S["config"], "running": S["running"]}, f, indent=1)


def save_secrets():
    with open(SECRETS, "w", encoding="utf-8") as f:
        json.dump({"token": S["tg_token"], "chat_id": S["tg_chat"]}, f)


# --------------------------------------------------------------------------- cached lookups

def cached(name, fn, ttl):
    ts, val = _cache[name]
    if time.time() - ts > ttl:
        val = fn()
        _cache[name] = (time.time(), val)
    return val


VENUES_CACHE = os.path.join(HERE, "venues_cache.json")


def _fetch_venues():
    v = c.get_venues()
    try:   # keep a copy on disk: if the cinema site is down when you reload the page, the branch list still loads
        with open(VENUES_CACHE, "w", encoding="utf-8") as f:
            json.dump(v, f)
    except OSError:
        pass
    return v


def venues():
    try:
        return cached("venues", _fetch_venues, 600)
    except Exception:  # noqa: BLE001  (site down or slow)
        try:
            with open(VENUES_CACHE, encoding="utf-8") as f:
                v = json.load(f)
            if v:
                return v
        except (OSError, ValueError):
            pass
        raise


def movies():
    return cached("movies", c.get_movies, 120)


def venue_name(vid):
    return next((v["name"] for v in venues() if v["id"] == vid), vid[:8])


def short(name):
    return name.split(",")[0]


# --------------------------------------------------------------------------- telegram

def tg(method, **params):
    if not S["tg_token"]:
        raise RuntimeError("Telegram token not set")
    try:
        r = requests.post(f"https://api.telegram.org/bot{S['tg_token']}/{method}", json=params,
                          timeout=params.get("timeout", 0) + 15)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(scrub(e)) from None
    if not data.get("ok"):
        raise RuntimeError(f"Telegram: {data.get('description')}")
    return data["result"]


OUTBOX = deque(maxlen=30)      # messages Telegram has not accepted yet: (text, buttons, queued_at)
OUTBOX_MAX_AGE = 1800          # give up on a queued message after 30 minutes
OUTBOX_RETRY_EVERY = 5         # seconds between delivery attempts
_outbox_lock = threading.Lock()
_flusher = {"thread": None}


def _retryable(err):
    """Worth trying again later? A dropped connection or Telegram having a bad moment, yes. A refusal such as a
    wrong chat id or a blocked bot, no (that would never get through)."""
    t = str(err)
    return (not t.startswith("Telegram:")) or any(w in t for w in (
        "Too Many Requests", "Bad Gateway", "Gateway Timeout", "Internal Server Error", "Service Unavailable"))


def _deliver(text, buttons):
    params = {"chat_id": S["tg_chat"], "text": text, "disable_web_page_preview": True}
    if buttons:
        # each item is one button (own row) or a list of buttons (one row)
        params["reply_markup"] = {"inline_keyboard": [b if isinstance(b, list) else [b] for b in buttons]}
    tg("sendMessage", **params)


def _flush_outbox():
    """Background: keep trying to deliver queued messages, oldest first, until they are all out."""
    while True:
        with _outbox_lock:
            if not OUTBOX:
                _flusher["thread"] = None
                return
            text, buttons, queued = OUTBOX[0]
        waited = time.time() - queued
        if waited > OUTBOX_MAX_AGE:
            with _outbox_lock:
                if OUTBOX and OUTBOX[0][2] == queued:
                    OUTBOX.popleft()
            log("Telegram: dropped a message that could not be delivered for 30 minutes")
            continue
        try:
            _deliver(f"(delayed {int(waited)} s, Telegram was unreachable)\n{text}" if waited >= 15 else text, buttons)
        except Exception as e:  # noqa: BLE001
            if not _retryable(e):
                with _outbox_lock:
                    if OUTBOX and OUTBOX[0][2] == queued:
                        OUTBOX.popleft()
                log(f"Telegram refused a queued message, dropped it: {e}")
            else:
                time.sleep(OUTBOX_RETRY_EVERY)
            continue
        with _outbox_lock:
            if OUTBOX and OUTBOX[0][2] == queued:
                OUTBOX.popleft()
        log(f"Telegram: delivered a queued message after {int(waited)} s")


def _ensure_flusher():
    with _outbox_lock:
        t = _flusher["thread"]
        if t and t.is_alive():
            return
        t = threading.Thread(target=_flush_outbox, daemon=True)
        _flusher["thread"] = t
        t.start()


def send(text, buttons=None):
    """Send a Telegram message. If it can't get through (internet or Telegram trouble) it is queued and retried
    every few seconds for up to 30 minutes, in order, instead of being lost. Returns True only if it was sent now."""
    if not (S["tg_token"] and S["tg_chat"]):
        log("Telegram not configured, message not sent: " + text.splitlines()[0])
        return False
    with _outbox_lock:
        backlog = bool(OUTBOX)
        if backlog:   # keep the order: older messages go first
            OUTBOX.append((text, buttons, time.time()))
    if backlog:
        _ensure_flusher()
        return False
    try:
        _deliver(text, buttons)
        return True
    except Exception as e:  # noqa: BLE001
        if _retryable(e):
            log(f"Telegram send failed, will retry: {e}")
            with _outbox_lock:
                OUTBOX.append((text, buttons, time.time()))
            _ensure_flusher()
        else:
            log(f"Telegram send failed: {e}")
        return False


def poll_telegram():
    token = S["tg_token"]
    offset = None
    while S["tg_token"] == token and token:
        try:
            ups = tg("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query"])
        except Exception as e:  # noqa: BLE001
            log(f"Telegram poll error: {e}")
            time.sleep(5)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            try:
                handle_update(u)
            except Exception as e:  # noqa: BLE001
                log(f"update handler error: {scrub(e)}")


def handle_update(u):
    msg = u.get("message")
    if msg:
        chat = msg["chat"]
        S["seen_chats"][str(chat["id"])] = chat.get("first_name") or chat.get("title") or "chat"
        if str(chat["id"]) != S["tg_chat"]:
            return  # ignore everyone except the configured chat
        text = (msg.get("text") or "").strip().lower()
        if text.startswith("/status"):
            send(status_text())
        elif text.startswith("/arm"):
            if S["config"].get("auto_branch"):
                S["auto_armed"] = True
                send("Auto-hold is ON for your first-choice branch (fires once).")
            else:
                send("No first-choice branch is set. Pick one in the app page and press Start.")
        elif text.startswith("/stopalarm") or text.startswith("/alarmoff"):   # before /stop, which would match it
            send("🔕 Alarm stopped." if alarm.stop() else "The alarm wasn't ringing.")
        elif text.startswith("/stop"):
            stop_monitor()
            send("Monitoring stopped.")
        elif text.startswith("/test"):
            send("🧪 Running a test hold on a quiet show…")
            threading.Thread(target=run_test, daemon=True).start()
        elif text.startswith("/start") or text.startswith("/help"):
            send("I'll message you when tickets become available. Commands: /status /arm /stop /stopalarm /test "
                 "(/test = check the whole path; /stopalarm = silence the laptop alarm). When tickets appear on "
                 "your laptop I ring the alarm, open the seat page and tell you which seats to tap.")
        return
    cb = u.get("callback_query")
    if cb:
        chat_id = str(cb["message"]["chat"]["id"])
        if chat_id != S["tg_chat"]:
            return
        data = cb.get("data", "")
        try:
            tg("answerCallbackQuery", callback_query_id=cb["id"], text="Working on it...")
        except Exception:  # noqa: BLE001
            pass
        if data.startswith("h:"):
            threading.Thread(target=handle_hold, args=(data[2:],), daemon=True).start()
        elif data.startswith("b:"):
            _, d, vid = data.split(":", 2)
            threading.Thread(target=handle_branch, args=(d, vid), daemon=True).start()
        elif data.startswith("p:"):   # phone: link only, no hold
            _, d, vid = data.split(":", 2)
            threading.Thread(target=handle_branch, args=(d, vid, True), daemon=True).start()
        elif data.startswith("q:"):   # phone: showtime chosen
            threading.Thread(target=handle_phone, args=(data[2:],), daemon=True).start()


def status_text():
    cfg = S["config"]
    if not S["running"]:
        return "Monitoring is stopped."
    return (f"Monitoring '{cfg.get('movie')}' {cfg.get('date_from')} to {cfg.get('date_to')} in "
            f"{len(cfg.get('venue_ids', []))} branch(es). Shows with seats right now: {len(S['found'])}. "
            f"Last check: {S['last_check'] or 'not yet'}.")


# --------------------------------------------------------------------------- holding

def handle_branch(day, venue_id, phone=False):
    """Branch tapped. Laptop: hold right away (one show that day) or ask for the showtime.
    Phone: same, but only send a link, never hold."""
    try:
        cfg = S["config"]
        ids = {m["id"] for m in c.match_movies(movies(), cfg["movie"])}
        shows = c.filter_shows(c.get_shows(), ids, {venue_id}, day, day, fmt=cfg.get("fmt", "any"))
        name = short(venue_name(venue_id))
        if not shows:
            send(f"{name} {day}: no bookable shows with free seats any more.")
        elif len(shows) == 1:
            (handle_phone if phone else handle_hold)(shows[0]["id"])
        else:
            prefix = "q" if phone else "h"
            send(f"{name}, {day}: which showtime?" + (" (link only, no hold)" if phone else ""),
                 [{"text": f"{s['time']} {s.get('format') or ''} · {s['availableSeats']} free",
                   "callback_data": f"{prefix}:{s['id']}"} for s in shows[:40]])
    except Exception as e:  # noqa: BLE001
        log(f"handle_branch error: {scrub(e)}")
        send(f"Something went wrong: {scrub(e)}")


def handle_phone(show_id):
    """Phone mode: NO hold. Send the seat-page link and the seats to tap, so you book in your phone's browser.
    (A hold made by the bot can't be used from a phone: the site only recognises a hold inside the
    browser tab that created it.)"""
    try:
        cfg = S["config"]
        show = c.get_show(show_id)
        name = short(venue_name(show["venueId"]))
        when = f"{show['date']} {show['time']}"
        link = f"{c.SITE}/shows/{show_id}/seats"
        if not c.is_bookable_online(show):
            send(f"{name} {when}: online booking is closed for this show.")
            return
        av = c.get_availability(show_id)
        prices = c.price_map(show)
        picked, note = c.pick_seats(av["seats"], prices, int(cfg.get("seats", 2)), cfg.get("target_row", "D"),
                                     centre=screen.get_centre(show["hallId"]))
        free = sum(1 for s in av["seats"] if s["status"] == "Available")
        tip = f"Best seats to tap: {c.describe_seats(picked, prices)}\n({note})" if picked else \
            f"I couldn't pick seats ({note})."
        log(f"phone link sent for {name} {when}")
        send(f"📱 {name}, {when}\n{free} seats free right now. Nothing is held.\n{tip}\n\n"
             f"Open on your phone and book (log in there if asked):\n{link}")
    except Exception as e:  # noqa: BLE001
        log(f"handle_phone error: {scrub(e)}")
        send(f"Something went wrong: {scrub(e)}")


def hold_deadline(expires_at, mins):
    """Epoch time when the hold ends. Trust the server's expiry unless it is clearly off (clock skew)."""
    fallback = time.time() + mins * 60
    try:
        ts = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")).timestamp()
        return ts if abs(ts - fallback) <= 300 else fallback
    except Exception:  # noqa: BLE001
        return fallback


def watch_hold(show_id, seat_ids, desc, name, when, deadline):
    """Countdown reminders after a hold: 1 minute left, 30 seconds left, then expired (or paid).
    Polls the public seat map: once every held seat shows as Booked, the payment went through."""
    sent_marks = set()
    paid = False

    def booked():
        try:
            seats = {s["seatId"]: s["status"] for s in c.get_availability(show_id)["seats"]}
            return all(seats.get(i) == "Booked" for i in seat_ids)
        except Exception:  # noqa: BLE001
            return False

    while not paid:
        left = deadline - time.time()
        if left <= -6:        # a few seconds after expiry, so the seat map has caught up
            break
        if left > 0 and booked():
            paid = True
            break
        for mark, text in ((60, "⏱ 1 minute left"), (30, "⏱ 30 seconds left")):
            if left <= mark and mark not in sent_marks and left > 5:
                sent_marks.add(mark)
                send(f"{text} to pay for {desc} at {name}, {when}. Switch to the checkout window now.")
        time.sleep(3)
    if not paid and booked():
        paid = True
    with lock:
        S["active_hold"] = None
    alarm.stop()   # the hold is over (paid or expired): never leave the siren running
    if paid:
        log(f"seats now booked: {desc} at {name} {when}")
        send(f"✅ {desc} at {name}, {when} now show as booked. Looks like your payment went through. "
             f"Check 'My tickets' on the site to confirm.")
    else:
        log(f"hold expired: {desc} at {name} {when}")
        send(f"⌛ Hold expired for {desc} at {name}, {when}. The seats are released. "
             f"Tap a branch button again if you still want them.")


def ring_alarm(name, when, desc, deadline, ready=False):
    """Loud alarm on this laptop: seats are held, go and pay (ready=True: seats are available, go and tap
    them yourself). Off if you un-tick it on the page."""
    cfg = S["config"]
    if not cfg.get("alarm", True):
        return
    try:
        if ready:
            ok = alarm.start(title="SEATS AVAILABLE!", detail=f"{name}, {when}\nBest seats: {desc}",
                             note="The seat page is open. Pass the security check, then tap these seats.",
                             raise_volume=cfg.get("alarm_volume", True))
        else:
            ok = alarm.start(title="SEATS HELD - PAY NOW", detail=f"{name}, {when}\n{desc}", deadline=deadline,
                             raise_volume=cfg.get("alarm_volume", True))
        if ok:
            log("ALARM ringing (press STOP in its window, on the page, or send /stopalarm)")
    except Exception as e:  # noqa: BLE001
        log(f"alarm failed: {scrub(e)}")


FATAL_LOCK_ERRORS = ("not_logged_in", "no_session_file", "browser_not_ready", "no_token_in_response")

# --- coping with a struggling site -------------------------------------------------------------
HOLD_TRIES = 5            # per show: quick retries on timeouts / 5xx, re-pick after a refusal
AUTO_MAX_ROUNDS = 60      # auto-hold keeps re-trying shows that hit site errors for about this many checks
HEALTH_FAILS = 10         # this many failed checks in a row -> Telegram "site not answering"
BURST_BEFORE, BURST_AFTER = 120, 600   # launch window: 2 min before to 10 min after the launch time
BURST_INTERVAL, BURST_TIMEOUT = 2.0, 8


def is_net_error(e):
    """A timeout, a dropped connection or an HTTP 5xx/429 (the site is struggling, not saying 'no')."""
    if isinstance(e, requests.HTTPError):
        code = e.response.status_code if e.response is not None else 0
        return code >= 500 or code == 429
    return isinstance(e, (requests.ConnectionError, requests.Timeout, TimeoutError))


def net_retry(fn, *a, tries=3, delay=0.7):
    """Call fn(*a); on a network error or 5xx/429 wait a moment and try again. Other errors raise at once."""
    for i in range(tries):
        try:
            return fn(*a)
        except Exception as e:  # noqa: BLE001
            if not is_net_error(e) or i == tries - 1:
                raise
            time.sleep(delay)


def transient_error(err):
    """Is a lock error text the site struggling (worth retrying straight away) rather than a refusal?"""
    return str(err).startswith(("HTTP 5", "HTTP 429", "HTTP 408", "network:", "token_network", "token_http_5",
                                "token_http_429", "token_http_408"))


def in_burst(cfg, now=None):
    """True from 2 minutes before to 10 minutes after the optional launch time (Dhaka time)."""
    la = cfg.get("launch_at")
    if not la:
        return False
    try:
        t = datetime.strptime(la, "%Y-%m-%dT%H:%M").replace(tzinfo=c.DHAKA)
    except ValueError:
        return False
    return -BURST_BEFORE <= ((now or datetime.now(c.DHAKA)) - t).total_seconds() <= BURST_AFTER


TAB_GAP = 0.35   # seconds between opening browser tabs, so the browser keeps them in order


def backup_picks(backups, limit):
    """Other shows worth their own tab: only those where the bot can find the seats you want right now
    (for 2 people that means a real pair side by side). Best first. Returns a list of dicts."""
    out = []
    for s in backups or []:
        if len(out) >= limit:
            break
        try:
            if not c.is_bookable_online(s):
                continue
            sh = s if (s.get("pricing") and s.get("hallId") and s.get("venueId")) else net_retry(c.get_show, s["id"])
            prices = c.price_map(sh)
            picked, note = pick_for(sh, sh["id"], prices)
            if not picked:
                continue
            out.append({"id": sh["id"], "name": short(venue_name(sh["venueId"])),
                        "when": f"{sh['date']} {sh['time']} {sh.get('format') or ''}".strip(),
                        "link": f"{c.SITE}/shows/{sh['id']}/seats", "desc": c.describe_seats(picked, prices),
                        "note": note})
        except Exception as e:  # noqa: BLE001
            log(f"backup show skipped: {scrub(e)[:100]}")
    return out


def ready_to_book(show_id, name, when, link, picked, note, prices, backups=None):
    """The site wants a person to pass its security check before seats can be held, which a program can't
    do. So: sound the alarm, open the seat page in a normal browser on this PC, and say which seats to
    tap. The hold then starts from YOUR tap (2 minutes, as usual) and checkout works normally.
    backups = the next shows in priority order: each one that still has the seats you want gets its own
    tab, so if the best show's seats go before you tap, you switch tabs instead of searching."""
    cfg = S["config"]
    desc = c.describe_seats(picked, prices)
    log(f"READY TO BOOK {desc} at {name} {when} [{note}]")
    ring_alarm(name, when, desc, None, ready=True)   # first, before anything slow
    extra = backup_picks(backups, max(1, int(cfg.get("ready_tabs", 5))) - 1)
    browser = cfg.get("ready_browser", "default")
    pages = [{"link": e["link"]} for e in reversed(extra)] + [{"link": link}]   # best opens LAST: it is the tab you land on
    opened_n, where = 0, ""
    for i, p in enumerate(pages):
        try:
            where = hold.open_page(p["link"], browser)
            opened_n += 1
        except Exception as e:  # noqa: BLE001
            log(f"could not open a seat page: {scrub(e)}")
            if i == len(pages) - 1 and not opened_n:
                where = None
                why = scrub(e)[:80]
        if i < len(pages) - 1:
            time.sleep(TAB_GAP)
    if where is None:
        opened_txt = f"⚠️ I couldn't open a browser window ({why}). Open the links yourself."
    else:
        opened_txt = (f"{opened_n} seat page(s) are open in {where} on your PC. You land on the best show; the "
                      f"backups are in the tabs to its LEFT (nearest = next best)." if opened_n > 1
                      else f"The seat page is open in {where} on your PC.")
    backup_txt = "".join(f"\n  ↩ {e['name']}, {e['when']}: {e['desc']}\n    {e['link']}" for e in extra)
    send(f"🎟 READY TO BOOK: {name}, {when}\n"
         f"Tap these seats: {desc}\n({note})\n"
         + (f"\nBackups (each has the seats you asked for right now), best first:{backup_txt}\n" if extra else "") +
         f"\n{opened_txt}\nThe site asks for a quick security check before it lets anyone hold seats, so you do "
         f"that one step: pass the check, tap the seats above, then Continue and pay. "
         f"Your 2-minute hold starts when you tap.\n"
         f"If those seats are gone, switch to the next tab. If everything is gone, tap the closest seats in the same row.\n\n"
         f"{link}\nSilence the siren: /stopalarm")
    return True


def pick_for(show, show_id, prices):
    """Read the current seat map and choose seats by the group rules. Returns (picked, note)."""
    av = net_retry(c.get_availability, show_id)
    return c.pick_seats(av["seats"], prices, int(S["config"].get("seats", 2)), S["config"].get("target_row", "D"),
                        centre=screen.get_centre(show["hallId"]))


def handle_hold(show_id, quiet=False, show=None, backups=None):
    """Hold the best seats for one show and open checkout. (If the site demands its human security check,
    which it does for every show at the moment, this becomes "ready to book": see ready_to_book.)
    Returns True (held), "retry" (this show can't give us seats, try another show), "transient" (the site
    kept erroring or timing out: try another show now, this one again later) or False (stop: something
    another show won't fix, such as being logged out or already holding seats).
    quiet=True skips the per-show 'no seats' chatter (auto-hold sends its own summary).
    show: the entry from the public show list, if we already have it (it carries the prices and hall,
    so one request is saved at the busiest moment)."""
    cfg = S["config"]
    try:
        if not (show and show.get("pricing") and show.get("hallId") and show.get("venueId")):
            show = net_retry(c.get_show, show_id)
        name = short(venue_name(show["venueId"]))
        when = f"{show['date']} {show['time']} {show.get('format') or ''}".strip()
        link = f"{c.SITE}/shows/{show_id}/seats"
        if not c.is_bookable_online(show):
            log(f"{name} {when}: online booking closed")
            if not quiet:
                send(f"{name} {when}: online booking is closed for this show.")
            return "retry"
        with lock:
            ah = S["active_hold"]
            if ah and ah[0] != show_id and time.time() < ah[1]:
                left = int(ah[1] - time.time())
                send(f"You already hold seats for another show (about {left}s left). "
                     f"Pay for those first or wait for the hold to expire, then tap again.")
                return False
        prices = c.price_map(show)
        res = None
        refused = 0
        human_check = c.needs_human_check(c.hold_policy(show_id))   # public rules; {} if unreadable
        for attempt in range(1, HOLD_TRIES + 1):
            # Site timeouts / 5xx: wait a moment and go again. A refusal (someone just took a seat):
            # re-read the map and re-pick, once; a second refusal means give up on this show.
            picked, note = pick_for(show, show_id, prices)
            if picked and human_check:   # no point sending a hold the site will refuse
                return ready_to_book(show_id, name, when, link, picked, note, prices, backups)
            if not picked:
                log(f"{name} {when}: no seats ({note})")
                if not quiet:
                    send(f"{name} {when}: couldn't pick seats ({note}).")
                return "retry"
            desc = c.describe_seats(picked, prices)
            try:
                res = hold.lock_seats(worker, show_id, [s["seatId"] for s in picked]) if worker else \
                    {"ok": False, "error": "no_session_file"}
            except Exception as e:  # noqa: BLE001  (timeout waiting for the browser, dropped connection, ...)
                res = {"ok": False, "error": f"network: {scrub(e)[:120]}"}
            if res["ok"]:
                break
            err = res["error"]
            if "HOLD_TURNSTILE" in err:   # the policy said no check, but the lock asked for one anyway
                return ready_to_book(show_id, name, when, link, picked, note, prices, backups)
            if not transient_error(err) and (err in FATAL_LOCK_ERRORS or err.startswith("token_http")):
                log(f"hold failed at {name}: {err}")
                send(f"⚠️ Couldn't hold seats at {name}, {when} ({err}).\n"
                     f"Run `python hold.py login-chrome` so I can hold seats for you.\n"
                     f"Best seats to pick yourself: {desc}\nOpen: {link}")
                return False
            if transient_error(err):
                log(f"site error while holding at {name} {when} ({err}); retry {attempt}/{HOLD_TRIES}")
                time.sleep(0.7)
                continue
            refused += 1
            log(f"lock refused at {name} {when} ({err}); " + ("re-picking" if refused == 1 else "giving up on this show"))
            if refused >= 2:
                break
        if not (res and res.get("ok")):
            err = (res or {}).get("error", "unknown")
            if not quiet:
                send(f"⚠️ The site {'kept erroring' if transient_error(err) else 'refused the hold'} at "
                     f"{name}, {when} ({err}).\nOpen: {link}")
            return "transient" if transient_error(err) else "retry"

        mins = show.get("holdDurationMinutes") or 2
        deadline = hold_deadline(res.get("expires_at"), mins)
        with lock:
            S["active_hold"] = (show_id, deadline)
        log(f"HELD {desc} at {name} {when} [{note}]")
        ring_alarm(name, when, desc, deadline)   # before anything slow (opening checkout) so it sounds at once
        threading.Thread(target=watch_hold, daemon=True,
                         args=(show_id, [s["seatId"] for s in picked], desc, name, when, deadline)).start()
        # The checkout page only recognises the hold inside a browser that has the checkout draft,
        # so open that browser on this PC instead of sending a link (a link shows the seats as sold).
        try:
            hold.open_checkout(worker, show_id, [s["seatId"] for s in picked],
                               [s["label"] for s in picked], res["ticket_id"], res.get("expires_at"))
            send(f"✅ Held at {name}, {when}\nSeats: {desc}\n({note})\n"
                 f"The checkout page is now open in a Chrome window on your PC. "
                 f"Pay there within about {mins} minutes.\n"
                 f"(Opening the link on another device won't work: it shows the seats as sold.)")
        except Exception as e:  # noqa: BLE001
            log(f"could not open checkout window: {scrub(e)}")
            send(f"✅ Held at {name}, {when}\nSeats: {desc}\n({note})\n"
                 f"⚠️ But I couldn't open the checkout window ({scrub(e)}). "
                 f"Hold lasts about {mins} minutes. Try the site on your PC: {link}")
        return True   # the seats are held either way
    except Exception as e:  # noqa: BLE001
        log(f"handle_hold error: {scrub(e)}")
        if is_net_error(e):
            if not quiet:
                send(f"⚠️ The site isn't answering properly ({scrub(e)[:120]}). Tap the button again in a moment.")
            return "transient"
        send(f"Something went wrong while holding: {scrub(e)}")
        return False


# --------------------------------------------------------------------------- monitor

def cycle():
    cfg = S["config"]
    mv = c.match_movies(movies(), cfg["movie"])
    ids = {m["id"] for m in mv}
    shows = c.get_shows()
    found = c.filter_shows(shows, ids, set(cfg["venue_ids"]), cfg["date_from"], cfg["date_to"],
                           fmt=cfg.get("fmt", "any"))
    S["matched"] = [m["title"] for m in mv]
    S["found"] = [{"id": s["id"], "date": s["date"], "time": s["time"], "format": s.get("format"),
                   "venue": venue_name(s["venueId"]), "available": s["availableSeats"],
                   "total": s["totalSeats"], "from": (s.get("priceRange") or {}).get("minPaisa")}
                  for s in found]
    S["last_check"] = datetime.now(c.DHAKA).strftime("%H:%M:%S")
    S["last_error"] = None
    mine = [s for s in shows if s["venueId"] in set(cfg["venue_ids"])]
    if any(s["hallId"] not in screen.load() for s in mine) and not S.get("calibrating"):
        S["calibrating"] = True
        threading.Thread(target=calibrate_halls, args=(mine,), daemon=True).start()

    new = [s for s in found if S["last_avail"].get(s["id"], 0) == 0]
    S["last_avail"] = {s["id"]: s["availableSeats"] for s in found}
    # Auto-hold may also look at 2D shows (fallback when "3D only"), so it watches a possibly wider pool.
    if cfg.get("fmt") == "3D" and cfg.get("auto_fallback_2d") and cfg.get("auto_branch"):
        found_any = c.filter_shows(shows, ids, set(cfg["venue_ids"]), cfg["date_from"], cfg["date_to"], fmt="any")
    else:
        found_any = found
    new_auto = [s for s in found_any if S["auto_last"].get(s["id"], 0) == 0]
    S["auto_last"] = {s["id"]: s["availableSeats"] for s in found_any}
    with lock:
        retry, S["retry_ids"] = S["retry_ids"], set()   # shows where the last auto-hold hit a site error
    again = [s for s in found_any if s["id"] in retry]
    maybe_auto_hold(new_auto, again, found, found_any)   # first, so the hold starts before the alert is sent
    if new:
        notify_new(new, mv)


def calibrate_halls(shows):
    """Measure where the SCREEN banner is over any hall we haven't measured yet (one-off, in the background)."""
    try:
        screen.calibrate_missing(shows, log)
    finally:
        S["calibrating"] = False


AUTO_GRACE = 20   # seconds to wait for the first-choice branch before settling for a fallback


def auto_candidates(cfg, found, found_any):
    """Every show auto-hold may take, best first, and the ids of the very best group (first-choice branch,
    wanted format, inside the time window).
    Order: [stage 1] wanted format inside the time window, [stage 2] 2D inside the window (only with
    "3D only" + the 2D fallback), [stage 3/4] the same again at any showtime (only with "widen").
    Inside a stage: first-choice branch, then fallback branches in order; inside a branch the earliest
    date first, and on that day the first or last showtime of the window (per auto_pick)."""
    primary = cfg.get("auto_branch")
    branches = [primary] + [v for v in cfg.get("auto_fallbacks", []) if v and v != primary]
    lo, hi = cfg.get("auto_from") or "00:00", cfg.get("auto_to") or "23:59"
    last = cfg.get("auto_pick") == "last"

    def ordered(pool, venue):
        xs = sorted((s for s in pool if s["venueId"] == venue), key=lambda s: s["time"], reverse=last)
        xs.sort(key=lambda s: s["date"])   # stable: earliest date first, showtime order kept within a day
        return xs

    other = [s for s in found_any if (s.get("format") or "").upper() != "3D"] \
        if cfg.get("fmt") == "3D" and cfg.get("auto_fallback_2d") else []
    stages = [(found, True)] + ([(other, True)] if other else [])
    if cfg.get("auto_widen"):
        stages += [(found, False)] + ([(other, False)] if other else [])
    out, primary_ids, seen = [], set(), set()
    for si, (pool, windowed) in enumerate(stages):
        usable = [s for s in pool if lo <= s["time"] <= hi] if windowed else pool
        for bi, v in enumerate(branches):
            for s in ordered(usable, v):
                if s["id"] not in seen:
                    seen.add(s["id"])
                    out.append(s)
                    if si == 0 and bi == 0:
                        primary_ids.add(s["id"])
    return out, primary_ids


def maybe_auto_hold(new, again, found, found_any=None):
    """One-shot auto-hold. When tickets appear (new shows) that auto-hold may take, try the candidates in
    priority order (see auto_candidates): if a show has no usable seats, move on to the next. After one
    successful hold it switches itself off.
    `again` = shows where the previous attempt hit a site error; they are tried again on their own.
    If only fallback shows exist, wait up to AUTO_GRACE seconds for the first-choice branch first."""
    cfg = S["config"]
    if not (cfg.get("auto_branch") and S["auto_armed"]):
        return
    cands, primary_ids = auto_candidates(cfg, found, found if found_any is None else found_any)
    ids = {s["id"] for s in cands}
    new_ids = {s["id"] for s in new} & ids
    again_ids = {s["id"] for s in again} & ids
    waiting = S["auto_wait_since"]
    if not cands:
        S["auto_wait_since"] = None
        return
    if not (new_ids or again_ids or waiting):
        return
    if S["auto_busy"]:   # the previous attempt is still running: look at these again at the next check
        with lock:
            S["retry_ids"] |= again_ids | new_ids
        return
    if again_ids and not new_ids and waiting is None:
        cands = [s for s in cands if s["id"] in again_ids]   # retry-only: just the shows that hit site errors
    else:
        if not primary_ids:   # only fallback shows exist right now: give the first-choice branch a moment
            now = time.time()
            if waiting is None:
                S["auto_wait_since"] = now
                log(f"auto-hold: only fallback shows so far, waiting up to {AUTO_GRACE}s for the first-choice branch")
                return
            if now - waiting < AUTO_GRACE:
                return
        S["auto_wait_since"] = None
    threading.Thread(target=auto_hold, args=(cands,), daemon=True).start()


def auto_hold(cands):
    with lock:
        if S["auto_busy"] or not S["auto_armed"]:
            return
        S["auto_busy"] = True
    try:
        label = lambda s: (f"{short(venue_name(s['venueId']))} {s['date']} {s['time']} "   # noqa: E731
                           f"{s.get('format') or ''}").strip()
        round_no = S["auto_rounds"]
        log(f"AUTO-HOLD: {len(cands)} show(s) to try" + (f" (retry round {round_no})" if round_no else ""))
        which = "latest showtime first" if S["config"].get("auto_pick") == "last" else "earliest showtime first"
        if not round_no:   # retry rounds stay quiet so Telegram isn't flooded while the site is struggling
            send(f"⚡ Auto: tickets appeared ({len(cands)} candidate show(s) in your priority order, "
                 f"{which}). Going for {label(cands[0])} now…")
        site_errors = []
        for i, s in enumerate(cands):
            r = handle_hold(s["id"], quiet=True, show=s, backups=cands[i + 1:])
            if r is True:
                S["auto_armed"] = False
                S["retry_ids"], S["auto_rounds"] = set(), 0
                send("Auto-hold is now OFF (it only fires once). Send /arm to turn it back on.")
                return
            if r is False:
                log("auto-hold stopped (see the message above); staying armed")
                return
            if r == "transient":
                site_errors.append(s["id"])
            if i + 1 < len(cands) and not round_no:
                why = "hit a site error" if r == "transient" else "had no usable seats"
                send(f"↪ {label(s)} {why}. Trying {label(cands[i + 1])}…")
        if site_errors:
            S["auto_rounds"] = round_no + 1
            if S["auto_rounds"] <= AUTO_MAX_ROUNDS:
                with lock:
                    S["retry_ids"] |= set(site_errors)
                log(f"auto-hold: site errors on {len(site_errors)} show(s); trying again at the next check")
                if not round_no:
                    send("⚠️ The site is erroring. I'll keep retrying those shows automatically.")
                return
            S["retry_ids"], S["auto_rounds"] = set(), 0
            send("⚠️ The site kept erroring, so I gave up retrying. Auto-hold stays armed for the next new show; "
                 "you can also tap a branch button yourself.")
            return
        if round_no:
            S["auto_rounds"] = 0
        send("⚠️ None of the matching shows had seats I could hold. Auto-hold stays armed for the next new show.")
        log("auto-hold: no matching show had seats; staying armed")
    finally:
        S["auto_busy"] = False


def notify_new(new, mv):
    """One Telegram message per date, with one button per branch."""
    title = mv[0]["title"] if len(mv) == 1 else cfgmovie()
    n = int(S["config"].get("seats", 2))
    by_date = {}
    for s in new:
        by_date.setdefault(s["date"], {}).setdefault(s["venueId"], []).append(s)
    log(f"ALERT: {len(new)} show(s) with tickets")
    for d in sorted(by_date):
        lines = [f"🎟 {title}", f"📅 {d}: tickets available", ""]
        buttons = []
        for vid, group in sorted(by_date[d].items(), key=lambda kv: venue_name(kv[0])):
            vn = short(venue_name(vid))
            free = sum(s["availableSeats"] for s in group)
            lows = [(s.get("priceRange") or {}).get("minPaisa") for s in group]
            lows = [x for x in lows if x]
            times = ", ".join(s["time"] for s in group)
            frm = f", from {c.taka(min(lows))}" if lows else ""
            lines.append(f"• {vn}: {free} seats free{frm}\n   {len(group)} show(s): {times}")
            buttons.append([{"text": f"💻 {vn} · {free} free", "callback_data": f"b:{d}:{vid}"},
                            {"text": "📱 link", "callback_data": f"p:{d}:{vid}"}])
        lines.append(f"\n💻 = on your laptop: alarm + I open the seat page on your PC and tell you the best {n} "
                     f"cheapest seat(s) to tap (you pass the site's security check).\n"
                     f"📱 = on your phone: I send the link and the seats to tap.")
        send("\n".join(lines), buttons)


def cfgmovie():
    return S["config"].get("movie", "")


def monitor_loop(gen):
    fails, down, burst = 0, False, False
    while not stop_event.is_set() and S.get("gen") == gen:
        cfg = S["config"]
        now_burst = in_burst(cfg)
        if now_burst != burst:   # entering / leaving the launch window
            burst = now_burst
            c.DEFAULT_TIMEOUT = BURST_TIMEOUT if burst else 15
            log(f"launch window ON: checking every {BURST_INTERVAL:g}s, {BURST_TIMEOUT}s timeout" if burst
                else "launch window over: back to normal speed")
        try:
            cycle()
            if down:
                down = False
                log("site is answering again")
                send(f"✅ The site is answering again (after {fails} failed checks). Monitoring continues.")
            fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            S["last_error"] = scrub(e)
            log(f"check failed ({fails} in a row): {scrub(e)}")
            if fails == HEALTH_FAILS and not down:
                down = True
                send(f"⚠️ The site hasn't answered properly for {fails} checks in a row "
                     f"(last error: {scrub(e)[:150]}). I'm still retrying and will tell you when it's back.")
        stop_event.wait(BURST_INTERVAL if burst else max(5, float(cfg.get("interval", 10))))


def start_monitor(cfg):
    stop_monitor(save=False)
    with lock:
        S["config"] = cfg
        S["running"] = True
        S["last_avail"] = {}
        S["found"] = []
        S["auto_armed"] = bool(cfg.get("auto_branch"))
        S["auto_busy"] = False
        S["retry_ids"], S["auto_rounds"] = set(), 0
        S["auto_last"], S["auto_wait_since"] = {}, None
        S["gen"] = S.get("gen", 0) + 1
        stop_event.clear()
        save_settings()
        keep_awake.on()   # no automatic sleep while we are watching for tickets
        threading.Thread(target=monitor_loop, args=(S["gen"],), daemon=True).start()
    log(f"Started: '{cfg['movie']}' {cfg['date_from']}..{cfg['date_to']} "
        f"{len(cfg['venue_ids'])} branch(es), every {cfg['interval']}s")


def stop_monitor(save=True):
    with lock:
        if S["running"]:
            log("Stopped monitoring")
        S["running"] = False
        S["gen"] = S.get("gen", 0) + 1
        c.DEFAULT_TIMEOUT = 15
        stop_event.set()
        keep_awake.off()
        if save:
            save_settings()


def validate(cfg):
    out = {
        "movie": str(cfg.get("movie", "")).strip(),
        "date_from": str(cfg.get("date_from", "")),
        "date_to": str(cfg.get("date_to", "")),
        "venue_ids": [str(v) for v in cfg.get("venue_ids", [])],
        "seats": int(cfg.get("seats", 2)),
        "target_row": c.row_letter(cfg.get("target_row", "D")),
        "interval": float(cfg.get("interval", 10)),
        "fmt": "3D" if str(cfg.get("fmt", "any")).upper() == "3D" else "any",
        "auto_pick": "last" if str(cfg.get("auto_pick", "first")).lower() == "last" else "first",
        "auto_branch": str(cfg.get("auto_branch") or ""),
        "auto_from": str(cfg.get("auto_from") or ""),
        "auto_to": str(cfg.get("auto_to") or ""),
        "launch_at": str(cfg.get("launch_at") or ""),
        "alarm": bool(cfg.get("alarm", True)),
        "alarm_volume": bool(cfg.get("alarm_volume", True)),
        "ready_tabs": max(1, min(8, int(cfg.get("ready_tabs", 5)))),
        "ready_browser": "bot" if str(cfg.get("ready_browser", "default")).lower() == "bot" else "default",
        "auto_fallbacks": [],
        "auto_fallback_2d": bool(cfg.get("auto_fallback_2d")),
        "auto_widen": bool(cfg.get("auto_widen")),
    }
    for v in cfg.get("auto_fallbacks") or []:
        v = str(v)
        if v and v != out["auto_branch"] and v not in out["auto_fallbacks"]:
            out["auto_fallbacks"].append(v)
    if out["auto_fallbacks"] and not out["auto_branch"]:
        raise ValueError("Pick a first-choice branch before choosing fallback branches")
    if any(v not in out["venue_ids"] for v in out["auto_fallbacks"]):
        raise ValueError("Fallback branches must also be ticked in the branch list")
    if out["launch_at"]:
        datetime.strptime(out["launch_at"], "%Y-%m-%dT%H:%M")
    if out["auto_branch"] and out["auto_branch"] not in out["venue_ids"]:
        raise ValueError("The first-choice branch must also be ticked in the branch list")
    for k in ("auto_from", "auto_to"):
        if out[k]:
            datetime.strptime(out[k], "%H:%M")
    if not out["movie"]:
        raise ValueError("Type a movie name")
    if not out["venue_ids"]:
        raise ValueError("Select at least one branch")
    datetime.strptime(out["date_from"], "%Y-%m-%d")
    datetime.strptime(out["date_to"], "%Y-%m-%d")
    if out["date_from"] > out["date_to"]:
        raise ValueError("'From' date is after 'To' date")
    if not 1 <= out["seats"] <= 10:
        raise ValueError("Seats must be between 1 and 10")
    out["interval"] = max(5.0, out["interval"])
    return out


# --------------------------------------------------------------------------- web interface

STARTED_AT = time.time()
CODE_FILES = ("app.py", "alarm.py", "cineplex.py", "hold.py", "screen.py", "netmon.py", "keep_awake.py")


def code_is_stale():
    """True if a program file was edited after this copy started (it is running old code: restart it)."""
    try:
        return any(os.path.getmtime(os.path.join(HERE, f)) > STARTED_AT + 1 for f in CODE_FILES)
    except OSError:
        return False


def status_json():
    return {
        "stale": code_is_stale(),
        "running": S["running"], "config": S["config"], "last_check": S["last_check"],
        "last_error": S["last_error"], "matched": S["matched"], "found": S["found"],
        "log": list(LOG)[-60:], "login": S["login"], "auto_armed": S["auto_armed"], "alarm": alarm.is_ringing(),
        "telegram": {"token_set": bool(S["tg_token"]), "token_hint": ("…" + S["tg_token"][-4:]) if S["tg_token"] else "",
                     "chat_id": S["tg_chat"], "seen_chats": S["seen_chats"]},
    }


def _fetch_horizon():
    w = requests.get(f"{c.BASE}/ticketing/api/orgs/0ab00001-0000-0000-0000-000000000001/online-schedule-window",
                     timeout=6).json()
    return w.get("visibilityHorizonDays")


def meta_json():
    try:
        horizon = cached("horizon", _fetch_horizon, 600)
    except Exception:  # noqa: BLE001  (the page works without it; reuse the last value if we have one)
        horizon = _cache["horizon"][1]
    return {"venues": venues(), "today": datetime.now(c.DHAKA).date().isoformat(), "horizon_days": horizon}


def check_login_bg():
    if worker is None:
        S["login"] = "no_session_file"
        return
    S["login"] = "checking"
    try:
        S["login"] = hold.check_login(worker)
    except Exception as e:  # noqa: BLE001
        S["login"] = f"error: {scrub(e)}"


WATCHDOG_EVERY = 20     # seconds between login / token checks while monitoring
LOGIN_FATAL = ("not_logged_in", "no_session_file", "browser_not_ready", "token_http_401", "token_http_403",
               "no_token_in_response")
LOGIN_REMIND = 1800     # repeat the "you are logged out" alert every 30 minutes until fixed


def watchdog_step():
    """One pass of the login watchdog (runs while monitoring): keeps a fresh login token cached in the
    browser, and tells you on Telegram if the saved login stopped working. Site hiccups are not
    reported here (the 'site not answering' alert covers those)."""
    if worker is None or not S["running"]:
        return
    try:
        st = hold.keepalive(worker)
    except Exception as e:  # noqa: BLE001
        st = f"error: {scrub(e)[:100]}"
    if st == "ok":
        S["login"] = "ok"
        S["login_bad"] = 0
        if S["login_alert_at"]:
            S["login_alert_at"] = 0
            log("login is working again")
            send("✅ Your Star Cineplex login works again. Holding is ready.")
        return
    if st in LOGIN_FATAL:
        S["login"] = st
        S["login_bad"] += 1
        now = time.time()
        if S["login_bad"] >= 2 and now - S["login_alert_at"] >= LOGIN_REMIND:   # 2 misses in a row: not a blip
            S["login_alert_at"] = now
            log(f"login problem: {st}")
            send(f"⚠️ The bot's saved Star Cineplex login isn't working ({st}). (Ready-to-book alerts don't need it; "
                 f"only automatic holds do, if the site ever drops its security check.) To fix it:\n"
                 f"1. In the project folder run: python hold.py login-chrome  (log in in the Chrome window)\n"
                 f"2. Restart this app (it reads the saved login when it starts).")


def login_watchdog():
    while True:
        time.sleep(WATCHDOG_EVERY)
        try:
            watchdog_step()
        except Exception as e:  # noqa: BLE001
            log(f"watchdog error: {scrub(e)}")


def run_test():
    """A dry run of the whole hold path on a show that is open today (Telegram /test or the page button).
    Takes seats for about 2 minutes on a show with lots of free seats, then lets the hold expire."""
    t0 = time.perf_counter()
    lap = lambda: f"{time.perf_counter() - t0:.2f}s"   # noqa: E731
    try:
        if worker is None:
            send("🧪 Test: there is no saved login session. Run `python hold.py login-chrome`, then restart the app.")
            return
        ah = S["active_hold"]
        if ah and time.time() < ah[1]:
            send("🧪 Test skipped: you are holding seats right now. Pay or let them expire first.")
            return
        cfg = S["config"]
        steps = []
        st = hold.keepalive(worker)
        steps.append(f"login + token {lap()}")
        if st != "ok":
            send(f"🧪 Test FAILED at login: {st}.\nRun `python hold.py login-chrome`, then restart this app.")
            return
        shows = net_retry(c.get_shows)
        steps.append(f"show list {lap()}")
        prefer = {cfg.get("auto_branch"), *cfg.get("auto_fallbacks", []), *cfg.get("venue_ids", [])} - {None, ""}
        pool = [s for s in shows if c.is_bookable_online(s) and (s.get("availableSeats") or 0) >= 30 and s.get("pricing")]
        pool = [s for s in pool if s["venueId"] in prefer] or pool
        if not pool:
            send("🧪 Test: no show is open for booking right now with plenty of free seats, so there is nothing safe to test on.")
            return
        show = max(pool, key=lambda s: s["availableSeats"])   # the emptiest show: nobody misses 2 seats for 2 minutes
        name = short(venue_name(show["venueId"]))
        when = f"{show['date']} {show['time']} {show.get('format') or ''}".strip()
        av = net_retry(c.get_availability, show["id"])
        steps.append(f"seat map {lap()}")
        prices = c.price_map(show)
        picked, note = c.pick_seats(av["seats"], prices, int(cfg.get("seats", 2)), cfg.get("target_row", "D"),
                                     centre=screen.get_centre(show["hallId"]))
        if not picked:
            send(f"🧪 Test at {name} {when}: couldn't pick seats ({note}).")
            return
        if c.needs_human_check(c.hold_policy(show["id"])):
            log("test: site requires the human security check, so no hold was sent")
            send(f"🧪 Test: everything works up to the hold ✅ ({' → '.join(steps)}).\n"
                 f"Seats I would recommend at {name} {when}: {c.describe_seats(picked, prices)} ({note}).\n"
                 f"A real hold can't be tested by a program: the site requires a person to pass its security "
                 f"check first. When tickets appear, the bot rings the alarm, opens the seat page and tells you "
                 f"which seats to tap. Use the alarm 'Test' button on the page to check the siren.")
            return
        res = hold.lock_seats(worker, show["id"], [s["seatId"] for s in picked])
        steps.append(f"hold request {lap()}")
        total = lap()
        if not res["ok"]:
            log(f"test hold failed: {res['error']}")
            send(f"🧪 Test hold FAILED at {name} {when}: {res['error']}\n(" + " → ".join(steps) + ")")
            return
        log(f"test hold ok in {total}")
        send(f"🧪 Test hold WORKS ✅ in {total}\n"
             f"Show: {name} {when}\nSeats: {c.describe_seats(picked, prices)}\n({note})\n"
             f"Hold request itself: {res.get('ms', '?')} ms · login token was "
             f"{'already cached ✔' if res.get('token_cached') else 'fetched fresh (not cached)'}\n"
             f"Steps (running total): " + " → ".join(steps) + "\n"
             f"These test seats release by themselves in about {show.get('holdDurationMinutes') or 2} minutes; "
             f"I did not open checkout. Don't run /test right before a real launch.")
    except Exception as e:  # noqa: BLE001
        log(f"test error: {scrub(e)}")
        send(f"🧪 Test failed with an error: {scrub(e)[:200]}")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep the console quiet
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path == "/":
                with open(os.path.join(HERE, "ui.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html")
            if u.path == "/api/meta":
                return self._send(200, meta_json())
            if u.path == "/api/status":
                return self._send(200, status_json())
            if u.path == "/api/net":
                try:
                    hours = float(parse_qs(u.query).get("hours", ["1"])[0])
                except ValueError:
                    hours = 1.0
                return self._send(200, netmon.report(hours))
            if u.path == "/api/match":
                q = parse_qs(u.query).get("name", [""])[0]
                return self._send(200, {"matches": [m["title"] for m in c.match_movies(movies(), q)]})
            self._send(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": scrub(e)})

    def do_POST(self):
        # Reject requests that don't come from the page itself (blocks other websites from driving the bot).
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin")
        if host not in ("127.0.0.1", "localhost") or (origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost")):
            return self._send(403, {"error": "forbidden"})
        try:
            b = self._body()
            p = self.path
            if p == "/api/start":
                start_monitor(validate(b))
                return self._send(200, {"ok": True})
            if p == "/api/stop":
                stop_monitor()
                return self._send(200, {"ok": True})
            if p == "/api/telegram":
                with lock:
                    old = S["tg_token"]
                    S["tg_token"] = str(b.get("token") or S["tg_token"]).strip()
                    S["tg_chat"] = str(b.get("chat_id") or "").strip()
                    save_secrets()
                if S["tg_token"] and S["tg_token"] != old:  # new token -> new poller (old one exits)
                    threading.Thread(target=poll_telegram, daemon=True).start()
                return self._send(200, {"ok": True})
            if p == "/api/telegram/test":
                ok = send("✅ Test message from your Cineplex bot. Alerts will arrive here.")
                return self._send(200, {"ok": ok})
            if p == "/api/check-login":
                threading.Thread(target=check_login_bg, daemon=True).start()
                return self._send(200, {"ok": True})
            if p == "/api/alarm/stop":
                return self._send(200, {"ok": True, "was_ringing": alarm.stop()})
            if p == "/api/alarm/test":
                cfg = S["config"]
                alarm.start(title="ALARM TEST", detail="This is only a test of the alarm.", deadline=time.time() + 10,
                            max_seconds=10, raise_volume=bool(b.get("volume", cfg.get("alarm_volume", True))))
                return self._send(200, {"ok": True})
            if p == "/api/test":
                threading.Thread(target=run_test, daemon=True).start()
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": scrub(e)})


def main():
    global worker
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--port", type=int, default=PORT)
    a = ap.parse_args()

    # Bind the port FIRST. If another copy is already running this fails straight away, before anything
    # starts polling Telegram. (Two copies on one bot token fight over Telegram's updates, split your
    # button taps between them, and can each hold seats. On Windows, reusing the port would hide this.)
    class Server(ThreadingHTTPServer):
        allow_reuse_address = False
        allow_reuse_port = False

    try:
        srv = Server(("127.0.0.1", a.port), Handler)  # localhost only
    except OSError:
        print(f"Another copy of this app is already running on port {a.port}. "
              f"Use that one (or close its window first), and start only one copy.", file=sys.stderr)
        sys.exit(3)   # 3 = "do not restart me" for run_forever.py

    load_files()
    netmon.start()   # records your connection every 5 s for the network graph
    if os.path.exists(hold.STATE):
        worker = hold.BrowserWorker()
        worker.start()
        threading.Thread(target=check_login_bg, daemon=True).start()
        threading.Thread(target=login_watchdog, daemon=True).start()
    else:
        S["login"] = "no_session_file"
    if S["tg_token"]:
        threading.Thread(target=poll_telegram, daemon=True).start()
    if S["running"] and S["config"]:
        try:
            start_monitor(validate(S["config"]))
            cfg = S["config"]
            threading.Thread(target=send, daemon=True, args=(
                f"▶ The bot started and resumed watching '{cfg['movie']}' {cfg['date_from']} to {cfg['date_to']} "
                f"(this happens after a restart, crash or reboot).",)).start()
        except Exception as e:  # noqa: BLE001
            log(f"could not resume monitoring: {e}")
            S["running"] = False

    url = f"http://127.0.0.1:{a.port}"
    log(f"Interface at {url}  (Ctrl+C to quit)")
    if not a.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
