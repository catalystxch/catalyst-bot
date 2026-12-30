"""Desktop entry point that wraps the Flask server in a PyWebView window

Top-level launcher for CATalyst. Starts the Flask API server (`api_server.py`)
in a background thread, opens a native frameless PyWebView window that loads
the dashboard from loopback, wires the system tray and native notifications,
and coordinates graceful shutdown with window-state persistence. On Windows
it transparently respawns under `pythonw.exe` so the console window is hidden
during normal use.

Key responsibilities:
    - Launch and supervise the embedded Flask server thread
    - Create the PyWebView window and inject the AppBridge as `js_api`
    - Own the tray icon, native notifications, and window-state persistence
    - Dispatch `main(argv)` to `run_desktop_mode(dev_mode)` or `run_flask_mode()`

The `--flask` flag skips the desktop window and serves the GUI to a browser
at localhost:5000; `--dev` runs both simultaneously for debugging.
"""

import sys
import os
import io
import signal
import threading
import time
import argparse
import subprocess
import importlib.util
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

# ---------------------------------------------------------------------------
# Fix Windows cp1252 terminal encoding so emoji in log messages don't crash.
# Forces UTF-8 on stdout/stderr (including sys.__stdout__/__stderr__ used by
# super_log's slog() function).
# ---------------------------------------------------------------------------
_under_pythonw = (
    sys.platform == "win32"
    and os.path.basename(sys.executable or "").lower() == "pythonw.exe"
)

if sys.platform == "win32":
    # stdout and __stdout__ share a buffer, so detach old wrapper first.
    # Under pythonw.exe both are None — redirect to a startup log so that
    # print() calls don't crash and startup errors are captured on disk.
    _pythonw_log = None  # opened lazily below
    for _pair in [("stdout", "__stdout__"), ("stderr", "__stderr__")]:
        _st = getattr(sys, _pair[0], None)
        if _st is not None and hasattr(_st, "buffer"):
            _buf = _st.detach()  # disconnect old wrapper without closing buffer
            _wrapped = io.TextIOWrapper(
                _buf,
                encoding="utf-8",
                errors="replace",
                line_buffering=True,
            )
            setattr(sys, _pair[0], _wrapped)
            setattr(sys, _pair[1], _wrapped)
        elif _st is None and _under_pythonw:
            # pythonw.exe — open a startup log file so print() works
            if _pythonw_log is None:
                _pythonw_log = open(os.devnull, "w", encoding="utf-8")
            setattr(sys, _pair[0], _pythonw_log)
            setattr(sys, _pair[1], _pythonw_log)

# ---------------------------------------------------------------------------
# Early path setup — make application modules importable.
#
# The application code lives under `src/catalyst/`. We put that directory
# on sys.path so flat imports like `from api_server import ...` resolve
# without every module having to know it lives inside a `src/` tree. The
# repo root stays on sys.path too for any stragglers that look next to
# desktop_app.py (e.g. bundled assets).
# ---------------------------------------------------------------------------
APP_DIR = os.path.dirname(os.path.abspath(__file__))
_SRC_DIR = os.path.join(APP_DIR, "src", "catalyst")
os.chdir(APP_DIR)
for _p in (_SRC_DIR, APP_DIR):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)


def _bundle_path(relative: str) -> str:
    """Return the absolute path to a bundled resource file.

    In a PyInstaller onedir bundle, data files are extracted alongside the
    executable in sys._MEIPASS.  In normal (dev) mode, files live next to
    this script.  Using this helper ensures path resolution is correct in
    both environments.

    Usage:
        path = _bundle_path('bot_gui.html')
        path = _bundle_path('splash.exe')
    """
    base = getattr(sys, "_MEIPASS", APP_DIR)
    return os.path.join(base, relative)


# ---------------------------------------------------------------------------
# Version & constants
# ---------------------------------------------------------------------------
try:
    from _version import get_version as _get_app_version
except ImportError:
    from _version import __version__ as APP_VERSION
else:
    APP_VERSION = _get_app_version()

APP_NAME = "CATalyst"
WINDOWS_APP_USER_MODEL_ID = APP_NAME
FLASK_HOST = "127.0.0.1"


def _normalize_flask_port(value) -> int:
    """Return a valid configured loopback port or the stable default."""

    try:
        port = int(value)
    except (TypeError, ValueError):
        return 5000
    return port if 1 <= port <= 65535 else 5000


try:
    FLASK_PORT = _normalize_flask_port(os.environ.get("CATALYST_FLASK_PORT", "5000"))
except Exception:
    FLASK_PORT = 5000
WINDOW_WIDTH = 1600
WINDOW_HEIGHT = 1000
WINDOW_MIN_WIDTH = 1000
WINDOW_MIN_HEIGHT = 700
_startup_diagnostics_status = None
# Set when startup is blocked only by state CATalyst can settle itself (an
# unconfirmed wallet action, a dead predecessor's lease, ...). The app then
# opens normally with every wallet mutation still blocked by the gate, and a
# background worker keeps running the proof-only recovery until it is safe.
_startup_settlement_authorization = None
_STARTUP_SETTLEMENT_RETRY_SECONDS = 20.0
_STARTUP_SETTLEMENT_UNSETTLEABLE_REASONS = frozenset(
    {
        "DATABASE_RECOVERY_REQUIRED",
        "DATABASE_INTEGRITY_FAILED",
        "STARTUP_INITIALIZATION_FAILED",
    }
)
# Wallet identity problems need the operator (connect or select the right
# wallet), so they keep the explanatory diagnostics page.
_STARTUP_SETTLEMENT_UNSETTLEABLE_CHECKS = frozenset(
    {"database_integrity", "startup_initialization", "wallet_identity_freshness"}
)
_LEGACY_STARTUP_RECOVERY_MAX_ATTEMPTS = 3
_LEGACY_STARTUP_RECOVERY_RETRY_DELAY_SECONDS = 1.0
_STARTUP_DEAD_LEASE_MAX_WAIT_SECONDS = 31.0
_STARTUP_DEAD_LEASE_EXPIRY_GRACE_SECONDS = 0.05


def _configure_linux_webengine_env() -> None:
    """Configure embedded Linux web engines before pywebview imports."""
    if not sys.platform.startswith("linux"):
        return

    existing = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").strip()
    required_flags = (
        "--disable-features=BlockInsecurePrivateNetworkRequests,"
        "PrivateNetworkAccessSendPreflights,"
        "PrivateNetworkAccessRespectPreflightResults",
        "--allow-insecure-localhost",
    )
    for flag in required_flags:
        if flag not in existing:
            existing = f"{existing} {flag}".strip()
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = existing


def _browser_bootstrap_url() -> str:
    """Return the private first-navigation URL for this process's browser."""
    import api_server

    token = quote(api_server._LOCAL_API_BOOTSTRAP_TOKEN, safe="")
    return f"http://{FLASK_HOST}:{FLASK_PORT}/?bootstrap={token}"


def _initial_desktop_url() -> str:
    """Return the first URL shown in the native desktop window."""
    flask_url = _browser_bootstrap_url()
    if sys.platform.startswith("linux") or FLASK_PORT != 5000:
        return flask_url

    splash_path = _bundle_path("splash.html")
    if os.path.exists(splash_path):
        import pathlib

        token = quote(flask_url.split("bootstrap=", 1)[1], safe="")
        # Edge WebView2 treats a query on file:// as part of the filename.
        # A fragment survives native file navigation and remains local.
        return f"{pathlib.Path(splash_path).as_uri()}#bootstrap={token}"
    return flask_url


def _redacted_desktop_url(url: str) -> str:
    """Keep the startup log free of the private browser credential."""
    return urlsplit(url)._replace(query="", fragment="").geturl()


# True when the app is running without a visible console (pythonw.exe or
# after _hide_windows_console() is called).  The crash handler uses this to
# decide whether to show a native dialog instead of printing to the terminal.
_CONSOLE_HIDDEN = _under_pythonw
_RESPAWN_ENV = "BOT_GUI_RESPAWNED_UNDER_PYTHONW"
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000


def _kill_on_close_job_limit_flags() -> int:
    """Return the Windows Job Object flags used by the desktop parent."""
    return JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK


# Window geometry persistence is resolved lazily.  The duplicate-process
# diagnostics path must not import user_paths because that module performs a
# first-run migration and creates files at import time.
_WINDOW_STATE_FILE = None


def _window_state_path() -> str:
    global _WINDOW_STATE_FILE
    if _WINDOW_STATE_FILE is None:
        try:
            from user_paths import window_state_file

            _WINDOW_STATE_FILE = window_state_file()
        except Exception:
            _WINDOW_STATE_FILE = os.path.join(APP_DIR, ".window_state.json")
    return _WINDOW_STATE_FILE


def _load_window_state() -> dict:
    """Return the last saved window size/position, or {} if none."""
    try:
        import json as _json

        path = _window_state_path()
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        if not isinstance(data, dict):
            return {}
        # Minimal validation — ignore obviously bad values
        width = int(data.get("width", 0) or 0)
        height = int(data.get("height", 0) or 0)
        if width < WINDOW_MIN_WIDTH or height < WINDOW_MIN_HEIGHT:
            return {}
        if width > 8000 or height > 8000:
            return {}
        return {
            "width": width,
            "height": height,
            "x": int(data.get("x", 0) or 0),
            "y": int(data.get("y", 0) or 0),
            "maximized": bool(data.get("maximized", False)),
        }
    except Exception as e:
        print(f"[WINDOW] Could not load window state: {e}", flush=True)
        return {}


def _save_window_state(window) -> None:
    """Persist the current window size/position to disk."""
    if window is None:
        return
    try:
        import json as _json

        state = {
            "width": int(getattr(window, "width", 0) or 0),
            "height": int(getattr(window, "height", 0) or 0),
            "x": int(getattr(window, "x", 0) or 0),
            "y": int(getattr(window, "y", 0) or 0),
        }
        # Skip obviously invalid snapshots (e.g. minimized window reports 0/0)
        if state["width"] < WINDOW_MIN_WIDTH or state["height"] < WINDOW_MIN_HEIGHT:
            return
        with open(_window_state_path(), "w", encoding="utf-8") as fh:
            _json.dump(state, fh)
    except Exception as e:
        print(f"[WINDOW] Could not save window state: {e}", flush=True)


