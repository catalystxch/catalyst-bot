"""Minimal, side-effect-free mutation diagnostics server.

This module intentionally uses only the Python standard library.  It must be
safe to import before CATalyst's configuration, logging, path migration, or
database initialization modules when another process owns the mutation lease.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote


_SOCKET_TYPE = socket.socket
_DEAD_OWNER_STARTUP_WAIT_SECONDS = 31.0


def _authority_sql_sha256(value: Any) -> str | None:
    if type(value) is not str:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _authority_sql_is_canonical_json(value: Any) -> int:
    if type(value) is not str or len(value) > 262_144:
        return 0
    try:
        decoded = json.loads(value)
        canonical = json.dumps(
            decoded,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return 0
    return int(value == canonical)


def _sqlite_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
    """Open SQLite with the deterministic authority helpers installed."""

    conn = sqlite3.connect(*args, **kwargs)
    try:
        conn.create_function(
            "catalyst_sha256", 1, _authority_sql_sha256, deterministic=True
        )
        conn.create_function(
            "catalyst_is_canonical_json",
            1,
            _authority_sql_is_canonical_json,
            deterministic=True,
        )
    except BaseException:
        conn.close()
        raise
    return conn


def _close_socket_handle(handle) -> tuple[bool, BaseException | None]:
    """Close one socket even when an override raises before releasing it."""

    close_error = None
    try:
        handle.close()
    except BaseException as exc:
        close_error = exc

    if isinstance(handle, _SOCKET_TYPE):
        try:
            _SOCKET_TYPE.close(handle)
        except BaseException:
            return False, close_error
        try:
            return handle.fileno() == -1, close_error
        except BaseException:
            return False, close_error

    if close_error is not None:
        try:
            handle.close()
        except BaseException:
            return False, close_error
    return True, close_error


def _data_directory() -> Path:
    override = os.environ.get("CMM_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().absolute()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "Catalyst"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Catalyst"
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    return (
        Path(base).expanduser() if base else Path.home() / ".local" / "share"
    ) / "Catalyst"


def database_path() -> Path:
    return _data_directory() / "bot.db"


def _normalized_loopback_port(value: int | str) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 5000
    return port if 1 <= port <= 65535 else 5000


def _candidate_loopback_ports(
    preferred_port: int | str,
    *,
    include_preferred: bool,
    search_limit: int,
):
    preferred = _normalized_loopback_port(preferred_port)
    limit = max(0, min(65534, int(search_limit)))
    if include_preferred:
        yield preferred
    for offset in range(1, limit + 1):
        upper = preferred + offset
        lower = preferred - offset
        if upper <= 65535:
            yield upper
        if lower >= 1:
            yield lower


class LoopbackPortReservation:
    """Own one bound/listening loopback socket until its server takes over."""

    def __init__(self, handle):
        self._handle = handle
        self.port = int(handle.getsockname()[1])
        self._listening = False
        self._release_lock = threading.Lock()

    def fileno(self) -> int:
        handle = self._handle
        if handle is None:
            raise RuntimeError("loopback port reservation is released")
        return int(handle.fileno())

    def release(self) -> bool:
        with self._release_lock:
            handle = self._handle
            if handle is None:
                return False
            closed, close_error = _close_socket_handle(handle)
            if closed:
                self._handle = None
                self._listening = False
            if close_error is not None and not isinstance(close_error, Exception):
                raise close_error
            return closed

    def listen(self) -> None:
        handle = self._handle
        if handle is None:
            raise RuntimeError("loopback port reservation is released")
        if not self._listening:
            handle.listen(socket.SOMAXCONN)
            self._listening = True

    def into_http_server(self, handler):
        """Transfer this exact listening socket to a stdlib HTTP server."""

        handle = self._handle
        if handle is None:
            raise RuntimeError("loopback port reservation is released")
        try:
            server = ThreadingHTTPServer(
                ("127.0.0.1", self.port), handler, bind_and_activate=False
            )
        except BaseException:
            self.release()
            raise
        try:
            server.socket.close()
            self.listen()
            self._handle = None
            server.socket = handle
            server.server_address = handle.getsockname()
            server.server_name = "localhost"
            server.server_port = self.port
            return server
        except BaseException:
            try:
                server.server_close()
            except BaseException:
                pass
            self.release()
            raise


def reserve_loopback_port(
    preferred_port: int | str,
    *,
    include_preferred: bool = True,
    search_limit: int = 50,
) -> LoopbackPortReservation:
    """Atomically reserve a bounded preferred/upper/lower loopback port."""

    for candidate in _candidate_loopback_ports(
        preferred_port,
        include_preferred=bool(include_preferred),
        search_limit=search_limit,
    ):
        handle = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                handle.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            if hasattr(handle, "set_inheritable"):
                handle.set_inheritable(False)
            handle.bind(("127.0.0.1", candidate))
            return LoopbackPortReservation(handle)
        except OSError:
            closed, close_error = _close_socket_handle(handle)
            if close_error is not None and not isinstance(close_error, Exception):
                raise close_error
            if not closed:
                raise RuntimeError("loopback socket cleanup failed") from close_error
        except BaseException:
            _close_socket_handle(handle)
            raise
    raise RuntimeError("no loopback server port is available")


def _canonical_data_directory(data_dir: str | os.PathLike[str] | None = None) -> str:
    """Return one stable identity for aliases of the same CATalyst data path."""

    candidate = Path(data_dir) if data_dir is not None else _data_directory()
    resolved = candidate.expanduser().resolve(strict=False)
    canonical = os.path.normcase(os.path.normpath(str(resolved)))
    return canonical.casefold() if os.name == "nt" else canonical


def _startup_lock_path(data_dir: str | os.PathLike[str] | None = None) -> Path:
    identity = _canonical_data_directory(data_dir)
    digest = hashlib.sha256(
        identity.encode("utf-8", errors="surrogatepass")
    ).hexdigest()
    return Path(tempfile.gettempdir()) / "catalyst-startup-arbiters" / f"{digest}.lock"


def _open_startup_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        return handle
    except Exception:
        handle.close()
        raise


class StartupArbiter:
    """An OS-released startup lock keyed outside the shared data directory."""

    def __init__(self, *, lock_path: Path, handle=None, reason: str = ""):
        self.lock_path = lock_path
        self._handle = handle
        self.acquired = handle is not None
        self.reason = reason

    def release(self) -> bool:
        handle = self._handle
        if handle is None:
            return False
        self._handle = None
        was_acquired = self.acquired
        self.acquired = False
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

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
        return was_acquired

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self.release()


def acquire_startup_arbiter(
    *,
    data_dir: str | os.PathLike[str] | None = None,
    wait_seconds: float = 60.0,
) -> StartupArbiter:
    """Acquire the startup arbiter, failing closed on every lock error."""

    try:
        timeout = max(0.0, float(wait_seconds))
        lock_path = _startup_lock_path(data_dir)
        handle = _open_startup_lock(lock_path)
    except Exception:
        return StartupArbiter(
            lock_path=locals().get("lock_path", Path()),
            reason="startup_arbiter_unavailable",
        )

    deadline = time.monotonic() + timeout
    while True:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return StartupArbiter(lock_path=lock_path, handle=handle)
        except (OSError, IOError):
            if time.monotonic() >= deadline:
                try:
                    handle.close()
                except Exception:
                    pass
                return StartupArbiter(
                    lock_path=lock_path, reason="startup_arbiter_busy"
                )
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        except Exception:
            try:
                handle.close()
            except Exception:
                pass
            return StartupArbiter(
                lock_path=lock_path, reason="startup_arbiter_unavailable"
            )


def _file_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (int(stat.st_ino), int(stat.st_size), stat.st_mtime_ns, stat.st_ctime_ns)


def _copy_consistent_sqlite_snapshot(target: Path, directory: Path) -> Path:
    """Copy DB/WAL/SHM only when their source identities remain unchanged."""

    sources = [target, Path(f"{target}-wal"), Path(f"{target}-shm")]
    before = tuple(_file_identity(source) for source in sources)
    if before[0] is None:
        raise FileNotFoundError(target)
    snapshot = directory / "bot.db"
    shutil.copyfile(target, snapshot)
    for source, identity in zip(sources[1:], before[1:]):
        if identity is not None:
            shutil.copyfile(
                source, Path(f"{snapshot}{source.name[len(target.name) :]}")
            )
    after = tuple(_file_identity(source) for source in sources)
    if after != before:
        raise RuntimeError(
            "SQLite source changed while diagnostics snapshot was copied"
        )
    return snapshot


def _pid_liveness(pid: int, owner_host: str) -> bool | None:
    try:
        safe_pid = int(pid)
        safe_host = str(owner_host).strip().casefold()
    except (TypeError, ValueError):
        return None
    if safe_pid <= 0 or not safe_host:
        return None
    from local_host_identity import is_local_host

    if not is_local_host(safe_host):
        return None
    if safe_pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            process = ctypes.windll.kernel32.OpenProcess(
                0x1000 | 0x00100000, False, safe_pid
            )
            if not process:
                error = ctypes.windll.kernel32.GetLastError()
                return False if error == 87 else None
            try:
                exit_code = wintypes.DWORD()
                if not ctypes.windll.kernel32.GetExitCodeProcess(
                    process, ctypes.byref(exit_code)
                ):
                    return None
                return exit_code.value == 259
            finally:
                ctypes.windll.kernel32.CloseHandle(process)
        except Exception:
            return None
    try:
        os.kill(safe_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def preflight_requires_diagnostics(path: Path | None = None) -> bool:
    """Fail closed on an active owner unless expired local death is proven."""

    target = Path(path) if path is not None else database_path()
    if not target.is_file():
        return False
    snapshot_dir = None
    conn = None
    try:
        snapshot_dir = tempfile.TemporaryDirectory(prefix="catalyst-preflight-")
        snapshot = _copy_consistent_sqlite_snapshot(target, Path(snapshot_dir.name))
        uri = f"file:{quote(str(snapshot.absolute()).replace(os.sep, '/'), safe='/:')}?mode=ro"
        conn = _sqlite_connect(uri, uri=True, timeout=1, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        try:
            row = conn.execute(
                "SELECT active,owner_pid,owner_host,expires_at "
                "FROM runtime_mutation_lease WHERE singleton_id=1"
            ).fetchone()
        except sqlite3.OperationalError:
            tables = {
                str(item[0])
                for item in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            stability_tables = {
                "runtime_mutation_lease",
                "runtime_safety_latch",
                "runtime_worker_delegations",
                "offer_intents",
                "offer_operation_journal",
                "publication_outbox",
            }
            # A valid DB with none of Task 3's tables is an upgrade candidate,
            # not a foreign owner. Partial stability state fails closed.
            return bool(tables & stability_tables)
        if row is None:
            return True
        if not bool(row["active"]):
            return False
        expiry = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry.utcoffset() is None:
            return True
        remaining = (
            expiry.astimezone(timezone.utc) - datetime.now(timezone.utc)
        ).total_seconds()
        owner_dead = _pid_liveness(row["owner_pid"], row["owner_host"]) is False
        # A proven-dead owner is not "another CATalyst running": let normal
        # startup open the app, where the lease check keeps mutations blocked
        # until the dead lease expires and is retired by exact proof.
        return not owner_dead
    except Exception:
        return True
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if snapshot_dir is not None:
            try:
                snapshot_dir.cleanup()
            except Exception:
                pass


def _bounded_text(value: Any, maximum: int = 128) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:maximum]


def _unavailable_status() -> dict[str, Any]:
    return {
        "allowed": False,
        "reason_code": "DURABLE_STATE_UNAVAILABLE",
        "source": "durable_read",
        "latch_generation": 0,
        "blocking_operation_ids": [],
        "blocking_operation_count": 0,
        "lease": {
            "active": False,
            "version": 0,
            "expires_at": None,
            "owner_run_id": None,
            "owner_pid": None,
            "owned_by_this_run": False,
        },
    }


def read_safety_status(path: Path | None = None) -> dict[str, Any]:
    """Read one existing SQLite snapshot without creating or changing files."""

    target = Path(path) if path is not None else database_path()
    if not target.is_file():
        return _unavailable_status()
    snapshot_dir = None
    conn = None
    try:
        # Opening a WAL database in-place, even with mode=ro/query_only, may
        # create its -shm file. Copy the existing DB/WAL snapshot to an OS temp
        # directory so diagnostics never changes the shared data directory.
        snapshot_dir = tempfile.TemporaryDirectory(prefix="catalyst-diagnostics-")
        snapshot = _copy_consistent_sqlite_snapshot(target, Path(snapshot_dir.name))
        uri = f"file:{quote(str(snapshot.absolute()).replace(os.sep, '/'), safe='/:')}?mode=ro"
        conn = _sqlite_connect(uri, uri=True, timeout=1, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        latch = conn.execute(
            "SELECT generation,state,reason_code,blocking_operation_ids_json "
            "FROM runtime_safety_latch WHERE singleton_id=1"
        ).fetchone()
        lease = conn.execute(
            "SELECT lease_version,active,owner_run_id,owner_pid,owner_host,"
            "expires_at FROM runtime_mutation_lease WHERE singleton_id=1"
        ).fetchone()
        blockers = conn.execute(
            """
            SELECT journal.operation_id
            FROM offer_operation_journal AS journal
            JOIN (
                SELECT operation_id, MAX(sequence) AS latest_sequence
                FROM offer_operation_journal GROUP BY operation_id
            ) AS latest ON latest.operation_id=journal.operation_id
              AND latest.latest_sequence=journal.sequence
            WHERE journal.blocks_mutation=1 ORDER BY journal.sequence LIMIT 33
            """
        ).fetchall()
        if latch is None or lease is None:
            raise sqlite3.DatabaseError("required stability singleton missing")
        conn.rollback()
        blocker_ids = [_bounded_text(row["operation_id"]) for row in blockers]
        blocker_ids = [item for item in blocker_ids if item][:32]
        state = str(latch["state"] or "")
        lease_active = bool(lease["active"])
        owner_alive = None
        if lease_active and lease["owner_pid"]:
            try:
                owner_alive = _pid_liveness(
                    int(lease["owner_pid"]), str(lease["owner_host"] or "")
                )
            except Exception:
                owner_alive = None
        if state == "tripped":
            raw_reason = str(latch["reason_code"] or "")
            reason = (
                raw_reason
                if raw_reason.isascii()
                and raw_reason.isupper()
                and len(raw_reason) <= 64
                else "SAFETY_LATCH_TRIPPED"
            )
            source = "durable_latch"
        elif state != "resolved":
            reason, source = "DURABLE_STATE_UNAVAILABLE", "durable_latch"
        elif blocker_ids:
            reason, source = "UNRESOLVED_OPERATIONS", "operation_journal"
        elif lease_active:
            reason, source = "LEASE_OWNED_BY_OTHER", "lease"
        else:
            reason, source = "LEASE_UNAVAILABLE", "lease"
        return {
            "allowed": False,
            "reason_code": reason,
            "source": source,
            "latch_generation": int(latch["generation"] or 0),
            "blocking_operation_ids": blocker_ids,
            "blocking_operation_count": len(blocker_ids),
            "lease": {
                "active": lease_active,
                "version": int(lease["lease_version"] or 0),
                "expires_at": _bounded_text(lease["expires_at"]),
                "owner_run_id": _bounded_text(lease["owner_run_id"]),
                "owner_pid": int(lease["owner_pid"]) if lease["owner_pid"] else None,
                "owner_alive": owner_alive,
                "owned_by_this_run": False,
            },
        }
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return _unavailable_status()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if snapshot_dir is not None:
            try:
                snapshot_dir.cleanup()
            except Exception:
                pass


def merge_startup_denial(
    durable_status: dict[str, Any], startup_denial: dict[str, Any] | None
) -> dict[str, Any]:
    """Overlay a specific failed startup check on a generic idle-lease result."""

    if durable_status.get("reason_code") != "LEASE_UNAVAILABLE":
        return durable_status
    if (
        not isinstance(startup_denial, dict)
        or startup_denial.get("allowed") is not False
    ):
        return durable_status
    reason = startup_denial.get("reason_code")
    source = startup_denial.get("source")
    if not (
        isinstance(reason, str)
        and reason.isascii()
        and reason.isupper()
        and len(reason) <= 64
    ):
        return durable_status
    if not (
        isinstance(source, str)
        and source.isascii()
        and len(source) <= 64
        and source.replace("_", "").isalnum()
    ):
        return durable_status
    merged = dict(durable_status)
    merged.update(
        {
            "allowed": False,
            "reason_code": reason,
            "source": source,
        }
    )
    recovery = startup_denial.get("recovery")
    if isinstance(recovery, dict):
        safe_counts = {}
        supplied_counts = recovery.get("blocker_counts")
        if isinstance(supplied_counts, dict):
            for name in (
                "operations",
                "prepared_creations",
                "submitted_cancels",
                "contradictory_history",
                "reservations",
                "publication_claims",
            ):
                value = supplied_counts.get(name)
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and value >= 0
                ):
                    safe_counts[name] = min(value, 1_000_000)
        merged["recovery"] = {
            "failed_check": source,
            "blocker_counts": safe_counts,
        }
    return merged


# Startup failures where moving the data folder aside is a safe way out.
# Never offered while a wallet action is unconfirmed or the database itself
# needs repair: those must be settled against the existing records.
FRESH_PROFILE_REASONS = frozenset(
    {"DATABASE_SCHEMA_UNSUPPORTED", "STARTUP_INITIALIZATION_FAILED"}
)


def fresh_profile_allowed(status: dict[str, Any]) -> bool:
    """True when the page may offer, and the server may honour, Start fresh."""

    if not isinstance(status, dict) or status.get("allowed") is not False:
        return False
    if status.get("reason_code") not in FRESH_PROFILE_REASONS:
        return False
    lease = status.get("lease")
    if isinstance(lease, dict) and lease.get("active") is True:
        # Another CATalyst may still own this folder.
        return lease.get("owner_alive") is False
    return True


_DIAGNOSTICS_HTML = b"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>CATalyst startup safety</title>
  <style>
    :root { color-scheme: dark; font-family: Inter, Segoe UI, sans-serif; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center;
      background: #0b0e14; color: #eef2ff; }
    main { width: min(680px, calc(100% - 40px)); padding: 34px;
      border: 1px solid #283248; border-radius: 18px; background: #111722;
      box-shadow: 0 18px 60px #0008; }
    h1 { margin: 0 0 14px; font-size: clamp(1.6rem, 4vw, 2.3rem); }
    p { color: #b9c2d8; line-height: 1.55; }
    .safe { padding: 14px 16px; border-left: 4px solid #f5b942;
      border-radius: 8px; background: #1a1e29; color: #f8df9b; }
    dl { display: grid; grid-template-columns: 150px 1fr; gap: 10px 16px;
      margin: 24px 0; }
    dt { color: #8794ad; } dd { margin: 0; overflow-wrap: anywhere; }
    code { color: #dce6ff; }
    .actions { display: flex; flex-wrap: wrap; gap: 10px; }
    button { border: 0; border-radius: 9px; padding: 11px 16px; cursor: pointer;
      color: #08111f; background: #78a9ff; font-weight: 700; }
    button.secondary { background: #283248; color: #dce6ff; }
    button:disabled { opacity: 0.6; cursor: default; }
    #status { min-height: 1.4em; color: #f8df9b; }
    small { display: block; margin-top: 18px; color: #77839b; }
  </style>
</head>
<body>
  <main>
    <h1 id="title">CATalyst could not start normally</h1>
    <p class="safe">Trading is paused. This window does not create, cancel, or change any offer or coin.</p>
    <p id="summary">Checking the local safety state...</p>
    <dl>
      <dt>What happened</dt><dd id="owner">Checking...</dd>
      <dt>What to do</dt><dd id="action">Checking...</dd>
      <dt>Safety code</dt><dd><code id="reason">Checking...</code></dd>
    </dl>
    <div class="actions">
      <button type="button" id="restart" hidden>Restart CATalyst</button>
      <button type="button" id="fresh" class="secondary" hidden>Start fresh</button>
      <button type="button" id="retry" class="secondary">Check again</button>
    </div>
    <p id="status" role="status"></p>
    <p id="freshNote" hidden>Start fresh renames your current CATalyst data folder to a dated backup next to it (nothing is deleted) and opens CATalyst with a new, empty profile. You then connect your wallet again. Offers already in your wallet stay there; check them in Sage.</p>
    <p id="logNote" hidden>Details of the error are in <code>crash.log</code> in your CATalyst data folder.</p>
    <small>This page is served locally by CATalyst's read-only diagnostics mode.</small>
  </main>
  <script>
    const RESTART_TOKEN = '__CATALYST_RESTART_TOKEN__';
    const RESTART_ENABLED = RESTART_TOKEN.length > 0 && RESTART_TOKEN.indexOf('CATALYST_RESTART') === -1;
    const FRESH_ENABLED = RESTART_ENABLED && '__CATALYST_FRESH_ENABLED__' === 'yes';
    const setText = (id, value) => {
      document.getElementById(id).textContent = value;
    };
    const REASONS = {
      UNRESOLVED_OPERATIONS: 'A wallet action from the last session is still waiting for confirmation.',
      DATABASE_RECOVERY_REQUIRED: "CATalyst's data file needs repair before it can open.",
      DATABASE_INTEGRITY_FAILED: "CATalyst's data file failed its integrity check.",
      STARTUP_INITIALIZATION_FAILED: 'CATalyst hit an error while starting up.',
      DATABASE_SCHEMA_UNSUPPORTED: 'Your CATalyst data folder was last used by a newer or test version of CATalyst, and this version cannot open it.',
      DURABLE_STATE_UNAVAILABLE: 'CATalyst could not read its safety records.',
    };
    let otherRunning = false;
    async function refresh() {
      try {
        const response = await fetch('/api/safety/status', {cache: 'no-store'});
        const payload = await response.json();
        const safety = payload && payload.safety ? payload.safety : {};
        const lease = safety.lease && typeof safety.lease === 'object' ? safety.lease : {};
        const reason = safety.reason_code || 'DURABLE_STATE_UNAVAILABLE';
        setText('reason', reason);
        otherRunning = lease.active === true && lease.owner_alive === true;
        const staleOwner = lease.active === true && lease.owner_alive === false;
        const restart = document.getElementById('restart');
        const offerFresh = FRESH_ENABLED && payload.fresh_profile_allowed === true;
        if (otherRunning) {
          const pid = lease.owner_pid ? ' (process ' + lease.owner_pid + ')' : '';
          setText('title', 'CATalyst is already running');
          setText('summary', 'Another copy of CATalyst' + pid + ' is open and controls your wallet. Only one copy can trade at a time, so this one did not start.');
          setText('owner', 'CATalyst' + pid + ' is still running on this computer.');
          setText('action', RESTART_ENABLED
            ? 'Switch to the other CATalyst window, or close it and start fresh here.'
            : 'Switch to the other CATalyst window or its system tray icon.');
          restart.textContent = 'Close the other CATalyst and restart';
        } else if (staleOwner) {
          setText('title', 'CATalyst could not start normally');
          setText('summary', 'The previous CATalyst session ended without shutting down cleanly.');
          setText('owner', 'The previous CATalyst process has already closed.');
          setText('action', 'Restart CATalyst. It clears the old session and checks any unfinished wallet actions.');
          restart.textContent = 'Restart CATalyst';
        } else if (reason === 'DATABASE_SCHEMA_UNSUPPORTED') {
          setText('title', 'CATalyst could not open your data');
          setText('summary', REASONS[reason]);
          setText('owner', 'No other CATalyst is running.');
          setText('action', offerFresh
            ? 'Press Start fresh to keep the old folder as a backup and begin again, or install the newer CATalyst version that last used this folder.'
            : 'Install the newer CATalyst version that last used this folder.');
          restart.textContent = 'Restart CATalyst';
        } else {
          setText('title', 'CATalyst could not start normally');
          setText('summary', REASONS[reason] || 'A startup safety check failed before the trading screen could open.');
          setText('owner', 'No other CATalyst is running.');
          setText('action', offerFresh
            ? 'Restart CATalyst. If it keeps happening, press Start fresh to keep the old data folder as a backup and begin again, and include the safety code in a bug report.'
            : 'Restart CATalyst. If this keeps happening, include the safety code in a bug report.');
          restart.textContent = 'Restart CATalyst';
        }
        // Restarting cannot help when the data itself is from a newer build.
        restart.hidden = !RESTART_ENABLED || (reason === 'DATABASE_SCHEMA_UNSUPPORTED' && offerFresh);
        document.getElementById('fresh').className = restart.hidden ? '' : 'secondary';
        document.getElementById('fresh').hidden = !offerFresh;
        document.getElementById('freshNote').hidden = !offerFresh;
        document.getElementById('logNote').hidden = !(reason === 'STARTUP_INITIALIZATION_FAILED' || reason === 'DATABASE_SCHEMA_UNSUPPORTED');
      } catch (_error) {
        setText('reason', 'DIAGNOSTICS_UNAVAILABLE');
        setText('owner', 'Unknown');
        setText('action', 'Close this page and restart CATalyst.');
        setText('summary', 'The local safety status could not be read.');
      }
    }
    async function restartApp() {
      const button = document.getElementById('restart');
      if (otherRunning && !window.confirm('Close the other CATalyst? Its bot stops immediately; any unfinished wallet action is checked when CATalyst restarts.')) {
        return;
      }
      button.disabled = true;
      setText('status', otherRunning ? 'Closing the other CATalyst and restarting...' : 'Restarting CATalyst...');
      try {
        const response = await fetch('/api/diagnostics/restart', {
          method: 'POST',
          cache: 'no-store',
          headers: {'X-Catalyst-Restart-Token': RESTART_TOKEN},
        });
        if (!response.ok) throw new Error('restart refused');
        setText('status', 'CATalyst is restarting. It opens in a new window in a few seconds; you can close this one.');
      } catch (_error) {
        button.disabled = false;
        setText('status', 'Restart failed. Close this window and start CATalyst again.');
      }
    }
    async function startFresh() {
      if (!window.confirm('Start CATalyst with a fresh profile? Your current data folder is renamed to a dated backup (nothing is deleted) and you will need to connect your wallet again.')) {
        return;
      }
      const button = document.getElementById('fresh');
      button.disabled = true;
      setText('status', 'Setting the old profile aside and restarting...');
      try {
        const response = await fetch('/api/diagnostics/start-fresh', {
          method: 'POST',
          cache: 'no-store',
          headers: {'X-Catalyst-Restart-Token': RESTART_TOKEN},
        });
        if (!response.ok) throw new Error('fresh start refused');
        setText('status', 'CATalyst is starting with a fresh profile. It opens in a new window in a few seconds; you can close this one.');
      } catch (_error) {
        button.disabled = false;
        setText('status', 'Start fresh was refused. Press Check again, then try once more.');
      }
    }
    document.getElementById('retry').addEventListener('click', refresh);
    document.getElementById('fresh').addEventListener('click', startFresh);
    document.getElementById('restart').addEventListener('click', restartApp);
    refresh();
  </script>
</body>
</html>
"""


