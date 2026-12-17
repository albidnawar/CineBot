"""Network monitor: tests your connection every few seconds and keeps a 24-hour history for the graph.

Every sample tries four things at the same moment and records how long each took (None = failed):
  inet : a plain connection to 1.1.1.1 (then 8.8.8.8). No DNS involved, so this says "is your internet up at all?"
  dns  : looking up api.kichole.com, the same lookup the bot does. A failure here is the "NameResolutionError".
  site : connecting to the cinema's server (only possible once dns worked).
  tg   : connecting to api.telegram.org (your alerts travel this way).

From those it works out one state per sample:
  up    everything works
  tg    only Telegram is unreachable (alerts would be delayed)
  site  internet and DNS work but the cinema server does not answer
  dns   internet works but the name lookup fails
  down  no internet at all
Gaps in the history (laptop asleep, bot closed) are shown as "no data", never as "down".
The history is kept in net_history.jsonl so it survives a restart.
"""
import json
import os
import socket
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.environ.get("CINEPLEX_NET_HISTORY") or os.path.join(HERE, "net_history.jsonl")

SITE_HOST = "api.kichole.com"
TG_HOST = "api.telegram.org"
INET_TARGETS = (("1.1.1.1", 443), ("8.8.8.8", 443))
INTERVAL = 5.0          # seconds between samples
TIMEOUT = 3.0           # per probe
KEEP_SECONDS = 24 * 3600
MAX_BUCKETS = 240       # points sent to the graph

SEVERITY = {"up": 0, "tg": 1, "site": 2, "dns": 3, "down": 4}

_lock = threading.Lock()
_samples = []           # [ts, inet_ms, dns_ms, site_ms, tg_ms]  oldest first
_started = False
_appended = 0


# ------------------------------------------------------------------ probes
def _ms(t0):
    return round((time.perf_counter() - t0) * 1000, 1)


def _connect(host, port, timeout=TIMEOUT):
    """Milliseconds to open a TCP connection, or None."""
    t0 = time.perf_counter()
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return _ms(t0)
    except OSError:
        return None


def _probe_inet():
    for host, port in INET_TARGETS:
        r = _connect(host, port)
        if r is not None:
            return r
    return None


