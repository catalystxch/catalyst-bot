"""Close and reopen the Sage wallet when it stops responding.

The operator triggers this from the GUI ("Restart Sage"). It is a process
lifecycle action only: it never submits, cancels or retries a wallet effect.

Safety order (each step refuses before anything is touched):

1. Only one restart at a time.
2. The bot must be stopped.
3. No wallet action may be mid-flight: startup settlement, a tripped runtime
   safety latch with blocking operations, or an unresolved operation-journal
   row all refuse.
4. A wallet to return to must be selected this session, and the Sage exe must
   be found, before Sage is closed (never close what we cannot reopen).
5. A normal mutation-gate permit is taken and made exclusive, so no other
   guarded mutation is running or can start while Sage is down. A gate that is
   closed for any reason refuses the restart.

Then: close Sage (graceful, then forced), reopen it, and wait until
``wallet.get_wallet_identity()`` answers. The exclusive permit is released
before signing in again, because signing in goes through the gate itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

import database
import mutation_gate
from database import log_event
from super_log import slog
from win_subprocess import hidden_subprocess_kwargs

SAGE_IMAGE_NAME = "sage-tauri.exe"
DEFAULT_STOP_TIMEOUT_S = 20.0
DEFAULT_GRACEFUL_STOP_S = 6.0
DEFAULT_READY_TIMEOUT_S = 90.0
DEFAULT_POLL_INTERVAL_S = 1.0
_EXCLUSIVE_WAIT_S = 5.0
_GATE_OPERATION = "sage:restart"

PHASE_MESSAGES = {
    "idle": "",
    "checking": "Checking that it is safe to restart Sage...",
    "stopping": "Closing Sage...",
    "starting": "Opening Sage...",
    "waiting_rpc": "Waiting for Sage to answer...",
    "logging_in": "Signing back in to your wallet...",
    "done": "Sage restarted and is answering again.",
    "refused": "Sage was not restarted.",
    "failed": "Sage restart did not finish.",
}

_restart_lock = threading.Lock()
_status_lock = threading.Lock()
_status: Dict[str, Any] = {
    "phase": "idle",
    "message": "",
    "in_progress": False,
    "success": None,
    "started_at": None,
    "finished_at": None,
}


def _set_status(phase: str, message: Optional[str] = None, **extra: Any) -> None:
    with _status_lock:
        _status["phase"] = phase
        _status["message"] = message if message is not None else PHASE_MESSAGES[phase]
        for key, value in extra.items():
            _status[key] = value


def get_status() -> Dict[str, Any]:
    """Return a copy of the current restart progress for the GUI."""
    with _status_lock:
        return dict(_status)


def _refusal(error: str, message: str, **extra: Any) -> Dict[str, Any]:
    payload = {"success": False, "error": error, "message": message}
    payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# Preconditions
# ---------------------------------------------------------------------------


def _bot_is_active(bot: Any) -> bool:
    if bot is None:
        return False
    try:
        return bool(bot.is_running())
    except Exception:
        return True


def wallet_effect_in_flight() -> Optional[str]:
    """Return a reason code when the durable state shows an in-flight effect.

    Reads one read-only snapshot of the runtime safety latch and the offer
    operation journal. Any read failure is reported as in-flight (fail closed).
    """
    try:
        snapshot = database.get_mutation_authorization_snapshot(read_only=True)
    except Exception:
        return "SAFETY_STATE_UNAVAILABLE"
    latch = snapshot.get("latch") or {}
    if str(latch.get("state") or "") == "tripped":
        return "SAFETY_LATCH_TRIPPED"
    if str(latch.get("state") or "") != "resolved":
        return "SAFETY_STATE_UNAVAILABLE"
    if snapshot.get("unresolved"):
        return "UNRESOLVED_OPERATIONS"
    # Subprocess workers (Coin Prep) act under a delegation, not an
    # in-process permit, so the exclusive fence cannot see them.
    try:
        runtime_getter = getattr(mutation_gate, "current_runtime", None)
        runtime = runtime_getter() if callable(runtime_getter) else None
        run_id = getattr(runtime, "run_id", None) if runtime is not None else None
        if database.count_live_worker_delegations(parent_run_id=run_id) > 0:
            return "WORKER_DELEGATION_ACTIVE"
    except Exception:
        return "SAFETY_STATE_UNAVAILABLE"
    return None


def check_restart_allowed(
    bot: Any,
    *,
    settlement_active: Optional[Callable[[], bool]] = None,
    worker_active: Optional[Callable[[], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """Return a refusal payload, or None when a restart may proceed."""
    wallet_type = os.getenv("WALLET_TYPE", "sage").lower().strip()
    if wallet_type != "sage":
        return _refusal(
            "sage_only",
            "Restart Sage only works with the Sage wallet.",
        )
    if _bot_is_active(bot):
        return _refusal(
            "bot_running",
            "Stop the bot first, then restart Sage.",
        )
    try:
        settling = bool(settlement_active()) if settlement_active else False
    except Exception:
        settling = True
    if settling:
        return _refusal(
            "wallet_action_in_flight",
            "CATalyst is still confirming wallet actions from the last session. "
            "Wait for that to finish, then restart Sage.",
            reason="STARTUP_CONFIRMING",
        )
    try:
        worker_running = bool(worker_active()) if worker_active else False
    except Exception:
        worker_running = True
    if worker_running:
        return _refusal(
            "wallet_action_in_flight",
            "Coin Prep is still working on your wallet. Wait for it to finish "
            "(or cancel it), then restart Sage.",
            reason="COIN_PREP_RUNNING",
        )
    reason = wallet_effect_in_flight()
    if reason:
        return _refusal(
            "wallet_action_in_flight",
            "A wallet action is still being confirmed. Sage was not restarted, "
            "so that action can finish safely. Check the safety panel.",
            reason=reason,
        )
    return None


def _target_fingerprint() -> Optional[str]:
    import sage_node

    value = getattr(sage_node, "_selected_fingerprint", None)
    text = str(value or "").strip()
    if not text.isascii() or not text.isdigit() or int(text) <= 0:
        return None
    if str(int(text)) != text:
        return None
    return text


def _resolve_exe_path() -> Optional[str]:
    import sage_node

    exe_path = os.getenv("SAGE_EXE_PATH", "").strip()
    if not exe_path:
        exe_path = sage_node._detect_sage_exe_path() or ""
    if exe_path and os.path.isfile(exe_path):
        return exe_path
    return None


# ---------------------------------------------------------------------------
# Process control
# ---------------------------------------------------------------------------


def _wait_until(
    predicate: Callable[[], bool],
    timeout_s: float,
    poll_interval_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> bool:
    deadline = monotonic() + max(0.0, float(timeout_s))
    while True:
        if predicate():
            return True
        if monotonic() >= deadline:
            return False
        sleep(poll_interval_s)


def _pid_alive(pid: int) -> bool:
    # A child CATalyst launched stays a zombie until reaped, and os.kill(pid, 0)
    # still succeeds for zombies, so reap it first when it is our own child.
    wnohang = getattr(os, "WNOHANG", None)
    if wnohang is not None:
        try:
            reaped_pid, _status = os.waitpid(pid, wnohang)
            if reaped_pid == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def windows_sage_running(run: Optional[Callable[..., Any]] = None) -> Optional[bool]:
    """True/False when tasklist answers clearly, None when it cannot be read.

    ``sage_node._is_sage_process_running`` folds every error into False, which
    is fine for a startup hint but would let a restart mistake a slow or
    failing tasklist for "Sage has closed" and launch on top of a hung Sage.
    """
    if run is None:
        run = subprocess.run
    try:
        result = run(
            ["tasklist", "/FI", f"IMAGENAME eq {SAGE_IMAGE_NAME}", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
            **hidden_subprocess_kwargs(),
        )
    except Exception:
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    output = str(getattr(result, "stdout", "") or "").lower()
    return SAGE_IMAGE_NAME in output


def stop_sage_process(
    *,
    timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
    graceful_s: float = DEFAULT_GRACEFUL_STOP_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    run: Optional[Callable[..., Any]] = None,
) -> bool:
    """Close Sage and wait for it to exit. Returns True once it is gone."""
    import sage_node

    if run is None:
        run = subprocess.run

    if sys.platform == "win32":

        def gone() -> bool:
            # Only a definite "not running" counts; an unreadable process list
            # must never be taken as proof that Sage has closed.
            return windows_sage_running(run) is False

        if gone():
            return True
        base = ["taskkill", "/IM", SAGE_IMAGE_NAME, "/T"]
        try:
            run(
                base,
                capture_output=True,
                text=True,
                timeout=10,
                **hidden_subprocess_kwargs(),
            )
        except Exception:
            pass
        if _wait_until(
            gone, min(graceful_s, timeout_s), poll_interval_s, sleep, monotonic
        ):
            return True
        slog(
            "SAGE",
            "Sage did not close on request; forcing it to close",
            level="warning",
        )
        try:
            run(
                base + ["/F"],
                capture_output=True,
                text=True,
                timeout=10,
                **hidden_subprocess_kwargs(),
            )
        except Exception:
            pass
        remaining = max(0.0, timeout_s - graceful_s)
        return _wait_until(gone, remaining, poll_interval_s, sleep, monotonic)

    # Other platforms: only the process CATalyst launched can be identified safely.
    import signal

    pid = getattr(sage_node, "_launched_sage_pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not _pid_alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if _wait_until(
        lambda: not _pid_alive(pid),
        min(graceful_s, timeout_s),
        poll_interval_s,
        sleep,
        monotonic,
    ):
        return True
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    remaining = max(0.0, timeout_s - graceful_s)
    return _wait_until(
        lambda: not _pid_alive(pid), remaining, poll_interval_s, sleep, monotonic
    )


def wait_for_rpc_ready(
    *,
    timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> Optional[Dict[str, Any]]:
    """Poll the read-only wallet identity until Sage answers, or time out."""
    from wallet import get_wallet_identity

    result: Dict[str, Any] = {}

    def ready() -> bool:
        try:
            identity = get_wallet_identity()
        except Exception:
            return False
        if isinstance(identity, dict) and identity.get("success") is True:
            result.update(identity)
            return True
        return False

    if _wait_until(ready, timeout_s, poll_interval_s, sleep, monotonic):
        return result
    return None


# Startup phase seen before this restart touched it (None = untouched).
_phase_before_restart: Optional[str] = None


def _set_startup_phase(phase: str) -> None:
    global _phase_before_restart
    import sage_node

    try:
        with sage_node._phase_lock:
            if _phase_before_restart is None:
                _phase_before_restart = str(sage_node._sage_startup_phase or "")
            sage_node._sage_startup_phase = phase
    except Exception:
        pass


def _restore_startup_phase() -> None:
    """Put back the phase from before the restart after a failed attempt.

    A sticky "error" would outlive the problem: if the operator then reopens
    Sage by hand, ``get_startup_status`` would keep reporting an error and
    mid-session recovery (which keys off "ready") would stop working. The
    prior "ready" is safe because ``get_startup_status`` checks reachability
    live and reports an unreachable wallet as connecting.
    """
    global _phase_before_restart
    import sage_node

    prior = _phase_before_restart
    _phase_before_restart = None
    if prior is None:
        return
    try:
        with sage_node._phase_lock:
            sage_node._sage_startup_phase = prior
    except Exception:
        pass


def _finish_startup_phase(phase: str) -> None:
    """Set the final phase of a restart that changed the wallet session."""
    global _phase_before_restart
    _set_startup_phase(phase)
    _phase_before_restart = None


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------


def restart_sage(
    *,
    bot: Any = None,
    ensure_runtime: Optional[Callable[[], None]] = None,
    settlement_active: Optional[Callable[[], bool]] = None,
    worker_active: Optional[Callable[[], bool]] = None,
    on_success: Optional[Callable[[], None]] = None,
    stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
    graceful_stop_s: float = DEFAULT_GRACEFUL_STOP_S,
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Close Sage, reopen it with the same wallet, and wait until it answers."""
    if not _restart_lock.acquire(blocking=False):
        return _refusal("restart_in_progress", "Sage is already being restarted.")
    try:
        _set_status(
            "checking",
            in_progress=True,
            success=None,
            started_at=time.time(),
            finished_at=None,
        )
        result = _restart_locked(
            bot=bot,
            ensure_runtime=ensure_runtime,
            settlement_active=settlement_active,
            worker_active=worker_active,
            on_success=on_success,
            stop_timeout_s=stop_timeout_s,
            graceful_stop_s=graceful_stop_s,
            ready_timeout_s=ready_timeout_s,
            poll_interval_s=poll_interval_s,
            sleep=sleep,
            monotonic=monotonic,
        )
        if result.get("success"):
            final_phase = "done"
        elif result.get("refused"):
            final_phase = "refused"
        else:
            final_phase = "failed"
        _set_status(
            final_phase,
            result.get("message") or PHASE_MESSAGES[final_phase],
            in_progress=False,
            success=bool(result.get("success")),
            finished_at=time.time(),
        )
        return result
    except Exception:
        slog("SAGE", "Sage restart raised unexpectedly", level="error")
        _restore_startup_phase()
        _set_status(
            "failed",
            "Sage restart hit an unexpected error. Check the logs.",
            in_progress=False,
            success=False,
            finished_at=time.time(),
        )
        return _refusal(
            "restart_failed", "Sage restart hit an unexpected error. Check the logs."
        )
    finally:
        _restart_lock.release()