def _should_restore_saved_window_position() -> bool:
    """Return True when saved x/y coordinates should be passed to PyWebView."""
    override = os.environ.get("CATALYST_RESTORE_WINDOW_POSITION", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False
    return sys.platform in {"win32", "darwin"}


def _apply_window_icon_win32(ico_path: str) -> None:
    """Set the CATalyst .ico as the Win32 window icon (taskbar + Alt+Tab).

    PyWebView does not expose a window icon API, and in dev mode
    (python desktop_app.py) the OS defaults to Python's snake icon.
    This function fixes that by sending WM_SETICON directly to the
    HWND via ctypes — works in both dev mode and the built .exe.

    Runs in a background thread because the window may not exist yet
    when the bot is starting.  Polls for up to 15 seconds.
    """
    if sys.platform != "win32":
        return
    if not os.path.isfile(ico_path):
        return

    import ctypes
    import ctypes.wintypes

    WM_SETICON = 0x0080
    ICON_SMALL = 0  # 16 × 16 — title bar
    ICON_BIG = 1  # 32 × 32 — taskbar / Alt+Tab
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    LR_DEFAULTSIZE = 0x0040

    pid = os.getpid()

    # --- Helper: enumerate visible top-level windows owned by our PID ---
    def _find_hwnd() -> int:
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
        def _cb(hwnd, _):
            if not ctypes.windll.user32.IsWindowVisible(hwnd):
                return True
            pid_buf = ctypes.wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_buf))
            if pid_buf.value == pid:
                found.append(hwnd)
            return True

        ctypes.windll.user32.EnumWindows(_cb, 0)
        # Prefer a window whose title matches APP_NAME
        for h in found:
            buf = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetWindowTextW(h, buf, 256)
            if APP_NAME.lower() in buf.value.lower():
                return h
        return found[0] if found else 0

    deadline = time.time() + 15.0
    hwnd = 0
    while not hwnd and time.time() < deadline:
        time.sleep(0.25)
        hwnd = _find_hwnd()

    if not hwnd:
        print(
            "  [ICON] Warning: window HWND not found — taskbar icon unchanged.",
            flush=True,
        )
        return

    small_ico = ctypes.windll.user32.LoadImageW(
        None, ico_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE
    )
    big_ico = ctypes.windll.user32.LoadImageW(
        None, ico_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE
    )
    # Fallback: let Windows pick the best size from the .ico file
    if not small_ico:
        small_ico = ctypes.windll.user32.LoadImageW(
            None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
        )
    if not big_ico:
        big_ico = small_ico

    if small_ico:
        ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small_ico)
    if big_ico:
        ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big_ico)

    print(f"  [ICON] Taskbar icon set from {os.path.basename(ico_path)}", flush=True)


def _set_windows_app_user_model_id() -> None:
    """Set the Windows App User Model ID (AUMID) so the taskbar groups all
    CATalyst windows together under the same identity regardless of whether the
    app is launched from the built .exe, pythonw, or python.

    Without an explicit AUMID, Windows falls back to the executable path, which
    means python.exe / pythonw.exe / Catalyst.exe each get their own
    taskbar bucket.  Setting a stable AUMID unifies them and also makes
    jump-lists and Start-Menu pinning work correctly.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            WINDOWS_APP_USER_MODEL_ID
        )
    except Exception:
        pass


def _hide_windows_console() -> bool:
    """Hide the parent console window in normal desktop mode.

    This keeps the app GUI-only for day-to-day use on Windows while still
    allowing explicit console mode in dev or Flask-only runs.
    """
    global _CONSOLE_HIDDEN
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
            _CONSOLE_HIDDEN = True
            return True
    except Exception:
        pass
    return False


def _show_fatal_error_dialog(message: str):
    """Show a native fatal error dialog when no console is visible."""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, APP_NAME, 0x10)
            return
        except Exception:
            pass
    print(message)


def _get_pythonw_executable() -> str:
    """Find a matching pythonw.exe for the current interpreter."""
    if sys.platform != "win32":
        return ""
    exe = os.path.abspath(sys.executable or "")
    base = os.path.basename(exe).lower()
    if base == "pythonw.exe":
        return exe
    candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(candidate):
        return candidate
    return ""


def _respawn_under_pythonw() -> bool:
    """Restart the app under pythonw so no console is created at all.

    Hiding a console after launch still leaves a Windows taskbar entry when the
    process itself was started by python.exe. Relaunching under pythonw avoids
    creating that console in the first place.
    """
    if sys.platform != "win32":
        return False
    if os.environ.get(_RESPAWN_ENV) == "1":
        return False
    if os.path.basename(sys.executable or "").lower() == "pythonw.exe":
        return False

    pythonw = _get_pythonw_executable()
    if not pythonw:
        return False

    env = os.environ.copy()
    env[_RESPAWN_ENV] = "1"
    creationflags = 0
    for flag_name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP"):
        creationflags |= getattr(subprocess, flag_name, 0)

    cmd = [pythonw, os.path.abspath(__file__), *sys.argv[1:]]
    try:
        subprocess.Popen(
            cmd,
            cwd=APP_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        return True
    except Exception:
        return False


def check_port_free(port: int) -> bool:
    """Check if localhost port is available. Returns True if free."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(1)
        sock.connect(("127.0.0.1", port))
        sock.close()
        return False  # Port is in use
    except (ConnectionRefusedError, OSError, socket.timeout):
        return True  # Port is free
    finally:
        try:
            sock.close()
        except Exception:
            pass


# Module-level handles so the OS resources (singleton lock, kill-on-close
# Job Object) survive the lifetime of the process. If these are GC'd the
# lock is released, the job is destroyed early, and the protection breaks.
_instance_lock_handle = None
_kill_on_close_job = None


def _enable_pythonw_startup_log() -> None:
    """Enable persistent launcher logging only after startup ownership."""

    global _pythonw_log
    if not _under_pythonw:
        return
    try:
        from read_only_diagnostics import _data_directory

        log_dir = _data_directory()
        log_dir.mkdir(parents=True, exist_ok=True)
        persistent = open(
            log_dir / "startup.log",
            "w",
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        return
    previous = _pythonw_log
    _pythonw_log = persistent
    for stream_name in ("stdout", "__stdout__", "stderr", "__stderr__"):
        setattr(sys, stream_name, persistent)
    if previous is not None and previous is not persistent:
        try:
            previous.close()
        except Exception:
            pass


def _instance_lock_path() -> str:
    """Path to the cross-process singleton lock file."""
    from read_only_diagnostics import _data_directory

    return str(_data_directory() / ".instance.lock")


def _acquire_instance_lock() -> bool:
    """Acquire an exclusive cross-process singleton lock.

    The previous duplicate-prevention logic relied on `check_port_free()`
    after Flask startup. That left a 1-2 second race window during Python
    startup where a second launch could pass the port check before
    instance #1 had bound 5000. Both instances would then run their own
    Flask, AppBridge, and coin-prep worker — the workers would race to
    split the same wallet coins, and Sage would reject the loser with
    MEMPOOL_CONFLICT.

    OS-level file locks close that window: the lock is granted atomically
    by the kernel and is released automatically when the process dies
    (even on SIGKILL / Task Manager / power loss), so there is no stale-
    lock-file problem to clean up.

    Returns True when the lock is held by us. Returns False when another
    instance already holds it — caller should redirect the user to the
    running instance and exit.
    """
    global _instance_lock_handle
    lock_path = _instance_lock_path()
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fh = open(lock_path, "a+", encoding="utf-8")
    except Exception as e:
        print(
            f"[INSTANCE-LOCK] Could not open {lock_path}: {e} — skipping lock",
            flush=True,
        )
        return False
    try:
        if sys.platform == "win32":
            import msvcrt

            # msvcrt.locking() locks bytes starting at the *current* file
            # position. "a+" leaves the position at end-of-file, so without
            # this seek a second launcher (which sees the file populated by
            # instance #1) would lock a different byte and the call would
            # succeed; both processes pass the singleton check, both run
            # coin-prep, both race the wallet -> MEMPOOL_CONFLICT cascade.
            # Pin the lock to byte 0 so every process contends on the same
            # region.
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            # flock locks the open file description, not a byte range, so
            # file position doesn't matter on POSIX.
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        try:
            fh.close()
        except Exception:
            pass
        return False
    try:
        # Identify this process in the lock file. We must seek past the
        # locked byte (Windows: byte 0) before truncating, otherwise the
        # subsequent write/truncate could clip the locked region.
        fh.seek(1) if sys.platform == "win32" else fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} started={int(time.time())}\n")
        fh.flush()
    except Exception:
        pass
    _instance_lock_handle = fh
    return True


def _release_instance_lock() -> bool:
    """Close the desktop singleton handle on every rejected startup path."""

    global _instance_lock_handle
    handle = _instance_lock_handle
    _instance_lock_handle = None
    if handle is None:
        return False
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    finally:
        try:
            handle.close()
        except Exception:
            pass
    return True


def _instance_lock_reported_pid() -> int | None:
    """Read the current profile's lock owner without touching the locked byte."""

    try:
        with open(_instance_lock_path(), "r", encoding="utf-8", errors="replace") as fh:
            if sys.platform == "win32":
                fh.seek(1)
            text = fh.read(160)
        for token in text.split():
            if token.startswith("pid="):
                candidate = int(token.partition("=")[2])
                if candidate > 0 and candidate != os.getpid():
                    return candidate
    except Exception:
        # A stale or partially-written lock is not owner evidence.
        pass
    return None


def _current_profile_owner_pid() -> int | None:
    """Return only an owner PID evidenced by this profile's lease or lock."""

    try:
        from read_only_diagnostics import read_safety_status

        lease = read_safety_status().get("lease", {})
        candidate = int(lease.get("owner_pid") or 0)
        if lease.get("active") is True and candidate > 0 and candidate != os.getpid():
            return candidate
    except Exception:
        # Fall back to the independently maintained instance lock below.
        pass
    return _instance_lock_reported_pid()


