"""A loud alarm on this laptop for the moment seats are held.

What happens: the volume is pushed to maximum, a siren plays on a loop, and a flashing red window sits on top of
everything with a big STOP button and the hold countdown. It stops when you press the button (or close the
window, or press Enter / Space in it), when you send /stopalarm to the Telegram bot, when you press Stop on the
bot's page, when the hold ends (paid or expired), or on its own after `max_seconds`.

Windows only (winsound + the volume keys); on other systems the alarm is silently skipped.
"""
import ctypes
import io
import math
import os
import struct
import threading
import time
import wave

try:
    import winsound
except ImportError:  # not Windows
    winsound = None

_lock = threading.Lock()
_state = {"stop": None, "thread": None, "wav": None}

RATE = 22050


def siren_wav(seconds=1.6):
    """One siren sweep (rising then falling 650-1500 Hz), full volume, as WAV bytes."""
    n = int(RATE * seconds)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        phase, frames = 0.0, bytearray()
        for i in range(n):
            t = i / n
            sweep = 1 - abs(2 * t - 1)                    # 0 -> 1 -> 0
            freq = 650 + 850 * sweep
            phase += 2 * math.pi * freq / RATE
            s = math.sin(phase)
            s = max(-1.0, min(1.0, s * 1.6))              # push toward a square wave: louder, harsher
            frames += struct.pack("<h", int(s * 32000))
        w.writeframes(bytes(frames))
    return out.getvalue()


def volume_max():
    """Press the 'volume up' key 50 times: Windows goes to 100% and un-mutes."""
    try:
        user32 = ctypes.windll.user32
        for _ in range(50):
            user32.keybd_event(0xAF, 0, 0, 0)            # VK_VOLUME_UP down
            user32.keybd_event(0xAF, 0, 2, 0)            # ... up
            time.sleep(0.005)
    except Exception:  # noqa: BLE001
        pass


def is_ringing():
    with _lock:
        t = _state["thread"]
        return bool(t and t.is_alive() and _state["stop"] and not _state["stop"].is_set())


def stop():
    """Silence the alarm (safe to call any time, from any thread). Returns True if it was ringing."""
    with _lock:
        ev = _state["stop"]
        was = bool(ev and not ev.is_set())
        if ev:
            ev.set()
    return was


def start(title="SEATS HELD", detail="", deadline=None, max_seconds=240, raise_volume=True, headless=False, note=""):
    """Start the alarm (does nothing if it is already ringing). `deadline` = epoch time the hold ends.
    `note` = a line of instructions shown in the window when there is no deadline (ready-to-book alerts)."""
    with _lock:
        t = _state["thread"]
        if t and t.is_alive() and _state["stop"] and not _state["stop"].is_set():
            return False
        ev = threading.Event()
        _state["stop"] = ev
        th = threading.Thread(target=_run, args=(ev, title, detail, deadline, max_seconds, raise_volume, headless, note),
                              daemon=True)
        _state["thread"] = th
    th.start()
    return True


def _siren_path():
    """The siren as a .wav file in the temp folder. Windows can only LOOP a sound that is played from a file
    (looping from memory raises 'Cannot play asynchronously from memory')."""
    import tempfile
    path = os.path.join(tempfile.gettempdir(), "cineplex_bot_siren.wav")
    data = siren_wav()
    try:
        if not os.path.exists(path) or os.path.getsize(path) != len(data):
            with open(path, "wb") as f:
                f.write(data)
    except OSError:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cineplex_bot_siren.wav")
        with open(path, "wb") as f:
            f.write(data)
    return path


def _beep_loop(ev):
    """Last-resort sound if the looped siren can't start: alternating beeps until stopped."""
    try:
        while not ev.is_set():
            winsound.Beep(1500, 300)
            if ev.is_set():
                break
            winsound.Beep(900, 300)
    except Exception:  # noqa: BLE001
        pass


def _start_sound(ev):
    """Start the looping siren. Never raises: a sound problem must not stop the window from appearing."""
    if not winsound:
        return
    try:
        _state["wav"] = _siren_path()
        winsound.PlaySound(_state["wav"], winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
        _state["sound_error"] = None
    except Exception as e:  # noqa: BLE001
        _state["sound_error"] = f"{type(e).__name__}: {e}"
        threading.Thread(target=_beep_loop, args=(ev,), daemon=True).start()


def _run(ev, title, detail, deadline, max_seconds, raise_volume, headless, note=""):
    try:
        if raise_volume:
            volume_max()
        _start_sound(ev)
        if headless:
            ev.wait(max_seconds)
        else:
            _window(ev, title, detail, deadline, max_seconds, note)
    finally:
        ev.set()
        if winsound:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:  # noqa: BLE001
                pass


def _window(ev, title, detail, deadline, max_seconds, note=""):
    """Flashing always-on-top window with a big STOP button. Everything Tk happens in this one thread."""
    try:
        import tkinter as tk
    except Exception:  # noqa: BLE001  (no tkinter / no display: sound only)
        ev.wait(max_seconds)
        return
    try:
        root = tk.Tk()
    except Exception:  # noqa: BLE001
        ev.wait(max_seconds)
        return
    root.title("Cineplex bot - " + title)
    root.attributes("-topmost", True)
    w, h = 560, 340 if note else 300
    root.geometry(f"{w}x{h}+{max(0, root.winfo_screenwidth() - w - 30)}+30")
    colours = ("#c40000", "#ff3b30")
    big = ("Segoe UI", 22, "bold")
    head = tk.Label(root, text=title, font=("Segoe UI", 30, "bold"), fg="white", bg=colours[0])
    head.pack(fill="x", pady=(14, 0))
    info = tk.Label(root, text=detail, font=("Segoe UI", 13), fg="white", bg=colours[0], wraplength=w - 30, justify="center")
    info.pack(fill="x", padx=12)
    count = tk.Label(root, text=note, font=("Segoe UI", 13, "bold") if note else big, fg="white", bg=colours[0],
                     wraplength=w - 30, justify="center")
    count.pack(fill="x", pady=4)
    btn = tk.Button(root, text="STOP ALARM", font=("Segoe UI", 24, "bold"), bg="white", fg="#c40000",
                    activebackground="#ffd0d0", command=ev.set, relief="raised", bd=6)
    btn.pack(fill="both", expand=True, padx=20, pady=(4, 16))
    root.protocol("WM_DELETE_WINDOW", ev.set)
    for key in ("<Return>", "<space>", "<Escape>"):
        root.bind(key, lambda e: ev.set())
    t_end = time.time() + max_seconds
    flip = [0]

    def tick():
        if ev.is_set() or time.time() > t_end:
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass
            return
        flip[0] ^= 1
        bg = colours[flip[0]]
        for wdg in (root, head, info, count):
            wdg.configure(bg=bg)
        if deadline:
            left = max(0, int(deadline - time.time()))
            count.configure(text=f"Pay within {left // 60}:{left % 60:02d}" if left else "Hold time is up")
        root.after(350, tick)

    root.after(0, tick)
    root.after(200, lambda: (root.lift(), root.focus_force()))
    # lets the tests press the button / keys without touching Tk objects from another thread
    _state["hooks"] = {"button": btn.invoke, "enter": lambda: root.event_generate("<Return>"),
                       "space": lambda: root.event_generate("<space>")}
    try:
        root.mainloop()
    finally:
        _state["hooks"] = None
        # Free every Tk object here, in the thread that made them. If they were left for the garbage
        # collector, another thread could delete them later and Tcl would complain (or crash).
        root = head = info = count = btn = tick = None
        import gc
        gc.collect()