def _probe_dns(out):
    """Returns (ms, ip) or (None, None). getaddrinfo has no timeout, so it runs in its own thread."""
    res = {}

    def work():
        t0 = time.perf_counter()
        try:
            res["ip"] = socket.getaddrinfo(SITE_HOST, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            res["ms"] = _ms(t0)
        except OSError:
            pass
    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(TIMEOUT + 1)
    out["dns"] = (res.get("ms"), res.get("ip"))


def probe_once():
    """One sample: [ts, inet_ms, dns_ms, site_ms, tg_ms]."""
    out = {}
    jobs = [threading.Thread(target=lambda: out.__setitem__("inet", _probe_inet()), daemon=True),
            threading.Thread(target=_probe_dns, args=(out,), daemon=True),
            threading.Thread(target=lambda: out.__setitem__("tg", _connect(TG_HOST, 443)), daemon=True)]
    for j in jobs:
        j.start()
    deadline = time.time() + TIMEOUT * 2 + 1     # one shared limit, not one per probe
    for j in jobs:
        j.join(max(0.0, deadline - time.time()))
    dns_ms, ip = out.get("dns", (None, None))
    site_ms = _connect(ip, 443) if ip else None
    return [round(time.time(), 1), out.get("inet"), dns_ms, site_ms, out.get("tg")]


def state_of(s):
    _ts, inet, dns, site, tg = s
    if inet is None:
        return "down"
    if dns is None:
        return "dns"
    if site is None:
        return "site"
    if tg is None:
        return "tg"
    return "up"


# ------------------------------------------------------------------ history
def _trim(now):
    cut = now - KEEP_SECONDS
    i = 0
    while i < len(_samples) and _samples[i][0] < cut:
        i += 1
    if i:
        del _samples[:i]


def load():
    """Read the saved history (last 24 hours) and rewrite the file without the old lines."""
    global _appended
    rows = []
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if isinstance(r, list) and len(r) == 5:
                        rows.append(r)
                except ValueError:
                    pass
    except OSError:
        pass
    now = time.time()
    rows = [r for r in rows if now - KEEP_SECONDS <= r[0] <= now + 60]
    with _lock:
        _samples[:] = rows
    _rewrite()
    _appended = 0


def _rewrite():
    try:
        with _lock:
            data = "".join(json.dumps(r) + "\n" for r in _samples)
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        pass


def record(sample):
    """Add one sample to memory and to the history file."""
    global _appended
    with _lock:
        _samples.append(sample)
        _trim(sample[0])
    try:
        with open(HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(sample) + "\n")
    except OSError:
        pass
    _appended += 1
    if _appended >= 20000:      # keep the file from growing forever
        _appended = 0
        _rewrite()


def _loop():
    while True:
        t0 = time.time()
        try:
            record(probe_once())
        except Exception:  # noqa: BLE001  (never let the monitor thread die)
            pass
        time.sleep(max(0.5, INTERVAL - (time.time() - t0)))


def start():
    """Start sampling in the background (once)."""
    global _started
    if _started:
        return
    _started = True
    load()
    threading.Thread(target=_loop, daemon=True, name="netmon").start()


# ------------------------------------------------------------------ what the page asks for
def outages(rows, interval=INTERVAL):
    """Runs of consecutive not-'up' samples. A silence longer than 3 intervals ends a run (that is a gap, not an outage)."""
    out, cur = [], None
    for s in rows:
        st = state_of(s)
        if cur and s[0] - cur["last"] > interval * 3:
            out.append(cur)
            cur = None
        if st == "up":
            if cur:
                out.append(cur)
                cur = None
            continue
        if cur is None:
            cur = {"start": s[0], "last": s[0], "kind": st}
        else:
            cur["last"] = s[0]
            if SEVERITY[st] > SEVERITY[cur["kind"]]:
                cur["kind"] = st
    if cur:
        out.append(cur)
    res = []
    for o in out:
        res.append({"start": o["start"], "end": o["last"] + interval, "seconds": round(o["last"] - o["start"] + interval),
                    "kind": o["kind"]})
    return res


def report(hours=1, now=None):
    """Everything the graph needs for the last `hours` hours."""
    now = now or time.time()
    hours = min(max(float(hours), 0.1), 24)
    span = hours * 3600
    with _lock:
        rows = [r for r in _samples if now - span <= r[0] <= now + 5]
        newest = _samples[-1] if _samples else None
    size = max(INTERVAL, span / MAX_BUCKETS)

    buckets = {}
    for r in rows:
        buckets.setdefault(int((r[0] - (now - span)) // size), []).append(r)
    points = []
    for k in sorted(buckets):
        grp = buckets[k]
        worst = max((state_of(r) for r in grp), key=lambda x: SEVERITY[x])
        ms = [r[3] for r in grp if r[3] is not None]
        points.append({"t": round(now - span + k * size, 1), "state": worst,
                       "ms": round(sum(ms) / len(ms), 1) if ms else None, "max": max(ms) if ms else None})

    states = [state_of(r) for r in rows]
    ups = states.count("up")
    lat = [r[3] for r in rows if r[3] is not None]
    outs = outages(rows)
    last = newest   # the very latest measurement, even if it is older than the chosen period (then "age" shows the silence)
    return {
        "now": round(now, 1), "from": round(now - span, 1), "bucket": size, "interval": INTERVAL,
        "points": points,
        "current": None if not last else {
            "state": state_of(last), "age": round(max(0.0, now - last[0]), 1), "inet": last[1], "dns": last[2], "site": last[3], "tg": last[4]},
        "summary": {
            "samples": len(rows), "uptime_pct": round(100 * ups / len(rows), 2) if rows else None,
            "outages": len(outs), "longest_s": max((o["seconds"] for o in outs), default=0),
            "down_s": sum(o["seconds"] for o in outs),
            "avg_ms": round(sum(lat) / len(lat), 1) if lat else None, "max_ms": max(lat) if lat else None},
        "outages": list(reversed(outs))[:15],
    }