def _focus_catalyst_window_with_user32(
    user32, callback_factory, *, owner_pid: int, kernel32=None
) -> bool:
    """Restore the exact native CATalyst window exposed by another process."""

    import ctypes
    import ctypes.wintypes

    wintypes = ctypes.wintypes

    target = []

    @callback_factory
    def inspect_window(handle, _context):
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(owner_pid))
        if owner_pid.value != expected_owner_pid:
            return True
        length = int(user32.GetWindowTextLengthW(handle) or 0)
        if length < 1:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(handle, buffer, len(buffer))
        if buffer.value.strip().casefold() == APP_NAME.casefold():
            target.append(handle)
            return False
        return True

    expected_owner_pid = int(owner_pid)
    user32.EnumWindows(inspect_window, 0)
    if not target:
        return False
    handle = target[0]
    user32.ShowWindow(handle, 9)  # SW_RESTORE
    user32.BringWindowToTop(handle)
    activated = bool(user32.SetForegroundWindow(handle))
    if activated and int(user32.GetForegroundWindow() or 0) == int(handle):
        return True

    # Windows may deny SetForegroundWindow when CATalyst is launched by a
    # background process (for example an updater or automated smoke test).
    # Temporarily join the foreground thread's input queue, perform the same
    # activation, and always detach again.  This is limited to the HWND whose
    # PID was proven by the current profile's lease/instance lock above.
    attached_threads = []
    current_thread = 0
    try:
        foreground_handle = int(user32.GetForegroundWindow() or 0)
        if foreground_handle <= 0:
            return False
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        current_thread = int(kernel32.GetCurrentThreadId() or 0)
        foreground_thread = int(
            user32.GetWindowThreadProcessId(foreground_handle, None) or 0
        )
        target_thread = int(user32.GetWindowThreadProcessId(handle, None) or 0)
        if current_thread <= 0 or foreground_thread <= 0 or target_thread <= 0:
            return False
        for thread_id in dict.fromkeys((foreground_thread, target_thread)):
            if thread_id == current_thread:
                continue
            if not user32.AttachThreadInput(current_thread, thread_id, True):
                return False
            attached_threads.append(thread_id)
        user32.ShowWindow(handle, 9)  # SW_RESTORE
        user32.BringWindowToTop(handle)
        activated = bool(user32.SetForegroundWindow(handle))
    except Exception:
        return False
    finally:
        for thread_id in reversed(attached_threads):
            try:
                user32.AttachThreadInput(current_thread, thread_id, False)
            except Exception:
                pass
    return activated and int(user32.GetForegroundWindow() or 0) == int(handle)


def _focus_existing_catalyst_window(
    *, owner_pid=None, timeout_seconds: float = 5.0, focus_attempt=None
) -> bool:
    """Bring an already-running CATalyst desktop window back to the front."""

    if sys.platform != "win32":
        return False
    try:
        verified_owner_pid = int(owner_pid or _current_profile_owner_pid() or 0)
    except (TypeError, ValueError):
        return False
    if verified_owner_pid <= 0 or verified_owner_pid == os.getpid():
        return False
    try:
        if focus_attempt is None:
            import ctypes
            import ctypes.wintypes

            callback_type = ctypes.WINFUNCTYPE(
                ctypes.wintypes.BOOL,
                ctypes.wintypes.HWND,
                ctypes.wintypes.LPARAM,
            )
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            focus_attempt = lambda candidate: _focus_catalyst_window_with_user32(
                user32, callback_type, owner_pid=candidate
            )

        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            if focus_attempt(verified_owner_pid):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
    except Exception:
        return False


def _open_existing_instance_in_browser(port: int) -> None:
    """Open this non-owner process's branded read-only diagnostics page."""

    _app_url = f"http://{FLASK_HOST}:{int(port)}/"
    print(f"\n  {APP_NAME} could not start normally — opening {_app_url}", flush=True)
    try:
        import webbrowser

        webbrowser.open(_app_url)
    except Exception:
        pass