def _handler(
    database: Path,
    startup_denial: dict[str, Any] | None = None,
    restart_callback=None,
    fresh_profile_callback=None,
):
    restart_token = secrets.token_urlsafe(32) if callable(restart_callback) else ""
    fresh_enabled = bool(restart_token) and callable(fresh_profile_callback)
    page = _DIAGNOSTICS_HTML.replace(
        b"__CATALYST_RESTART_TOKEN__", restart_token.encode("ascii")
    ).replace(b"__CATALYST_FRESH_ENABLED__", b"yes" if fresh_enabled else b"no")
    restart_started = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        server_version = "CATalystDiagnostics"
        sys_version = ""

        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _html(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; connect-src 'self'; "
                "base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            request_path = self.path.partition("?")[0]
            if request_path in {"/", "/index.html"}:
                self._html(200, page)
                return
            if request_path == "/api/safety/status":
                safety = merge_startup_denial(
                    read_safety_status(database), startup_denial
                )
                self._json(
                    200,
                    {
                        "success": True,
                        "safety": safety,
                        "fresh_profile_allowed": fresh_enabled
                        and fresh_profile_allowed(safety),
                    },
                )
                return
            self._locked()

        def _locked(self) -> None:
            self._json(
                423,
                {
                    "success": False,
                    "error": "diagnostics_read_only",
                    "reason": "DIAGNOSTICS_READ_ONLY",
                },
            )

        def _restart_request_is_authentic(self) -> bool:
            if not restart_token:
                return False
            supplied = self.headers.get("X-Catalyst-Restart-Token", "")
            if not secrets.compare_digest(supplied, restart_token):
                return False
            port = self.server.server_address[1]
            origin = self.headers.get("Origin")
            allowed_origins = {
                f"http://127.0.0.1:{port}",
                f"http://localhost:{port}",
            }
            if origin is not None and origin not in allowed_origins:
                return False
            return str(self.client_address[0]) in {"127.0.0.1", "::1"}

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            # The only writes are the operator's explicit restart and
            # start-fresh requests. Neither touches offers or coins: restart
            # closes a CATalyst process and launches a new one whose normal
            # startup recovery decides what may run; start-fresh relaunches
            # CATalyst so it renames the data folder to a backup first.
            request_path = self.path.partition("?")[0]
            if (
                self.command == "POST"
                and request_path == "/api/diagnostics/restart"
                and self._restart_request_is_authentic()
            ):
                if restart_started.is_set():
                    self._json(409, {"success": False, "reason": "RESTART_IN_PROGRESS"})
                    return
                restart_started.set()
                self._json(202, {"success": True, "status": "restarting"})
                threading.Thread(
                    target=restart_callback,
                    name="DiagnosticsRestart",
                    daemon=True,
                ).start()
                return
            if (
                self.command == "POST"
                and request_path == "/api/diagnostics/start-fresh"
                and fresh_enabled
                and self._restart_request_is_authentic()
            ):
                safety = merge_startup_denial(
                    read_safety_status(database), startup_denial
                )
                if not fresh_profile_allowed(safety):
                    self._json(
                        409, {"success": False, "reason": "FRESH_PROFILE_NOT_ALLOWED"}
                    )
                    return
                if restart_started.is_set():
                    self._json(409, {"success": False, "reason": "RESTART_IN_PROGRESS"})
                    return
                restart_started.set()
                self._json(202, {"success": True, "status": "starting_fresh"})
                threading.Thread(
                    target=fresh_profile_callback,
                    name="DiagnosticsFreshProfile",
                    daemon=True,
                ).start()
                return
            self._locked()

        do_PUT = do_POST
        do_PATCH = do_POST
        do_DELETE = do_POST
        do_HEAD = do_POST
        do_OPTIONS = do_POST
        do_TRACE = do_POST
        do_CONNECT = do_POST

        def __getattr__(self, name: str):
            # BaseHTTPRequestHandler normally emits 501 when a do_<VERB>
            # method is absent.  This listener is deliberately read-only, so
            # every future or non-standard HTTP verb must fail closed too.
            if name.startswith("do_"):
                return self._locked
            raise AttributeError(name)

    return Handler


def serve(
    port: int | None = None,
    path: Path | None = None,
    *,
    reservation: LoopbackPortReservation | None = None,
    ready_callback=None,
    lifetime_seconds: float | None = None,
    startup_denial: dict[str, Any] | None = None,
    restart_callback=None,
    fresh_profile_callback=None,
) -> None:
    if reservation is None:
        if port is None:
            raise ValueError("diagnostics port is required")
        reservation = reserve_loopback_port(port, search_limit=0)
    target = Path(path) if path is not None else database_path()
    try:
        server = reservation.into_http_server(
            _handler(target, startup_denial, restart_callback, fresh_profile_callback)
        )
    except BaseException:
        reservation.release()
        raise
    shutdown_timer = None
    try:
        if lifetime_seconds is not None:
            lifetime = float(lifetime_seconds)
            if lifetime <= 0:
                raise ValueError("diagnostics lifetime must be positive")
            shutdown_timer = threading.Timer(lifetime, server.shutdown)
            shutdown_timer.daemon = True
            shutdown_timer.start()
        if ready_callback is not None:
            ready_callback()
        server.serve_forever(poll_interval=0.2)
    finally:
        if shutdown_timer is not None:
            shutdown_timer.cancel()
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CATalyst read-only safety diagnostics"
    )
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--database", type=Path)
    args = parser.parse_args(argv)
    serve(args.port, args.database)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
