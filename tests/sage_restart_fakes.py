"""Shared fakes for the Restart Sage tests.

Imports no project module at import time: the repo conftest gives every test
file its own copy of the project modules, so each test file passes in the
modules it imported itself.
"""

from __future__ import annotations

from types import SimpleNamespace

FINGERPRINT = "1234567890"


class _FakeClock:
    """Deterministic monotonic clock advanced only by sleep()."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeGate:
    def __init__(self, mutation_gate, *, enter_reason=None, exclusive_reason=None):
        self.MutationBlocked = mutation_gate.MutationBlocked
        self.calls = []
        self.enter_reason = enter_reason
        self.exclusive_reason = exclusive_reason
        self.active = set()

    def enter_mutation(self, operation):
        self.calls.append(("enter", operation))
        if self.enter_reason:
            raise self.MutationBlocked(self.enter_reason, operation)
        self.active.add("permit-1")
        return "permit-1"

    def acquire_exclusive_mutation(self, permit, operation, *, timeout_seconds):
        self.calls.append(("exclusive", permit, operation))
        if self.exclusive_reason:
            raise self.MutationBlocked(self.exclusive_reason, operation)
        return True

    def exit_mutation(self, permit):
        self.calls.append(("exit", permit))
        self.active.discard(permit)
        return True


class _FakeSage:
    """Fake Sage process + RPC. Records every lifecycle call in order."""

    def __init__(self, clock, *, exits_on_graceful=True, rpc_ready_after_s=3.0):
        self.clock = clock
        self.events = []
        self.running = True
        self.exits_on_graceful = exits_on_graceful
        self.rpc_ready_after_s = rpc_ready_after_s
        self.launched_at = None
        self.identity_fingerprint = int(FINGERPRINT)

    # subprocess.run replacement for tasklist / taskkill
    def run(self, cmd, **_kwargs):
        if cmd[0] == "tasklist":
            out = "sage-tauri.exe   4242 Console   1   9,000 K" if self.running else ""
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        self.events.append(("taskkill", tuple(cmd)))
        if "/F" in cmd or self.exits_on_graceful:
            self.running = False
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def is_running(self):
        return self.running

    def launch(self, exe_path):
        self.events.append(("launch", exe_path))
        self.running = True
        self.launched_at = self.clock.now
        return True

    def identity(self):
        if (
            self.launched_at is None
            or self.clock.now - self.launched_at < self.rpc_ready_after_s
        ):
            return {"success": False, "error": "identity_lookup_failed"}
        return {"success": True, "fingerprint": self.identity_fingerprint}


def install_harness(
    monkeypatch, tmp_path, *, sage_restart, sage_node, wallet, mutation_gate
):
    clock = _FakeClock()
    sage = _FakeSage(clock)
    gate = _FakeGate(mutation_gate)
    exe = tmp_path / "sage-tauri.exe"
    exe.write_text("")

    snapshot = {
        "latch": {"state": "resolved", "blocking_operation_ids_json": "[]"},
        "unresolved": [],
        "lease": {"active": 1},
        "delegation": None,
    }
    harness = SimpleNamespace(
        clock=clock, sage=sage, gate=gate, exe=str(exe), snapshot=snapshot, logins=[]
    )

    monkeypatch.setenv("WALLET_TYPE", "sage")
    monkeypatch.setenv("SAGE_EXE_PATH", str(exe))
    monkeypatch.setattr(sage_restart.sys, "platform", "win32")
    monkeypatch.setattr(sage_restart, "mutation_gate", gate)
    monkeypatch.setattr(
        sage_restart.database,
        "get_mutation_authorization_snapshot",
        lambda read_only=False: harness.snapshot,
    )
    monkeypatch.setattr(sage_restart.subprocess, "run", sage.run)
    harness.live_delegations = 0
    monkeypatch.setattr(
        sage_restart.database,
        "count_live_worker_delegations",
        lambda **_k: harness.live_delegations,
    )
    monkeypatch.setattr(sage_restart, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(sage_node, "_selected_fingerprint", FINGERPRINT)
    # A live session: Sage was signed in before it stopped answering.
    monkeypatch.setattr(sage_node, "_sage_startup_phase", "ready")
    monkeypatch.setattr(sage_restart, "_phase_before_restart", None)
    monkeypatch.setattr(sage_node, "_is_sage_process_running", sage.is_running)
    monkeypatch.setattr(sage_node, "_launch_sage_exe", sage.launch)

    def fake_login(fp, **_kwargs):
        harness.logins.append(fp)
        sage.identity_fingerprint = int(fp)
        return True

    monkeypatch.setattr(sage_node, "_log_in_fingerprint", fake_login)
    monkeypatch.setattr(wallet, "get_wallet_identity", sage.identity)
    monkeypatch.setattr(
        wallet,
        "validate_runtime_target_fingerprint",
        lambda fp: {"success": True, "fingerprint": fp},
    )
    return harness


def run_restart(sage_restart, harness, **kwargs):
    params = dict(
        bot=SimpleNamespace(is_running=lambda: False),
        sleep=harness.clock.sleep,
        monotonic=harness.clock.monotonic,
        poll_interval_s=1.0,
    )
    params.update(kwargs)
    return sage_restart.restart_sage(**params)