def _attach_to_kill_on_close_job() -> bool:
    """Assign this process to a Windows Job Object that kills every child
    when the parent dies — including SIGKILL / Task Manager / power loss.

    Without this, coin-prep workers spawned via subprocess.Popen survive
    a forced parent-kill on Windows (no SIGHUP is sent), and continue
    submitting split TXs to Sage from the dead. That orphan-worker class
    of bug is what produced the MEMPOOL_CONFLICT cascade earlier today.

    Children of this process inherit job assignment automatically on
    Windows 8+ via nested-job support. We hold the job handle for the
    lifetime of this process; when the kernel releases it on exit, the
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE flag terminates everything still
    running in the job. The job also allows explicit child breakaway so
    independently owned external apps can survive CATalyst shutdown.

    Returns True on success. False on platforms / Windows versions where
    nested jobs aren't supported — non-fatal, startup continues without
    the protection (the singleton lock still bounds duplicate parents).
    """
    global _kill_on_close_job
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import ctypes.wintypes
    except Exception:
        return False

    wintypes = ctypes.wintypes

    JobObjectExtendedLimitInformation = 9

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE

        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            return False

        limits = _EXTENDED_LIMIT()
        limits.BasicLimitInformation.LimitFlags = _kill_on_close_job_limit_flags()
        if not kernel32.SetInformationJobObject(
            h_job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            return False

        if not kernel32.AssignProcessToJobObject(h_job, kernel32.GetCurrentProcess()):
            # Most common failure: the parent (e.g. Explorer) already put us in
            # a job that doesn't allow nesting. Non-fatal — singleton lock
            # alone still prevents duplicate parents.
            return False

        _kill_on_close_job = h_job
        return True
    except Exception as e:
        print(f"[JOB] Could not attach to kill-on-close job: {e}", flush=True)
        return False


def wait_for_flask(timeout: float = 15.0) -> bool:
    """Wait for Flask to start accepting connections. Returns True if ready."""
    import socket

    start = time.time()
    while time.time() - start < timeout:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(1)
            sock.connect((FLASK_HOST, FLASK_PORT))
            sock.close()
            return True
        except (ConnectionRefusedError, OSError, socket.timeout):
            time.sleep(0.3)
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return False


def _reserve_owner_server_port():
    """Reserve and publish the exact loopback port selected by this owner."""

    import read_only_diagnostics

    global FLASK_PORT
    reservation = read_only_diagnostics.reserve_loopback_port(FLASK_PORT)
    FLASK_PORT = reservation.port
    os.environ["CATALYST_FLASK_PORT"] = str(FLASK_PORT)
    return reservation


def _start_owned_runtime_services() -> None:
    """Start owner-only services after the HTTP socket is safely reserved."""

    import api_server

    if api_server.wallet_setup_bootstrap_active():
        return
    if _startup_settlement_authorization is not None:
        api_server.begin_startup_settlement(_startup_settlement_authorization)
        _start_startup_settlement_worker()
        return
    authorization = api_server.initialize_mutation_runtime()
    if not authorization.get("allowed"):
        raise RuntimeError("mutation lease was lost before server startup")
    api_server._start_owned_runtime_services(authorization)


def start_flask_server(reservation):
    """
    Start the Flask API server in the current thread.
    This runs in a daemon thread so it dies when the main process exits.
    """
    # Import api_server - this triggers all the module imports and init
    import api_server

    # Initialise database
    from database import init_database

    init_database()

    # A pristine first launch serves the wallet setup shell before any exact
    # wallet identity exists. The setup endpoint promotes this same process
    # and constructs the bot only after binding that identity.
    # While startup recovery settles, the bot is constructed by the settlement
    # worker once this process owns the mutation gate.
    if (
        not api_server.wallet_setup_bootstrap_active()
        and not api_server.startup_settlement_active()
    ):
        api_server.create_bot()

    # Wallet startup is triggered later by the GUI via POST /api/wallet/begin-startup
    # after the user accepts the disclaimer and chooses how to connect to Sage.
    # Do NOT call sage_node.start_preload() here — it would auto-launch Sage
    # before the user reaches the "Connect to Sage" screen.

    # Record session start time — dashboard/logs only show events from THIS session
    from datetime import datetime, timezone

    api_server._session_start_time = datetime.now(timezone.utc).isoformat()

    # Restore log clear-point from database
    try:
        from database import get_setting

        saved = get_setting("logs_cleared_at")
        if saved:
            api_server._logs_cleared_at = saved
    except Exception:
        pass

    # Restore fresh-run cutoff so PnL/history stay scoped to the current run
    try:
        restored_cutoff = api_server._restore_run_history_cutoff_from_events()
        if restored_cutoff:
            print(f"  [Fresh Run] Restored history cutoff: {restored_cutoff}")
    except Exception:
        pass

    # Run Flask (this blocks until shutdown)
    from database import log_event

    log_event(
        "info",
        "server_started",
        f"Desktop app v{APP_VERSION} starting Flask on port {FLASK_PORT}",
    )

    api_server._serve_flask_app_on_reservation(reservation)


def run_desktop_mode(dev_mode: bool = False):
    """Main desktop app flow."""
    # WebKit2GTK 4.1+ runs the WebProcess inside a bubblewrap sandbox that
    # puts it in a separate network namespace, blocking access to the host's
    # loopback interface (127.0.0.1). Setting this env var before the first
    # import of webview disables that sandbox so localhost works.
    if sys.platform.startswith("linux"):
        os.environ.setdefault("WEBKIT_DISABLE_SANDBOX", "1")
        _configure_linux_webengine_env()

    try:
        import webview
    except ImportError:
        print("\n  ERROR: pywebview is not installed.")
        print("  Install it with: pip install pywebview --break-system-packages")
        print("  Running in Flask-only mode instead.\n")
        run_flask_mode()
        return

    print(f"\n  {APP_NAME} v{APP_VERSION}")
    print(f"  {'=' * 40}")

    reservation = None
    try:
        reservation = _reserve_owner_server_port()
        _start_owned_runtime_services()
    except BaseException:
        if reservation is not None:
            reservation.release()
        _cleanup()
        raise

    # Start Flask in background thread
    print(f"  Starting Flask server on port {FLASK_PORT}...")
    try:
        flask_thread = threading.Thread(
            target=start_flask_server,
            args=(reservation,),
            daemon=True,
            name="FlaskServer",
        )
        flask_thread.start()
    except BaseException:
        reservation.release()
        _cleanup()
        raise

    # Wait for Flask to be ready
    print("  Waiting for Flask to accept connections...")
    if not wait_for_flask(timeout=20.0):
        print("\n  ERROR: Flask didn't start within 20 seconds.")
        print("  Check the console output above for errors.")
        reservation.release()
        _cleanup()
        sys.exit(1)

    print("  Flask is ready.")

    # Start system tray in background
    tray, tray_thread = _start_system_tray()

    # Start notification manager
    try:
        from notification_manager import NotificationManager

        notifier = NotificationManager(app_name=APP_NAME)
        print("  Notifications enabled.")
    except ImportError as e:
        print(f"  Notifications disabled ({e}).")
        notifier = None
    except Exception as e:
        print(f"  Notifications failed: {e}")
        notifier = None

    # Wire up tray callbacks
    if tray:
        tray.on_show_dashboard = lambda: _show_window(webview)
        # Tray "Exit" now routes through the SAME graceful shutdown as the
        # in-window X button: show the window, trigger the shutdown modal,
        # and let the user confirm (or cancel) offer cancellation. This
        # removes the previous inconsistency where tray exit silently
        # bypassed the shutdown confirmation.
        tray.on_quit = lambda: _tray_graceful_quit(webview, tray)

        # Phase 3: Start / Stop from tray — call Flask API and show window
        # Read the auth token from the environment (set by api_server at import time).
        _tray_token = os.environ.get("BOT_LOCAL_WRITE_TOKEN", "")

        def _tray_start_bot():
            """Start bot from tray: call Flask, then bring window to front."""
            try:
                import urllib.request

                req = urllib.request.Request(
                    f"http://{FLASK_HOST}:{FLASK_PORT}/api/bot/start",
                    data=b"{}",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "X-Bot-Local-Token": _tray_token,
                    },
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    _ = resp.read()
            except Exception as e:
                print(f"[TRAY] Start bot failed: {e}", flush=True)
            _show_window(webview)

        def _tray_stop_bot():
            """Stop bot from tray: call Flask."""
            try:
                import urllib.request

                req = urllib.request.Request(
                    f"http://{FLASK_HOST}:{FLASK_PORT}/api/bot/stop",
                    data=b"{}",
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "X-Bot-Local-Token": _tray_token,
                    },
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    _ = resp.read()
            except Exception as e:
                print(f"[TRAY] Stop bot failed: {e}", flush=True)

        tray.on_start_bot = _tray_start_bot
        tray.on_stop_bot = _tray_stop_bot

    # Wire up notifier to bot events (if both available)
    if notifier:
        _wire_notifications(notifier)

    # Phase 3: Start tray status poller — polls /api/status every 10s
    # and calls tray.update_tray_state() so the icon/tooltip/menu stay current.
    if tray:
        tray_poll_thread = threading.Thread(
            target=_poll_tray_status, args=(tray,), daemon=True, name="TrayStatusPoller"
        )
        tray_poll_thread.start()

    print("\n  Launching desktop window...")
    if dev_mode:
        print(f"  Dev mode browser URL: {_browser_bootstrap_url()}")

    # Create JS bridge for window.pywebview.api calls
    try:
        from app_bridge import AppBridge

        bridge = AppBridge()
        print("  JS bridge ready (AppBridge).")
    except Exception as e:
        print(f"  Warning: JS bridge failed to load: {e}")
        bridge = None

    # Restore last-saved window geometry if we have one
    _saved_state = _load_window_state()
    _win_width = _saved_state.get("width", WINDOW_WIDTH)
    _win_height = _saved_state.get("height", WINDOW_HEIGHT)
    if _should_restore_saved_window_position():
        _win_x = _saved_state.get("x")
        _win_y = _saved_state.get("y")
    else:
        _win_x = None
        _win_y = None

    _initial_url = _initial_desktop_url()
    print(f"  Desktop window URL: {_redacted_desktop_url(_initial_url)}", flush=True)

    _create_window_kwargs = dict(
        title=APP_NAME,
        url=_initial_url,
        js_api=bridge,
        width=_win_width,
        height=_win_height,
        min_size=(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT),
        resizable=True,
        frameless=True,
        shadow=True,
        easy_drag=False,
        text_select=False,
        background_color="#0B0E14",
    )
    # Only pass x/y if we actually have a saved position — PyWebView will
    # centre on primary display otherwise, which is the correct default.
    if _win_x is not None and _win_y is not None:
        _create_window_kwargs["x"] = _win_x
        _create_window_kwargs["y"] = _win_y

    window = webview.create_window(**_create_window_kwargs)

    # Apply CATalyst icon to the taskbar / Alt+Tab button via Win32 WM_SETICON.
    # PyWebView has no icon API — in dev mode the OS shows Python's snake icon
    # by default.  We patch it in a background thread (the window HWND isn't
    # available until after webview.start() launches the event loop).
    if sys.platform == "win32":
        _ico = _bundle_path(os.path.join("assets", "bot_icon_new.ico"))
        if not os.path.isfile(_ico):
            _ico = _bundle_path("bot_icon_new.ico")  # root fallback
        _icon_thread = threading.Thread(
            target=_apply_window_icon_win32,
            args=(_ico,),
            daemon=True,
            name="WindowIconSetter",
        )
        _icon_thread.start()

    # Close button = graceful shutdown (stop bot, kill Flask, exit).
    # We also snapshot the window geometry here so the next launch
    # restores the same size/position.
    #
    # Alt+F4 protection: if the bot is running and the user has not yet
    # acknowledged the shutdown modal, we cancel the close and bounce
    # through the in-GUI modal first. Only when the modal has finished
    # its graceful sequence (and sets _state["confirmed_close"]=True) do
    # we let the window actually close.
    _state["confirmed_close"] = False

    def on_closing():
        # If the user already confirmed via the modal, let it through.
        if _state.get("confirmed_close"):
            readiness = _cleanup()
            if readiness.get("released") is not True:
                _state["confirmed_close"] = False
                return False
            try:
                _save_window_state(window)
            except Exception:
                pass
            if tray:
                try:
                    tray.stop()
                except Exception:
                    pass
            return True

        # Check whether the bot is actually running. If not, we can
        # close immediately — there's nothing to gracefully shut down.
        bot_running = False
        try:
            import api_server as _api

            if _api.bot and getattr(_api.bot, "_running", False):
                bot_running = True
        except Exception:
            pass

        if not bot_running:
            # A stopped bot may still have an active Cancel All proof worker.
            readiness = _cleanup()
            if readiness.get("released") is not True:
                return False
            try:
                _save_window_state(window)
            except Exception:
                pass
            if tray:
                try:
                    tray.stop()
                except Exception:
                    pass
            return True

        # Bot is running — route through the in-GUI shutdown modal.
        try:
            window.show()
            window.restore()
            window.evaluate_js(
                "window.showShutdownModal && window.showShutdownModal();"
            )
            print("\n  Alt+F4 intercepted — showing shutdown confirmation.", flush=True)
        except Exception as e:
            print(f"  [CLOSE] Could not show shutdown modal: {e}", flush=True)
            return False
        # Cancel this close event — the modal will set confirmed_close
        # and re-invoke the close when it finishes the graceful sequence.
        return False

    window.events.closing += on_closing
    # Expose the confirm flag to the JS side via the bridge.
    # The shutdown modal's "Shutdown App" button sets this before
    # re-triggering close, so a second on_closing() call is honoured.
    if bridge is not None:
        try:
            bridge._set_confirmed_close = lambda: _state.update(
                {"confirmed_close": True}
            )
        except Exception:
            pass

    # Store window reference for tray callbacks
    _state["window"] = window
    _state["tray"] = tray
    _state["notifier"] = notifier

    # Start PyWebView event loop (blocks until all windows closed)
    webview.start(
        debug=dev_mode,
        gui=_detect_gui_backend(),
        http_server=False,  # We run our own Flask server
    )

    # If we get here, all windows are closed
    print("\n  Desktop window closed.")
    print("  Stopping bot...", flush=True)
    # Some window backends can bypass on_closing(). Never take their window
    # disappearance as proof that a wallet mutation has drained.
    while _cleanup().get("released") is not True:
        time.sleep(1)
    print("  Shutdown complete. Goodbye!", flush=True)
    time.sleep(0.5)  # Brief pause so user can see the shutdown messages
    os._exit(0)  # Force exit - daemon threads (Flask, tray) won't block


def run_flask_mode():
    """Fallback: run as plain Flask server (like v3)."""
    reservation = None
    try:
        reservation = _reserve_owner_server_port()
        _start_owned_runtime_services()
    except BaseException:
        if reservation is not None:
            reservation.release()
        _cleanup()
        raise

    print(f"\n  {APP_NAME} v{APP_VERSION} - Flask Mode")
    print(f"  {'=' * 40}")
    print(f"  Open {_browser_bootstrap_url()} in your browser")
    print("  Press Ctrl+C to stop\n")
    if os.environ.pop(_RESTARTED_FROM_DIAGNOSTICS_ENV, "") == "1":
        # Restarted from the diagnostics page: its tab cannot sign in to the
        # new process, so open the new sign-in link for the operator.
        try:
            import webbrowser

            webbrowser.open(_browser_bootstrap_url())
        except Exception:
            pass

    # Register signal handlers — must call sys.exit() so Werkzeug's
    # serve_forever() loop actually terminates after cleanup.
    def _flask_shutdown(sig, _):
        _cleanup()
        sys.exit(0)

    try:
        signal.signal(signal.SIGINT, _flask_shutdown)
        signal.signal(signal.SIGTERM, _flask_shutdown)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _flask_shutdown)
        start_flask_server(reservation)
    finally:
        reservation.release()
        _cleanup()


def _reserve_diagnostics_server_port():
    """Atomically reserve a nearby port without claiming owner authority."""

    import read_only_diagnostics

    return read_only_diagnostics.reserve_loopback_port(
        FLASK_PORT, include_preferred=False
    )


def run_read_only_diagnostics_mode(
    reservation, *, ready_callback=None, lifetime_seconds=300, status_override=None
) -> None:
    """Serve diagnostics without constructing the bot or acquiring a lease."""

    import read_only_diagnostics

    serve_kwargs = {
        "reservation": reservation,
        "ready_callback": ready_callback,
        "lifetime_seconds": lifetime_seconds,
    }
    denial = _startup_diagnostics_status if status_override is None else status_override
    if denial is not None:
        serve_kwargs["startup_denial"] = denial
    serve_kwargs["restart_callback"] = _restart_catalyst_from_diagnostics
    serve_kwargs["fresh_profile_callback"] = _start_fresh_profile_from_diagnostics
    read_only_diagnostics.serve(**serve_kwargs)


_RESTARTED_FROM_DIAGNOSTICS_ENV = "CATALYST_RESTARTED_FROM_DIAGNOSTICS"


def _console(message: str) -> None:
    """Print a status line, ignoring a missing or broken console.

    A packaged windowed build relaunched as a detached process has no valid
    standard handles, so print() raises OSError (Errno 22). Status lines
    must never stop a restart or a fresh start.
    """

    try:
        from super_log import slog

        slog("STARTUP", message.strip())
    except Exception:
        # The structured log may not be initialised this early; the
        # console echo below is then the only record.
        pass
    try:
        print(message, flush=True)
    except (OSError, ValueError, AttributeError):
        # No usable console (detached windowed build): slog above has it.
        pass


def _process_command_line(pid: int) -> str:
    """Best-effort command line of a local process (empty when unknown)."""

    import subprocess

    try:
        if sys.platform == "win32":
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_Process -Filter "
                    f"'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return (result.stdout or "").strip()
        with open(f"/proc/{int(pid)}/cmdline", "rb") as handle:
            return handle.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except Exception:
        return ""


def _process_is_catalyst(pid: int) -> bool:
    command = _process_command_line(pid).lower()
    if not command:
        return False
    return "desktop_app" in command or "catalyst.exe" in command


