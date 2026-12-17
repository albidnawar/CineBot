"""Keeps the Cineplex bot running: if app.py crashes, exits unexpectedly or stops answering, start it again.

    python run_forever.py            (what "Start Cineplex Bot.bat" runs)

The bot saves what it was watching, so after a restart it resumes the same search by itself and sends you
a Telegram message saying so.

It does NOT restart the bot when:
  * you quit it on purpose (Ctrl+C, or the bot exits normally),
  * another copy is already running (exit code 3),
  * it keeps crashing within seconds of starting (5 times in a row): then something is broken and
    restarting forever would not help, so it stops and shows the error.
"""
import os
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CRASH_LOG = os.path.join(HERE, "crash.log")

OK_EXITS = (0, 3)          # normal quit / "another copy is running"
FAST_CRASH_SECONDS = 20    # dying sooner than this counts as a start-up crash
MAX_FAST_CRASHES = 5
RESTART_DELAY = 5
HEALTH_EVERY = 30          # seconds between "are you answering?" checks
HEALTH_GRACE = 60          # seconds after a start before checking
HEALTH_FAILS = 3           # this many failed checks in a row -> the bot is stuck: restart it


def say(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def log_crash(text):
    try:
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {text}\n")
    except OSError:
        pass


def answering(port, timeout=8):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _pump(stream, tail):
    """Show the bot's error output as usual, and keep the last lines for crash.log."""
    for line in iter(stream.readline, ""):
        sys.stderr.write(line)
        sys.stderr.flush()
        tail.append(line.rstrip())


def stop_child(proc):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(8)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(5)


def supervise(cmd, port=8765, args=(), health=True, grace=HEALTH_GRACE, every=HEALTH_EVERY, fails=HEALTH_FAILS,
              delay=RESTART_DELAY, max_fast=MAX_FAST_CRASHES, fast_seconds=FAST_CRASH_SECONDS, sleep=time.sleep):
    """Run `cmd` and restart it as described above. Returns the reason it stopped."""
    fast, first = 0, True
    while True:
        extra = list(args) if first else [a for a in args if a != "--no-browser"] + ["--no-browser"]
        first = False
        started = time.time()
        proc = subprocess.Popen(list(cmd) + extra, cwd=HERE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace")
        tail = deque(maxlen=25)
        threading.Thread(target=_pump, args=(proc.stderr, tail), daemon=True).start()
        bad, next_check, killed = 0, started + grace, False
        try:
            while proc.poll() is None:
                sleep(1)
                if health and time.time() >= next_check:
                    next_check = time.time() + every
                    bad = 0 if answering(port) else bad + 1
                    if bad >= fails:
                        say(f"The bot stopped answering ({bad} checks in a row). Restarting it...")
                        log_crash("stopped answering, restarted")
                        stop_child(proc)
                        killed = True
                        break
        except KeyboardInterrupt:
            say("Stopping the bot...")
            stop_child(proc)
            return "interrupted"
        code = proc.returncode
        if not killed and code in OK_EXITS:
            return "quit" if code == 0 else "already running"
        lived = time.time() - started
        if not killed:
            say(f"The bot stopped unexpectedly (exit code {code}) after {int(lived)} s.")
            log_crash(f"exit code {code} after {int(lived)} s | " + " / ".join(list(tail)[-6:]))
        fast = fast + 1 if lived < fast_seconds else 0
        if fast >= max_fast:
            say(f"It crashed {fast} times in a row right after starting, so I'm giving up. "
                f"See the error above and crash.log.")
            return "gave up"
        say(f"Starting it again in {delay} s...")
        sleep(delay)


def main():
    app = os.path.join(HERE, "app.py")
    args = sys.argv[1:]
    port = int(args[args.index("--port") + 1]) if "--port" in args else 8765   # which port to health-check
    why = supervise([sys.executable, "-X", "utf8", app], port=port, args=args)
    sys.exit(0 if why in ("quit", "interrupted") else 1 if why == "gave up" else 3)


if __name__ == "__main__":
    main()