def _restart_locked(
    *,
    bot,
    ensure_runtime,
    settlement_active,
    worker_active,
    on_success,
    stop_timeout_s,
    graceful_stop_s,
    ready_timeout_s,
    poll_interval_s,
    sleep,
    monotonic,
) -> Dict[str, Any]:
    import sage_node

    def refused(error: str, message: str, **extra: Any) -> Dict[str, Any]:
        log_event("info", "sage_restart_refused", message)
        return _refusal(error, message, refused=True, **extra)

    blocked = check_restart_allowed(
        bot, settlement_active=settlement_active, worker_active=worker_active
    )
    if blocked:
        log_event("info", "sage_restart_refused", blocked["message"])
        blocked["refused"] = True
        return blocked

    fingerprint = _target_fingerprint()
    if fingerprint is None:
        return refused(
            "no_wallet_selected",
            "Pick your wallet in CATalyst first, then restart Sage.",
        )
    try:
        from wallet import validate_runtime_target_fingerprint

        decision = validate_runtime_target_fingerprint(int(fingerprint))
    except Exception:
        decision = {"success": False}
    if decision.get("success") is not True:
        return refused(
            "wallet_identity_blocked",
            "The selected wallet does not match this CATalyst session. "
            "Sage was not restarted.",
        )

    exe_path = _resolve_exe_path()
    if exe_path is None:
        return refused(
            "sage_exe_not_found",
            "CATalyst could not find the Sage app to reopen it, so Sage was "
            "left running. Set SAGE_EXE_PATH in Settings, or restart Sage by hand.",
        )
    if sys.platform != "win32" and not isinstance(
        getattr(sage_node, "_launched_sage_pid", None), int
    ):
        return refused(
            "sage_not_launched_by_catalyst",
            "On this system CATalyst can only restart a Sage it opened itself. "
            "Restart Sage by hand.",
        )

    # Take a normal gate permit and fence every other guarded mutation.
    try:
        if ensure_runtime is not None:
            ensure_runtime()
        permit = mutation_gate.enter_mutation(_GATE_OPERATION)
    except mutation_gate.MutationBlocked as exc:
        return refused(
            "mutation_gate_blocked",
            "The wallet safety gate is closed, so Sage was not restarted. "
            "Check the safety panel.",
            reason=exc.reason_code,
        )

    identity: Optional[Dict[str, Any]] = None
    try:
        try:
            mutation_gate.acquire_exclusive_mutation(
                permit, _GATE_OPERATION, timeout_seconds=_EXCLUSIVE_WAIT_S
            )
        except mutation_gate.MutationBlocked as exc:
            return refused(
                "wallet_action_in_flight",
                "Another wallet action is running. Wait for it to finish, then "
                "restart Sage.",
                reason=exc.reason_code,
            )

        # Re-check under the fence: nothing may have started meanwhile.
        blocked = check_restart_allowed(
            bot, settlement_active=settlement_active, worker_active=worker_active
        )
        if blocked:
            log_event("info", "sage_restart_refused", blocked["message"])
            blocked["refused"] = True
            return blocked

        log_event(
            "info",
            "sage_restart",
            f"Restarting Sage for fingerprint {fingerprint} (requested by operator)",
        )
        _set_status("stopping")
        _set_startup_phase("launching")
        if not stop_sage_process(
            timeout_s=stop_timeout_s,
            graceful_s=graceful_stop_s,
            poll_interval_s=poll_interval_s,
            sleep=sleep,
            monotonic=monotonic,
        ):
            _restore_startup_phase()
            log_event("warning", "sage_restart", "Sage did not close in time")
            return _refusal(
                "sage_stop_timeout",
                f"Sage did not close within {int(stop_timeout_s)} seconds. "
                "Close it from the Windows taskbar or Task Manager, then try again.",
            )

        _set_status("starting")
        if not sage_node._launch_sage_exe(exe_path):
            _restore_startup_phase()
            return _refusal(
                "sage_launch_failed",
                "Sage closed, but CATalyst could not reopen it. Open Sage by hand.",
            )

        _set_status("waiting_rpc")
        _set_startup_phase("connecting")
        identity = wait_for_rpc_ready(
            timeout_s=ready_timeout_s,
            poll_interval_s=poll_interval_s,
            sleep=sleep,
            monotonic=monotonic,
        )
        if identity is None:
            _restore_startup_phase()
            log_event(
                "warning",
                "sage_restart",
                f"Sage reopened but did not answer within {int(ready_timeout_s)}s",
            )
            return _refusal(
                "sage_rpc_timeout",
                f"Sage reopened but did not answer within {int(ready_timeout_s)} "
                "seconds. Check that Sage is open and its RPC server is on, "
                "then try again.",
            )
    finally:
        mutation_gate.exit_mutation(permit)

    # Sign in again only if Sage came back on a different (or no) key. This
    # goes through the gate like any other sign-in.
    if str(identity.get("fingerprint") or "") != fingerprint:
        _set_status("logging_in")
        _set_startup_phase("starting")
        if not sage_node._log_in_fingerprint(fingerprint, wait_for_safety=False):
            # Sage is up but on the wrong key: ask for the wallet again rather
            # than claim "ready" (mid-session recovery would adopt that key).
            _finish_startup_phase("waiting_fingerprint")
            return _refusal(
                "sage_login_failed",
                "Sage is answering again, but CATalyst could not sign back in to "
                "your wallet. Pick your wallet again.",
            )
        identity = wait_for_rpc_ready(
            timeout_s=min(ready_timeout_s, 15.0),
            poll_interval_s=poll_interval_s,
            sleep=sleep,
            monotonic=monotonic,
        )
        if identity is None or str(identity.get("fingerprint") or "") != fingerprint:
            _finish_startup_phase("waiting_fingerprint")
            return _refusal(
                "sage_login_failed",
                "Sage is answering again, but it is not on your wallet. "
                "Pick your wallet again.",
            )

    _finish_startup_phase("ready")
    if on_success is not None:
        try:
            on_success()
        except Exception:
            pass
    log_event("success", "sage_restart", "Sage restarted and is answering again")
    return {
        "success": True,
        "message": PHASE_MESSAGES["done"],
        "fingerprint": fingerprint,
    }