def _terminate_process_tree(pid: int, timeout_seconds: float = 20.0) -> bool:
    """Stop a CATalyst process (and its workers); True once it has exited."""

    import subprocess

    from mutation_gate import pid_liveness

    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            import signal as _signal

            os.kill(int(pid), _signal.SIGTERM)
    except Exception:
        pass
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            import socket

            if pid_liveness(int(pid), socket.gethostname()) is False:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def _relaunch_command() -> list:
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    script = os.path.abspath(sys.argv[0]) if sys.argv else os.path.abspath(__file__)
    return [sys.executable, script, *sys.argv[1:]]


def _restart_catalyst_from_diagnostics() -> None:
    """Close a live CATalyst owner (if any) and relaunch this app.

    Runs only on the operator's explicit, token-authenticated request from
    the diagnostics page. It never touches offers or coins: the relaunched
    process goes through normal startup, whose proof-bound recovery settles
    anything the closed process left unconfirmed.
    """

    import subprocess

    import read_only_diagnostics

    try:
        lease = read_only_diagnostics.read_safety_status().get("lease") or {}
        owner_pid = lease.get("owner_pid")
        if (
            lease.get("active") is True
            and lease.get("owner_alive") is True
            and type(owner_pid) is int
            and owner_pid > 0
            and owner_pid != os.getpid()
            and _process_is_catalyst(owner_pid)
        ):
            _console(f"  Closing the running CATalyst (process {owner_pid})...")
            _terminate_process_tree(owner_pid)
        env = dict(os.environ)
        env[_RESTARTED_FROM_DIAGNOSTICS_ENV] = "1"
        kwargs = {
            "cwd": os.getcwd(),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            ) | getattr(subprocess, "DETACHED_PROCESS", 0)
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(_relaunch_command(), **kwargs)
        _console("  Restarting CATalyst...")
    except Exception as exc:
        _console(f"  CATalyst restart failed: {exc}")
        return
    # Give the HTTP response time to reach the page, then hand over.
    time.sleep(1.0)
    os._exit(0)


def _start_fresh_profile_from_diagnostics() -> None:
    """Relaunch CATalyst so it sets the current data folder aside first.

    Runs only on the operator's explicit, token-authenticated request, and
    only for startup failures the diagnostics server allows. This process
    cannot rename the folder itself while it still has files open in it, so
    the relaunched process waits for this one to exit, renames the folder to
    a dated backup (nothing is deleted) and then starts with a new profile.
    """

    import subprocess

    from read_only_diagnostics import _data_directory

    try:
        env = dict(os.environ)
        env[_RESTARTED_FROM_DIAGNOSTICS_ENV] = "1"
        env[_FRESH_PROFILE_FROM_PID_ENV] = str(os.getpid())
        env[_FRESH_PROFILE_DIR_ENV] = str(_data_directory())
        kwargs = {
            "cwd": os.getcwd(),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            ) | getattr(subprocess, "DETACHED_PROCESS", 0)
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(_relaunch_command(), **kwargs)
        _console("  Starting CATalyst with a fresh profile...")
    except Exception as exc:
        _console(f"  CATalyst fresh start failed: {exc}")
        return
    time.sleep(1.0)
    os._exit(0)


def run_read_only_diagnostics_desktop_mode(reservation) -> None:
    """Show read-only startup diagnostics in a native desktop window."""

    import webview

    ready = threading.Event()
    failures = []

    def serve_diagnostics():
        try:
            run_read_only_diagnostics_mode(
                reservation,
                ready_callback=ready.set,
                lifetime_seconds=None,
            )
        except Exception as exc:
            failures.append(exc)
            ready.set()

    server_thread = threading.Thread(
        target=serve_diagnostics,
        daemon=True,
        name="ReadOnlyDiagnostics",
    )
    server_thread.start()
    if not ready.wait(timeout=10):
        raise RuntimeError("read-only diagnostics server did not become ready")
    if failures:
        raise RuntimeError("read-only diagnostics server failed") from failures[0]

    webview.create_window(
        title=f"{APP_NAME} Startup Safety",
        url=f"http://{FLASK_HOST}:{int(reservation.port)}/",
        width=820,
        height=680,
        min_size=(640, 520),
        resizable=True,
        background_color="#0B0E14",
    )
    webview.start(gui=_detect_gui_backend(), http_server=False)


# ---------------------------------------------------------------------------
# Internal state & helpers
# ---------------------------------------------------------------------------
_state = {
    "window": None,
    "tray": None,
    "notifier": None,
}


def _detect_gui_backend():
    """Detect best PyWebView GUI backend for the current platform."""
    if sys.platform == "win32":
        return "edgechromium"  # Edge WebView2 - best on Windows
    elif sys.platform == "darwin":
        return None  # Default WebKit on macOS
    else:
        if importlib.util.find_spec("qtpy") is not None:
            return "qt"
        return None  # Default GTK WebKit on Linux when Qt is not bundled


def _start_system_tray(settle_seconds: float = 0.35):
    """Start the optional tray and avoid claiming success after fast failures."""
    try:
        from tray_manager import TrayManager

        tray = TrayManager(app_name=APP_NAME, app_version=APP_VERSION)
        tray_thread = threading.Thread(target=tray.run, daemon=True, name="SystemTray")
        tray_thread.start()
        if settle_seconds > 0:
            time.sleep(settle_seconds)
        if not getattr(tray, "is_running", False) and not tray_thread.is_alive():
            print("  System tray disabled (desktop tray unavailable).")
            return None, tray_thread
        print("  System tray icon active.")
        return tray, tray_thread
    except ImportError:
        print("  System tray disabled (pystray not installed).")
        return None, None
    except Exception as e:
        print(f"  System tray failed: {e}")
        return None, None


def _show_window(webview_module):
    """Show/focus the main window (called from tray)."""
    window = _state.get("window")
    if window:
        try:
            window.show()
            window.restore()
        except Exception:
            pass


def _quit_app(webview_module, tray):
    """Clean shutdown from tray quit action (fallback for non-graceful paths)."""
    if _cleanup().get("released") is not True:
        return
    try:
        # Destroy all webview windows
        for win in webview_module.windows:
            win.destroy()
    except Exception:
        pass
    if tray:
        tray.stop()
    # Force exit after brief cleanup window
    threading.Timer(2.0, lambda: os._exit(0)).start()


def _tray_graceful_quit(webview_module, tray):
    """Tray-initiated graceful quit.

    Shows the main window and triggers the in-GUI shutdown modal via the
    JS bridge.  If the window/bridge isn't available, falls back to the
    older hard _quit_app path.  This way tray Exit behaves exactly like
    clicking the X button in the custom titlebar — letting users cancel
    offers first if the bot is running.
    """
    window = _state.get("window")
    if not window:
        # No window — nothing to show, just quit.
        _quit_app(webview_module, tray)
        return

    try:
        # Bring the window up so the modal is visible.
        window.show()
        window.restore()
    except Exception:
        pass

    try:
        # Trigger the same shutdown modal the X button uses.
        window.evaluate_js("window.showShutdownModal && window.showShutdownModal();")
    except Exception as e:
        print(f"[TRAY] Graceful quit via JS bridge failed: {e}", flush=True)
        _quit_app(webview_module, tray)


def _cleanup():
    """Release wallet mutation ownership before a native hard exit."""
    try:
        from native_shutdown import native_close_readiness

        readiness = native_close_readiness()
    except Exception:
        return {"released": False, "reason": "native_close_preflight_unavailable"}
    if readiness.get("released") is not True:
        return readiness

    try:
        from database import log_event

        log_event("info", "app_shutdown", f"Desktop app v{APP_VERSION} shutting down")
    except Exception:
        pass
    return readiness


