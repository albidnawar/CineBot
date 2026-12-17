"""Stop Windows from going to sleep on its own while the bot is watching for tickets.

Uses SetThreadExecutionState (the same thing video players use): the screen may still turn off, but the PC
stays awake and connected. It is switched on when monitoring starts and off when it stops, and it ends by
itself if the bot program exits. It cannot stop a sleep you ask for yourself (Start menu > Sleep, the power
button, or the lid on battery).

Windows only; elsewhere it does nothing.
"""
import ctypes
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

_lock = threading.Lock()
_state = {"thread": None, "stop": None}


def _run(stop):
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        stop.wait()
    except Exception:  # noqa: BLE001  (not Windows)
        pass
    finally:
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)   # release
        except Exception:  # noqa: BLE001
            pass


def on():
    """Keep the PC awake. Safe to call repeatedly."""
    with _lock:
        t = _state["thread"]
        if t and t.is_alive():
            return False
        stop = threading.Event()
        # The request belongs to the thread that made it, so one dedicated thread holds it until told to stop.
        th = threading.Thread(target=_run, args=(stop,), daemon=True)
        _state.update(thread=th, stop=stop)
        th.start()
        return True


def off():
    with _lock:
        if _state["stop"]:
            _state["stop"].set()
        t = _state["thread"]
        _state.update(thread=None, stop=None)
    if t:
        t.join(2)


def is_on():
    with _lock:
        t = _state["thread"]
        return bool(t and t.is_alive())
