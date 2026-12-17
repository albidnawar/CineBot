"""
Star Cineplex seat watcher.

Polls the public availability API for one show and sends an instant phone
notification (via ntfy.sh) when a seat becomes available.

Usage:
  python watch.py --show <SHOW_ID_OR_SEATS_URL> --topic <your-secret-topic>
  python watch.py --show <...> --topic <...> --seats A5,A6   # only these seats
  python watch.py --show <...> --topic <...> --rows A,B      # only these rows
  python watch.py --show <...> --topic <...> --min 2         # need >= 2 seats
  python watch.py --show <...> --topic <...> --test          # send a test push and exit
"""
import argparse
import os
import re
import sys
import time
from datetime import datetime

import requests

API = "https://api.kichole.com/inventory/api/shows/{id}/availability"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def notify(topic, title, message, click_url):
    """Send to every configured channel: ntfy (if topic) and Telegram (if env vars set)."""
    sent = 0
    if topic:
        try:
            notify_ntfy(topic, title, message, click_url)
            sent += 1
        except Exception as e:
            log(f"ntfy failed: {e}")
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            notify_telegram(tok, chat, title, message, click_url)
            sent += 1
        except Exception as e:
            log(f"Telegram failed: {e}")
    if not sent:
        raise RuntimeError("no notification channel succeeded")


def notify_telegram(token, chat_id, title, message, click_url):
    # Token and chat id come from environment variables so they never live in the code.
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": f"{title}\n{message}\n{click_url}"},
        timeout=10,
    )
    r.raise_for_status()


def notify_ntfy(topic, title, message, click_url):
    # ntfy.sh: free push notification, arrives in ~1 second via the ntfy phone app.
    r = requests.post(
        f"https://ntfy.sh/{topic}",
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": "urgent",   # makes the phone buzz/ring even in silent mode (if allowed)
            "Tags": "movie_camera,tada",
            "Click": click_url,
        },
        timeout=10,
    )
    r.raise_for_status()


def fetch(show_id):
    r = requests.get(API.format(id=show_id), timeout=10, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return r.json()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", required=True, help="show id or full /shows/<id>/seats URL")
    ap.add_argument("--topic", default="", help="your private ntfy topic name (optional if Telegram is set)")
    ap.add_argument("--interval", type=float, default=10, help="seconds between checks (default 10)")
    ap.add_argument("--seats", default="", help="comma list of seat labels to watch, e.g. A5,A6")
    ap.add_argument("--rows", default="", help="comma list of rows to watch, e.g. A,B")
    ap.add_argument("--min", type=int, default=1, help="minimum newly-free seats to alert on")
    ap.add_argument("--test", action="store_true", help="send a test notification and exit")
    a = ap.parse_args()

    if not a.topic and not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        sys.exit("Set --topic (ntfy) and/or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID environment variables")

    m = UUID_RE.search(a.show)
    if not m:
        sys.exit("Could not find a show id in --show")
    show_id = m.group(0)
    page_url = f"https://starcineplex.com/shows/{show_id}/seats"

    if a.test:
        notify(a.topic, "Seat watcher test", "If you see this, notifications work.", page_url)
        log("Test notification sent.")
        return

    want_seats = {s.strip().upper() for s in a.seats.split(",") if s.strip()}
    want_rows = {s.strip().upper() for s in a.rows.split(",") if s.strip()}

    def relevant(seat):
        if want_seats and seat["label"].upper() not in want_seats:
            return False
        if want_rows and seat["row"].upper() not in want_rows:
            return False
        return True

    prev_free = None
    failures = 0
    log(f"Watching show {show_id} every {a.interval}s. Ctrl+C to stop.")
    while True:
        try:
            d = fetch(show_id)
            failures = 0
            free = {s["label"] for s in d["seats"] if s["status"] == "Available" and relevant(s)}
            if prev_free is None:
                log(f"Start: {len(free)} matching seats free "
                    f"(total free {d['availableSeats']}, locked {d['lockedSeats']}, booked {d['bookedSeats']})")
            else:
                new = sorted(free - prev_free)
                if len(new) >= a.min:
                    shown = ", ".join(new[:15]) + (" ..." if len(new) > 15 else "")
                    log(f"ALERT: new free seats: {shown}")
                    notify(a.topic, f"{len(new)} seat(s) just opened!",
                           f"Seats: {shown}\nTap to book before they're gone.", page_url)
                    prev_free = free
                    continue
            prev_free = free
        except KeyboardInterrupt:
            raise
        except Exception as e:
            failures += 1
            log(f"check failed ({failures}): {e}")
            if failures == 30:  # ~5 min of failures at default interval
                try:
                    notify(a.topic, "Seat watcher is failing", f"Last error: {e}", page_url)
                except Exception:
                    pass
        time.sleep(a.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