def _poll_tray_status(tray, interval: float = 3.0):
    """
    Phase 3: Background thread that polls /api/status every `interval` seconds
    and calls tray.update_tray_state() to keep the icon/tooltip/menu current.

    Maps bot running state → tray status:
        running=True, circuit_breaker=False  → "running"
        running=True, circuit_breaker=True   → "warning"
        running=False                        → "stopped"
        HTTP error / Flask not up            → keeps last known state
    """
    import urllib.request
    import json as _json

    last_status = "stopped"

    while True:
        try:
            req = urllib.request.Request(
                f"http://{FLASK_HOST}:{FLASK_PORT}/api/status",
                headers={
                    "Accept": "application/json",
                    "X-Bot-Local-Token": os.environ.get("BOT_LOCAL_WRITE_TOKEN", ""),
                },
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = _json.loads(resp.read().decode())

            running = bool(data.get("running", False))
            cb_tripped = bool(data.get("circuit_breaker_tripped", False))

            # Derive tray status
            if running and cb_tripped:
                new_status = "warning"
            elif running:
                new_status = "running"
            else:
                new_status = "stopped"

            # Active CAT name for tooltip (e.g. "MZ")
            cat_name = ""
            cat_info = data.get("current_cat") or {}
            cat_name = cat_info.get("ticker_id") or cat_info.get("name") or ""
            if not cat_name:
                # Fallback: check top-level fields some status endpoints return
                cat_name = data.get("cat_ticker") or data.get("cat_name") or ""

            if new_status != last_status or cat_name:
                tray.update_tray_state(new_status, cat_name=cat_name)
                last_status = new_status

        except Exception:
            pass  # Flask not ready or transient error — keep last state

        time.sleep(interval)


def _wire_notifications(notifier):
    """Bridge bot EventBus events to OS-level notifications.

    EventBus.subscribe() returns a Queue of {"type", "data", "ts"} messages
    for ALL event types — it is NOT a topic+callback subscription. The
    previous implementation passed ("fill", on_fill) to subscribe(), which
    raised TypeError and silently failed inside the try/except, leaving
    OS notifications completely unwired for the entire session.

    Here we subscribe once to get a queue, then spawn a daemon thread that
    reads messages and dispatches them to the notifier by event type. The
    thread is a daemon so it dies with the app; if EventBus is missing
    (tests, headless mode) the function returns quietly.
    """
    import threading as _threading

    try:
        import api_server
    except Exception:
        return

    bus = getattr(api_server, "events", None)
    if not bus or not hasattr(bus, "subscribe"):
        return

    try:
        q = bus.subscribe()
    except Exception as _sub_err:
        try:
            from super_log import slog as _slog

            _slog("DESKTOP", f"Notification subscribe failed: {_sub_err}", level="warn")
        except Exception:
            pass
        return

    def _dispatch():
        while True:
            try:
                msg = q.get()
            except Exception:
                return
            if not isinstance(msg, dict):
                continue
            ev_type = str(msg.get("type") or "")
            data = msg.get("data") or {}
            try:
                if ev_type == "fill":
                    side = str(data.get("side", "?"))
                    amount = (
                        data.get("amount")
                        or data.get("size_xch")
                        or data.get("size_cat")
                        or "?"
                    )
                    price = data.get("price", "?")
                    notifier.notify(
                        title="Offer Filled",
                        message=f"{side.upper()}: {amount} at {price}",
                        category="fill",
                    )
                elif ev_type in ("critical", "error"):
                    notifier.notify(
                        title="Bot Error",
                        message=str(
                            data.get("message") or data.get("msg") or "Unknown error"
                        ),
                        category="error",
                    )
                elif ev_type == "alert":
                    severity = str(data.get("severity", "info")).lower()
                    if severity in ("error", "warning", "critical"):
                        notifier.notify(
                            title=str(data.get("title") or "CATalyst alert"),
                            message=str(data.get("message") or ""),
                            category=severity,
                        )
            except Exception:
                # A misbehaving notifier must never kill the dispatcher —
                # swallow so other events keep flowing.
                continue

    t = _threading.Thread(target=_dispatch, name="catalyst-notifications", daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _run_coin_prep_worker_mode(worker_args):
    """Run the coin prep worker inside the packaged Catalyst executable."""
    old_argv = list(sys.argv)
    sys.argv = [old_argv[0] if old_argv else "Catalyst", *worker_args]
    os.environ.setdefault("_CATALYST_PRESERVE_PROCESS_ENV", "1")
    try:
        from coin_prep_worker import main as coin_prep_main

        try:
            result = coin_prep_main()
            return int(result or 0)
        except SystemExit as exc:
            if exc.code is None:
                return 0
            if isinstance(exc.code, int):
                return exc.code
            return 1
    finally:
        sys.argv = old_argv


def _retire_expired_dead_startup_lease() -> dict:
    """Retire a hard-killed predecessor after its bounded lease expires."""

    from database import (
        get_runtime_mutation_lease,
        retire_expired_dead_runtime_lease_at_startup,
    )
    from mutation_gate import pid_liveness

    lease = get_runtime_mutation_lease()
    if not bool(lease.get("active")):
        return {"retired": False, "reason": "lease_not_active", "lease": lease}
    try:
        prior_alive = pid_liveness(
            int(lease.get("owner_pid") or 0),
            str(lease.get("owner_host") or ""),
        )
    except Exception:
        prior_alive = None
    result = retire_expired_dead_runtime_lease_at_startup(
        expected_lease_version=int(lease.get("lease_version") or -1),
        prior_owner_liveness_proven_dead=prior_alive is False,
    )
    if result.get("reason") != "lease_not_expired" or prior_alive is not False:
        return result

    retained = result.get("lease")
    if not isinstance(retained, dict):
        return result
    expires_at = retained.get("expires_at")
    try:
        if type(expires_at) is not str or not expires_at.endswith("Z"):
            return result
        expiry = datetime.fromisoformat(f"{expires_at[:-1]}+00:00")
        canonical_expiry = (
            expiry.astimezone(timezone.utc)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
    except (TypeError, ValueError):
        return result
    if canonical_expiry != expires_at:
        return result
    remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
    bounded_wait = max(0.0, remaining) + _STARTUP_DEAD_LEASE_EXPIRY_GRACE_SECONDS
    if bounded_wait > _STARTUP_DEAD_LEASE_MAX_WAIT_SECONDS:
        return {
            "retired": False,
            "reason": "lease_expiry_outside_startup_wait",
            "lease": retained,
        }

    time.sleep(bounded_wait)
    refreshed = get_runtime_mutation_lease()
    authority_fields = (
        "lease_version",
        "owner_run_id",
        "owner_pid",
        "owner_host",
        "expires_at",
    )
    if not bool(refreshed.get("active")):
        return {"retired": False, "reason": "lease_not_active", "lease": refreshed}
    if any(refreshed.get(field) != retained.get(field) for field in authority_fields):
        return {
            "retired": False,
            "reason": "lease_authority_changed_during_wait",
            "lease": refreshed,
        }
    try:
        still_alive = pid_liveness(
            int(refreshed.get("owner_pid") or 0),
            str(refreshed.get("owner_host") or ""),
        )
    except Exception:
        still_alive = None
    return retire_expired_dead_runtime_lease_at_startup(
        expected_lease_version=int(refreshed.get("lease_version") or -1),
        prior_owner_liveness_proven_dead=still_alive is False,
    )


def _recover_startup_publication_claims(api_server, authorization: dict) -> dict:
    """Run the ordered publication recovery stages for the current blocker."""

    if (
        authorization.get("allowed") is False
        and authorization.get("failed_check") == "publication_claims"
        and authorization.get("reason_code") == "PUBLICATION_CLAIM_RECOVERY_REQUIRED"
    ):
        try:
            from database import recover_preprojection_publications_at_startup

            projection_recovery = recover_preprojection_publications_at_startup()
            if projection_recovery.get("recovered", 0) > 0:
                authorization = api_server.initialize_mutation_runtime()
        except Exception:
            pass
    if (
        authorization.get("allowed") is False
        and authorization.get("failed_check") == "publication_claims"
        and authorization.get("reason_code") == "PUBLICATION_CLAIM_RECOVERY_REQUIRED"
    ):
        try:
            from database import recover_undispatched_publication_claims_at_startup

            local_recovery = recover_undispatched_publication_claims_at_startup()
            if local_recovery.get("recovered", 0) > 0:
                authorization = api_server.initialize_mutation_runtime()
        except Exception:
            pass
    if (
        authorization.get("allowed") is False
        and authorization.get("failed_check") == "publication_claims"
        and authorization.get("reason_code") == "PUBLICATION_CLAIM_RECOVERY_REQUIRED"
    ):
        try:
            from dexie_manager import recover_expired_dexie_publications_at_startup

            recovery = recover_expired_dexie_publications_at_startup()
            if recovery.get("recovered", 0) > 0 and recovery.get("remaining") == 0:
                authorization = api_server.initialize_mutation_runtime()
        except Exception:
            pass
    if (
        authorization.get("allowed") is False
        and authorization.get("failed_check") == "publication_claims"
        and authorization.get("reason_code") == "PUBLICATION_CLAIM_RECOVERY_REQUIRED"
    ):
        try:
            from database import suppress_orphaned_dispatched_publications_at_startup

            suppression = suppress_orphaned_dispatched_publications_at_startup()
            if (
                suppression.get("suppressed", 0) > 0
                and suppression.get("remaining") == 0
            ):
                authorization = api_server.initialize_mutation_runtime()
        except Exception:
            pass
    return authorization


def _coin_prep_recovery_applies(reason_code) -> bool:
    """Coin-prep startup recovery settles every unreconciled wallet effect.

    Live 2026-11-20: a top-up prepared but never sent surfaced as
    WALLET_EFFECT_CRASH_UNRESOLVED_UNRECONCILED, which the old fixed list
    missed, so settlement could never finish. Recovery is observation-only.
    """
    if type(reason_code) is not str:
        return False
    return reason_code in {
        "COIN_PREP_EFFECT_UNKNOWN",
        "COIN_PREP_RECOVERY_REQUIRED",
    } or (
        reason_code.startswith("WALLET_EFFECT_")
        and reason_code.endswith("_UNRECONCILED")
    )


def _initialize_startup_ownership(*, initialize_storage: bool = True) -> dict:
    """Initialize storage, reconcile exact prep evidence, and acquire ownership."""

    if initialize_storage:
        from database import init_database

        init_database()
    try:
        _retire_expired_dead_startup_lease()
    except Exception:
        # A stale lease is retired only with exact expiry, version, owner, and
        # dead-process proof. Any uncertainty remains visible to the normal
        # fail-closed startup checks below.
        pass
    try:
        # Proof-only: clears a refresh-lineage hold whose named offers are
        # all exact again, which otherwise blocks startup forever.
        from database import try_resolve_refresh_lineage_blockers

        try_resolve_refresh_lineage_blockers()
    except Exception:
        pass
    import api_server

    authorization = api_server.initialize_mutation_runtime()
    if (
        authorization.get("allowed") is False
        and authorization.get("failed_check") == "unresolved_operations"
        and _coin_prep_recovery_applies(authorization.get("reason_code"))
    ):
        try:
            from coin_prep_worker import recover_coin_prep_operations_at_startup

            recover_coin_prep_operations_at_startup()
            # Recovery's return value summarizes its own observations; it is
            # not the durable startup authorization decision. Always refresh
            # that decision after a completed recovery attempt so a terminal
            # operation cannot leave the launcher displaying its stale,
            # pre-recovery blocker. Any remaining ambiguity still fails closed
            # in initialize_mutation_runtime().
            authorization = api_server.initialize_mutation_runtime()
        except Exception:
            # Recovery is fail-closed. The original authorization keeps the
            # app in diagnostics mode with its durable reason intact.
            pass
    authorization = _recover_startup_publication_claims(api_server, authorization)
    if (
        authorization.get("allowed") is False
        and authorization.get("failed_check") == "unresolved_operations"
        and authorization.get("reason_code") == "UNRESOLVED_OPERATIONS"
    ):
        try:
            from offer_manager import (
                recover_sage_bulk_cancel_peer_rejection_at_startup,
            )

            recovery = recover_sage_bulk_cancel_peer_rejection_at_startup()
            if recovery.get("recovered", 0) > 0:
                authorization = api_server.initialize_mutation_runtime()
                authorization = _recover_startup_publication_claims(
                    api_server, authorization
                )
        except Exception:
            # This path is proof-only: an exact Sage terminal rejection plus
            # unchanged unspent inputs and an absent pending transaction are
            # all required. Any ambiguity preserves the original blocker.
            pass
    if authorization.get("allowed") is False:
        try:
            # Proof-only: a claimed cancel whose offer Sage still reports
            # active with nothing pending never reached the wallet. The latch
            # label may still name an earlier blocker (live 2026-11-20 it
            # read COIN_PREP_RECOVERY_REQUIRED after coin prep had settled),
            # so this runs whenever the latch names a cancel, then releases
            # the latch through the database's journal proof gate.
            from legacy_startup_recovery import _resolve_cleared_startup_latch
            from offer_manager import recover_unsent_claimed_cancels_at_startup
            import database as _startup_database

            recovered = recover_unsent_claimed_cancels_at_startup()
            latch_now = _startup_database.get_runtime_safety_latch() or {}
            import json as _json

            latched_cancel = False
            for _op in _json.loads(
                latch_now.get("blocking_operation_ids_json") or "[]"
            ):
                if type(_op) is str and _op.startswith("cancel:"):
                    latched_cancel = True
                    try:
                        if _startup_database.resolve_cancel_superseded_by_terminal(
                            _op
                        ).get("resolved"):
                            recovered["recovered"] = recovered.get("recovered", 0) + 1
                    except Exception:
                        pass
                    # A cancel sent and then confirmed on chain while the bot
                    # was stopped (live 2026-11-24 00:55) has no other startup
                    # path. Same proof-only settlement the bot loop runs: it
                    # records the terminal proof and never sends anything.
                    try:
                        from offer_manager import OfferManager as _OM

                        _OM._settle_submitted_cancel(
                            _OM._canonical_cancel_intent(_op.removeprefix("cancel:")),
                            wait=False,
                        )
                    except Exception:
                        pass
            # A cancel settled by an earlier start (live 2026-11-23 07:27,
            # then a restart) is no longer recoverable here, yet the latch
            # still names it. The database re-proves every named blocker
            # from the journal, so try the release whenever one is a cancel.
            if recovered.get("recovered", 0) > 0 or latched_cancel:
                if _resolve_cleared_startup_latch(_startup_database):
                    authorization = api_server.initialize_mutation_runtime()
                    authorization = _recover_startup_publication_claims(
                        api_server, authorization
                    )
                elif recovered.get("recovered", 0) > 0:
                    authorization = api_server.initialize_mutation_runtime()
        except Exception:
            pass
    legacy_recovery_reasons = {
        "RESERVATION_RECONCILIATION_REQUIRED",
        "PUBLICATION_CLAIM_RECOVERY_REQUIRED",
        "UNRESOLVED_OPERATIONS",
        "TASK8_BINDING_CONFLICT",
        "REGISTRY_BLOCKED",
        # A proof pass whose transition the registry denied re-labels the
        # latch INVALID_LINEAGE. Re-running the same proof-only pass is safe:
        # every transition is still re-authorized against the registry.
        "INVALID_LINEAGE",
        # Same for a parent whose replacement was refused as not visible:
        # once that replacement has closed, the proof pass is authorized
        # (issue #316: 31 parents stayed latched across restarts).
        "REPLACEMENT_CHILD_NOT_VISIBLE",
    }
    if authorization.get("allowed") is False and (
        authorization.get("reason_code") in legacy_recovery_reasons
        or _latch_names_offer_reconciliation()
    ):
        for attempt in range(_LEGACY_STARTUP_RECOVERY_MAX_ATTEMPTS):
            recovery = None
            try:
                recovery = api_server.recover_legacy_startup_reservations()
                # The proof pass can clear a durable cancellation latch even
                # when it creates no new journal recovery row. Its count is
                # not the authority; recheck the gate before a zero-remaining
                # result ends this bounded retry loop.
                if isinstance(recovery, dict) and (
                    recovery.get("recovered", 0) > 0 or recovery.get("remaining") == 0
                ):
                    authorization = api_server.initialize_mutation_runtime()
                    authorization = _recover_startup_publication_claims(
                        api_server, authorization
                    )
            except Exception:
                # Legacy migration is proof-bound and fail-closed. A Sage
                # restart can make its read-only evidence briefly unavailable.
                pass
            if authorization.get("allowed") is True or (
                authorization.get("reason_code") not in legacy_recovery_reasons
                and not _latch_names_offer_reconciliation()
            ):
                break
            remaining = (
                recovery.get("remaining") if isinstance(recovery, dict) else None
            )
            if remaining == 0:
                break
            if attempt + 1 < _LEGACY_STARTUP_RECOVERY_MAX_ATTEMPTS:
                time.sleep(_LEGACY_STARTUP_RECOVERY_RETRY_DELAY_SECONDS)
    if (
        authorization.get("allowed") is False
        and authorization.get("reason_code") == "LEASE_OWNED_BY_OTHER"
    ):
        # The dead predecessor's expired lease is retired only once the
        # safety latch is resolved. When this startup's own recovery just
        # resolved that latch, retire the lease now (same exact dead-owner
        # and expiry proof) instead of requiring a second restart.
        try:
            retired = _retire_expired_dead_startup_lease()
            if (
                isinstance(retired, dict)
                and retired.get("retired") is not True
                and retired.get("reason") == "safety_latch_not_resolved"
                and _startup_lease_owner_proven_dead()
            ):
                # A hard-killed predecessor can leave both a submitted cancel
                # and its lease: the lease retires only after the latch
                # resolves, while the proof pass that resolves it was skipped
                # because the lease was the reported blocker. Run the same
                # proof-only pass (owner proven dead), then retire.
                api_server.recover_legacy_startup_reservations()
                retired = _retire_expired_dead_startup_lease()
            if isinstance(retired, dict) and retired.get("retired") is True:
                authorization = api_server.initialize_mutation_runtime()
                authorization = _recover_startup_publication_claims(
                    api_server, authorization
                )
        except Exception:
            pass
    return authorization


def _latch_names_offer_reconciliation() -> bool:
    """True when the tripped safety latch names a ``reconcile:`` blocker.

    An offer reconciliation that returned UNKNOWN (for example a fill checked
    while Sage was briefly unsynced) trips the latch with the proof's own
    reason code, such as FILL_PROOF_INCOMPLETE. That code is not in the fixed
    recovery list, so startup never re-ran the proof and stayed in startup
    settlement indefinitely (live 2026-11-30 22:16).
    """

    try:
        import json as _json

        from database import get_runtime_safety_latch

        latch = get_runtime_safety_latch() or {}
        if latch.get("state") != "tripped":
            return False
        operation_ids = _json.loads(latch.get("blocking_operation_ids_json") or "[]")
    except Exception:
        return False
    return isinstance(operation_ids, list) and any(
        isinstance(op, str) and op.startswith("reconcile:") for op in operation_ids
    )


def _startup_lease_owner_proven_dead() -> bool:
    """True only when the durable lease owner process is proven gone."""

    try:
        from database import get_runtime_mutation_lease
        from mutation_gate import pid_liveness

        lease = get_runtime_mutation_lease()
        owner_pid = int(lease.get("owner_pid") or 0)
        if not bool(lease.get("active")) or owner_pid <= 0 or owner_pid == os.getpid():
            return False
        return pid_liveness(owner_pid, str(lease.get("owner_host") or "")) is False
    except Exception:
        return False


def _lease_is_inactive_or_owner_dead() -> bool:
    try:
        from database import get_runtime_mutation_lease

        if not bool(get_runtime_mutation_lease().get("active")):
            return True
    except Exception:
        return False
    return _startup_lease_owner_proven_dead()


def _startup_can_settle_in_app(authorization) -> bool:
    """True when the app may open and settle the blocker in the background.

    Only a live second CATalyst, a damaged database and a wallet identity
    mismatch keep the app closed. Everything else (unconfirmed wallet
    actions, reconciliation, a dead predecessor's lease) is opened with the
    mutation gate still closed: nothing can trade until the same proof-bound
    startup recovery succeeds.
    """

    if not isinstance(authorization, dict) or authorization.get("allowed") is True:
        return False
    reason = str(authorization.get("reason_code") or "")
    check = str(authorization.get("failed_check") or "")
    if (
        reason in _STARTUP_SETTLEMENT_UNSETTLEABLE_REASONS
        or check in _STARTUP_SETTLEMENT_UNSETTLEABLE_CHECKS
    ):
        return False
    if check == "lease" or reason in {"LEASE_OWNED_BY_OTHER", "LEASE_EXPIRED"}:
        return _lease_is_inactive_or_owner_dead()
    return True


def _startup_settlement_worker() -> None:
    """Retry proof-only startup recovery until this process owns the gate."""

    import api_server

    global _startup_settlement_authorization
    while True:
        time.sleep(_STARTUP_SETTLEMENT_RETRY_SECONDS)
        try:
            authorization = _initialize_startup_ownership(initialize_storage=False)
        except Exception as exc:
            import traceback

            try:
                from super_log import slog

                slog(
                    "SAFETY",
                    "Startup settlement attempt raised; retrying",
                    {
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc()[-4000:],
                    },
                    level="warn",
                )
            except Exception:
                pass
            authorization = {
                "allowed": False,
                "reason_code": "DURABLE_STATE_UNAVAILABLE",
                "failed_check": "startup_recovery",
            }
        if authorization.get("allowed") is True:
            _startup_settlement_authorization = None
            try:
                if getattr(api_server, "bot", None) is None:
                    api_server.create_bot()
            except Exception:
                api_server.update_startup_settlement(
                    {"reason_code": "STARTUP_INITIALIZATION_FAILED"}
                )
                continue
            api_server.complete_startup_settlement(authorization)
            api_server._start_owned_runtime_services(authorization)
            return
        api_server.update_startup_settlement(authorization)


def _start_startup_settlement_worker() -> threading.Thread:
    worker = threading.Thread(
        target=_startup_settlement_worker,
        name="StartupSettlement",
        daemon=True,
    )
    worker.start()
    return worker


def _authorize_desktop_startup() -> bool:
    """Serialize durable inspection through schema and lease acquisition."""

    global _startup_diagnostics_status, _startup_settlement_authorization
    _startup_diagnostics_status = None
    _startup_settlement_authorization = None

    from read_only_diagnostics import (
        acquire_startup_arbiter,
        preflight_requires_diagnostics,
    )

    arbiter = acquire_startup_arbiter()
    if not arbiter.acquired:
        return False
    try:
        if preflight_requires_diagnostics():
            return False
        if not _acquire_instance_lock():
            return False
        try:
            from database import attempt_db_recovery

            recovery = attempt_db_recovery()
        except Exception:
            recovery = None
        if not isinstance(recovery, dict) or recovery.get("action") != "ok":
            _startup_diagnostics_status = _diagnostics_status_from_authorization(
                {
                    "allowed": False,
                    "reason_code": "DATABASE_RECOVERY_REQUIRED",
                    "failed_check": "database_integrity",
                    "blocker_counts": {},
                }
            )
            return False
        authorization = _initialize_startup_ownership()
        if authorization.get("allowed") is True:
            return True
        try:
            import api_server

            if api_server.activate_wallet_setup_bootstrap(authorization):
                return True
        except Exception:
            pass
        if _startup_can_settle_in_app(authorization):
            _startup_settlement_authorization = dict(authorization)
            return True
        _startup_diagnostics_status = _diagnostics_status_from_authorization(
            authorization
        )
        return False
    except Exception as exc:
        _record_startup_exception(exc)
        reason_code = "STARTUP_INITIALIZATION_FAILED"
        try:
            from database import UnsupportedSchemaError

            if isinstance(exc, UnsupportedSchemaError):
                reason_code = "DATABASE_SCHEMA_UNSUPPORTED"
        except Exception:
            # database itself failed to import: keep the generic reason.
            pass
        _startup_diagnostics_status = _diagnostics_status_from_authorization(
            {
                "allowed": False,
                "reason_code": reason_code,
                "failed_check": "startup_initialization",
                "blocker_counts": {},
            }
        )
        return False
    finally:
        arbiter.release()


def _record_startup_exception(exc: BaseException) -> None:
    """Write a startup failure's traceback to crash.log; never raises.

    The diagnostics page only shows a bounded reason code, so this file is
    where the operator (or a bug report) finds what actually went wrong.
    """

    import traceback

    try:
        from user_paths import crash_log_file

        with open(crash_log_file(), "w", encoding="utf-8", errors="replace") as f:
            f.write("CATalyst - Startup Failure Report\n")
            f.write("=" * 50 + "\n")
            f.write(f"Time:    {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"Version: {APP_VERSION}\n")
            f.write(f"Error:   {type(exc).__name__}: {exc}\n\n")
            f.write(
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            )
    except Exception:
        # Reporting must never block the safety page; slog below may still work.
        pass
    try:
        from super_log import slog

        slog(
            "SAFETY",
            "Startup initialization failed",
            {"error": f"{type(exc).__name__}: {exc}"},
            level="error",
        )
    except Exception:
        # Logging is best effort here; crash.log above is the main record.
        pass


_FRESH_PROFILE_FROM_PID_ENV = "CATALYST_FRESH_PROFILE_FROM_PID"
_FRESH_PROFILE_DIR_ENV = "CATALYST_FRESH_PROFILE_DIR"


def _fresh_profile_backup_path(data_dir: str) -> str:
    """First unused '<data dir>-backup-YYYYMMDD-HHMMSS[-N]' sibling path."""

    base = f"{os.path.normpath(data_dir)}-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    candidate = base
    suffix = 2
    while os.path.exists(candidate):
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _set_aside_profile_for_fresh_start(
    data_dir: str, old_pid: int, timeout_seconds: float = 60.0
) -> str | None:
    """Wait for the old process, then rename its data folder to a backup.

    Nothing is deleted. Returns the backup path, or None when the folder
    could not be moved (normal startup then shows the safety page again).
    """

    import socket

    from mutation_gate import pid_liveness

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if pid_liveness(int(old_pid), socket.gethostname()) is False:
                break
        except Exception:
            break
        time.sleep(0.25)
    if not os.path.isdir(data_dir):
        return None
    import pathlib

    from read_only_diagnostics import acquire_startup_arbiter, read_safety_status

    # Hold the same startup arbiter every CATalyst takes before it opens
    # its data, so no other copy can start using the folder mid-rename.
    arbiter = acquire_startup_arbiter(
        data_dir=data_dir,
        wait_seconds=max(0.0, deadline - time.monotonic()),
    )
    if not arbiter.acquired:
        return None
    try:
        database = pathlib.Path(data_dir) / "bot.db"
        if database.exists():
            lease = read_safety_status(database).get("lease") or {}
            if lease.get("active") is True and lease.get("owner_alive") is True:
                # Another CATalyst owns this folder now; leave it alone.
                return None
        while True:
            backup = _fresh_profile_backup_path(data_dir)
            try:
                os.rename(data_dir, backup)
                return backup
            except OSError:
                # Windows keeps a folder locked for a moment after its last
                # handle closes (antivirus, search indexer). Retry until the
                # deadline, then give up without touching anything.
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.5)
    finally:
        arbiter.release()


def _consume_fresh_profile_request() -> None:
    """Honour a 'Start fresh' handoff from the diagnostics page, once."""

    old_pid = os.environ.pop(_FRESH_PROFILE_FROM_PID_ENV, "")
    data_dir = os.environ.pop(_FRESH_PROFILE_DIR_ENV, "")
    if not old_pid or not data_dir:
        return
    try:
        pid = int(old_pid)
    except ValueError:
        return
    from read_only_diagnostics import _data_directory

    # Only ever move the folder this process would itself open.
    expected = os.path.normcase(os.path.normpath(str(_data_directory())))
    if os.path.normcase(os.path.normpath(data_dir)) != expected:
        return
    backup = _set_aside_profile_for_fresh_start(data_dir, pid)
    if backup:
        _console(f"  Previous profile kept at: {backup}")


def _diagnostics_status_from_authorization(authorization) -> dict:
    """Keep only bounded, non-secret fields from a failed startup decision."""

    reason = str(authorization.get("reason_code") or "")
    if not (reason.isascii() and reason.isupper() and len(reason) <= 64):
        reason = "STARTUP_AUTHORIZATION_FAILED"
    failed_check = str(authorization.get("failed_check") or "")
    if not (
        failed_check.isascii()
        and len(failed_check) <= 64
        and failed_check.replace("_", "").isalnum()
    ):
        failed_check = "startup_authorization"
    allowed_count_names = {
        "operations",
        "prepared_creations",
        "submitted_cancels",
        "contradictory_history",
        "reservations",
        "publication_claims",
    }
    counts = {}
    supplied_counts = authorization.get("blocker_counts")
    if isinstance(supplied_counts, dict):
        for name in allowed_count_names:
            value = supplied_counts.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                counts[name] = min(value, 1_000_000)
    return {
        "allowed": False,
        "reason_code": reason,
        "source": failed_check,
        "recovery": {
            "failed_check": failed_check,
            "blocker_counts": counts,
        },
    }


def main(argv=None):
    """Desktop app entry point for both .py and .pyw launchers."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--coin-prep-worker" in raw_argv:
        worker_flag_index = raw_argv.index("--coin-prep-worker")
        worker_args = raw_argv[:worker_flag_index] + raw_argv[worker_flag_index + 1 :]
        return _run_coin_prep_worker_mode(worker_args)

    # Set Windows AUMID as early as possible — must happen before any window
    # creation so that the taskbar and notifications use the user-facing
    # CATalyst identity regardless of how the process was launched.
    _set_windows_app_user_model_id()

    parser = argparse.ArgumentParser(description=f"{APP_NAME} v{APP_VERSION}")
    parser.add_argument(
        "--dev",
        action="store_true",
        help="Enable dev mode (browser accessible + debug)",
    )
    parser.add_argument(
        "--flask", action="store_true", help="Flask-only mode (no desktop window)"
    )
    parser.add_argument(
        "--show-console",
        action="store_true",
        help="Keep the Windows console visible in desktop mode",
    )
    args = parser.parse_args(argv)

    if not args.flask and not args.dev and not args.show_console:
        if _respawn_under_pythonw():
            return 0

    # A 'Start fresh' request from the diagnostics page moves the old data
    # folder aside before anything opens files in it.
    _consume_fresh_profile_request()

    # Durable ownership outranks port and file-lock heuristics. This
    # stdlib-only preflight cannot create/migrate SQLite or import user_paths.
    if not _authorize_desktop_startup():
        _release_instance_lock()
        if _focus_existing_catalyst_window():
            return 0
        diagnostics_reservation = _reserve_diagnostics_server_port()
        if args.flask or sys.platform != "win32":
            run_read_only_diagnostics_mode(
                diagnostics_reservation,
                ready_callback=lambda: _open_existing_instance_in_browser(
                    diagnostics_reservation.port
                ),
            )
        else:
            run_read_only_diagnostics_desktop_mode(diagnostics_reservation)
        return 0

    # Cross-process singleton: only ONE desktop_app may run at a time.
    # Without this, a second double-click within the 1-2s Python startup
    # window slips past the port check, both instances start their own
    # Flask/AppBridge/coin-prep workers, and the workers race the same
    # wallet coins → MEMPOOL_CONFLICT cascade in Sage.
    _enable_pythonw_startup_log()

    # Kill-on-close Job Object: ensures default child processes (coin-prep
    # workers, helper commands, etc.) die when this parent dies, even on
    # Task Manager force-kill. External apps can opt into breakaway.
    _attach_to_kill_on_close_job()

    if not args.flask and not args.dev and not args.show_console:
        _hide_windows_console()

    try:
        if args.flask:
            run_flask_mode()
        else:
            run_desktop_mode(dev_mode=args.dev)
        return 0
    except Exception as e:
        _cleanup()
        # Log crash to file so we can diagnose even if console is hidden.
        # The crash log lives under the user data directory so it's
        # writable regardless of install location.
        import traceback

        try:
            from user_paths import crash_log_file

            crash_log = crash_log_file()
        except Exception:
            crash_log = os.path.join(APP_DIR, "crash.log")

        # Capture the full traceback as a string so we can include it
        # in the crash dialog as well as the file.
        tb_str = traceback.format_exc()

        # Write the crash log — UTF-8 encoded with ASCII-safe fallbacks
        # so the handler itself never crashes on cp1252 Windows locales.
        try:
            with open(crash_log, "w", encoding="utf-8", errors="replace") as f:
                f.write("CATalyst V4 - Crash Report\n")
                f.write("=" * 50 + "\n")
                f.write(f"Time:    {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Version: {APP_VERSION}\n")
                f.write(f"Python:  {sys.version}\n")
                f.write(f"Platform: {sys.platform}\n")
                f.write(f"Install: {APP_DIR}\n")
                try:
                    from user_paths import data_dir as _dd

                    f.write(f"Data:    {_dd()}\n")
                except Exception:
                    pass
                f.write("\n")
                f.write(f"Error: {e}\n\n")
                f.write("Traceback:\n")
                f.write(tb_str)
        except Exception as write_err:
            # Last-ditch: if we can't write the log file, at least print
            # the traceback to stderr so `--show-console` users see it.
            print(
                f"[CRASH] Could not write crash log to {crash_log}: {write_err}",
                file=sys.stderr,
                flush=True,
            )
            print(tb_str, file=sys.stderr, flush=True)

        # Build a user-friendly message for the fatal dialog. Include
        # the actual error text (not just the filename) so the user can
        # read what went wrong without hunting for the log file.
        short_err = str(e)[:300]
        fatal_msg = (
            f"The app crashed on startup.\n\n"
            f"Error: {short_err}\n\n"
            f"A full crash report has been saved to:\n{crash_log}\n\n"
            f"If this keeps happening, please send the crash.log file to "
            f"support so we can diagnose the issue."
        )

        if _CONSOLE_HIDDEN:
            _show_fatal_error_dialog(fatal_msg)
        else:
            print(f"\n  CRASH: {e}")
            print(f"  {tb_str}")
            print(f"  Details saved to: {crash_log}")
            try:
                input("\n  Press Enter to close...")
            except (EOFError, KeyboardInterrupt):
                pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
