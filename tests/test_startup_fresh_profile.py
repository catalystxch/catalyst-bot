"""A startup failure must explain itself and offer a safe way out."""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
import threading
import urllib.error
import urllib.request

import pytest


def _import_desktop_app(monkeypatch):
    original_platform = sys.platform
    monkeypatch.setattr(sys, "platform", "linux")
    sys.modules.pop("desktop_app", None)
    module = importlib.import_module("desktop_app")
    monkeypatch.setattr(sys, "platform", original_platform)
    return module


class _Arbiter:
    acquired = True

    @staticmethod
    def release():
        return None


def _fail_startup_with(monkeypatch, desktop_app, exc):
    import database
    import read_only_diagnostics

    monkeypatch.setattr(database, "attempt_db_recovery", lambda: {"action": "ok"})
    monkeypatch.setattr(read_only_diagnostics, "acquire_startup_arbiter", _Arbiter)
    monkeypatch.setattr(
        read_only_diagnostics, "preflight_requires_diagnostics", lambda: False
    )
    monkeypatch.setattr(desktop_app, "_acquire_instance_lock", lambda: True)
    monkeypatch.setattr(
        desktop_app,
        "_initialize_startup_ownership",
        lambda: (_ for _ in ()).throw(exc),
    )


def test_unknown_guard_trigger_raises_unsupported_schema_error():
    import database

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE approved_fee_outcomes (operation_id TEXT, state TEXT, "
        "evidence_json TEXT, evidence_id TEXT)"
    )
    conn.execute(
        "CREATE TRIGGER approved_fee_outcomes_journal_guard BEFORE INSERT ON "
        "approved_fee_outcomes WHEN NEW.state='FUTURE' BEGIN "
        "SELECT RAISE(ABORT, 'written by a newer build'); END"
    )
    with pytest.raises(database.UnsupportedSchemaError):
        database._upgrade_fee_outcome_journal_guard(conn)
    assert issubclass(database.UnsupportedSchemaError, RuntimeError)


def test_unsupported_schema_gets_its_own_reason_and_crash_log(monkeypatch):
    import database
    from user_paths import crash_log_file

    desktop_app = _import_desktop_app(monkeypatch)
    _fail_startup_with(
        monkeypatch,
        desktop_app,
        database.UnsupportedSchemaError("fee outcome journal guard has unknown schema"),
    )

    assert desktop_app._authorize_desktop_startup() is False
    status = desktop_app._startup_diagnostics_status
    assert status["reason_code"] == "DATABASE_SCHEMA_UNSUPPORTED"
    assert "unknown schema" not in json.dumps(status)
    with open(crash_log_file(), encoding="utf-8") as handle:
        report = handle.read()
    assert "UnsupportedSchemaError" in report
    assert "fee outcome journal guard has unknown schema" in report


def test_generic_startup_error_is_written_to_crash_log(monkeypatch):
    from user_paths import crash_log_file

    desktop_app = _import_desktop_app(monkeypatch)
    _fail_startup_with(monkeypatch, desktop_app, ValueError("boom at startup"))

    assert desktop_app._authorize_desktop_startup() is False
    assert (
        desktop_app._startup_diagnostics_status["reason_code"]
        == "STARTUP_INITIALIZATION_FAILED"
    )
    with open(crash_log_file(), encoding="utf-8") as handle:
        assert "ValueError: boom at startup" in handle.read()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"allowed": False, "reason_code": "DATABASE_SCHEMA_UNSUPPORTED"}, True),
        ({"allowed": False, "reason_code": "STARTUP_INITIALIZATION_FAILED"}, True),
        ({"allowed": False, "reason_code": "UNRESOLVED_OPERATIONS"}, False),
        ({"allowed": False, "reason_code": "DATABASE_RECOVERY_REQUIRED"}, False),
        ({"allowed": False, "reason_code": "DATABASE_INTEGRITY_FAILED"}, False),
        ({"allowed": False, "reason_code": "DURABLE_STATE_UNAVAILABLE"}, False),
        ({"allowed": True, "reason_code": "DATABASE_SCHEMA_UNSUPPORTED"}, False),
        (
            {
                "allowed": False,
                "reason_code": "DATABASE_SCHEMA_UNSUPPORTED",
                "lease": {"active": True, "owner_alive": True},
            },
            False,
        ),
        (
            {
                "allowed": False,
                "reason_code": "STARTUP_INITIALIZATION_FAILED",
                "lease": {"active": True, "owner_alive": False},
            },
            True,
        ),
    ],
)
def test_fresh_profile_only_offered_for_safe_reasons(status, expected):
    import read_only_diagnostics

    assert read_only_diagnostics.fresh_profile_allowed(status) is expected


def _serve(handler):
    import read_only_diagnostics

    reservation = read_only_diagnostics.reserve_loopback_port(5000)
    server = reservation.into_http_server(handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, thread, reservation.port


def _post(port, path, headers):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=b"", method="POST", headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _page_token(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as page:
        body = page.read().decode("utf-8")
    marker = "const RESTART_TOKEN = '"
    return body, body[body.index(marker) + len(marker) :].split("'", 1)[0]


def _status(reason):
    return {
        "allowed": False,
        "reason_code": reason,
        "source": "startup_initialization",
        "lease": {"active": False},
    }


def test_start_fresh_endpoint_requires_token_and_allowed_reason(monkeypatch, tmp_path):
    import read_only_diagnostics

    current = {"status": _status("DATABASE_SCHEMA_UNSUPPORTED")}
    monkeypatch.setattr(
        read_only_diagnostics, "read_safety_status", lambda _db: current["status"]
    )
    fresh = threading.Event()
    handler = read_only_diagnostics._handler(
        tmp_path / "bot.db",
        restart_callback=lambda: None,
        fresh_profile_callback=fresh.set,
    )
    server, thread, port = _serve(handler)
    try:
        body, token = _page_token(port)
        assert "const FRESH_ENABLED = RESTART_ENABLED && 'yes' === 'yes';" in body
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/safety/status", timeout=2
        ) as response:
            assert json.loads(response.read())["fresh_profile_allowed"] is True

        assert _post(port, "/api/diagnostics/start-fresh", {})[0] == 423
        assert (
            _post(
                port,
                "/api/diagnostics/start-fresh",
                {"X-Catalyst-Restart-Token": token, "Origin": "https://evil.example"},
            )[0]
            == 423
        )

        current["status"] = _status("UNRESOLVED_OPERATIONS")
        code, payload = _post(
            port, "/api/diagnostics/start-fresh", {"X-Catalyst-Restart-Token": token}
        )
        assert (code, payload["reason"]) == (409, "FRESH_PROFILE_NOT_ALLOWED")
        assert not fresh.is_set()

        current["status"] = _status("DATABASE_SCHEMA_UNSUPPORTED")
        code, _payload = _post(
            port, "/api/diagnostics/start-fresh", {"X-Catalyst-Restart-Token": token}
        )
        assert code == 202
        assert fresh.wait(2)
        assert (
            _post(
                port,
                "/api/diagnostics/start-fresh",
                {"X-Catalyst-Restart-Token": token},
            )[0]
            == 409
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_start_fresh_is_off_without_a_callback(monkeypatch, tmp_path):
    import read_only_diagnostics

    monkeypatch.setattr(
        read_only_diagnostics,
        "read_safety_status",
        lambda _db: _status("DATABASE_SCHEMA_UNSUPPORTED"),
    )
    handler = read_only_diagnostics._handler(
        tmp_path / "bot.db", restart_callback=lambda: None
    )
    server, thread, port = _serve(handler)
    try:
        body, token = _page_token(port)
        assert "'no' === 'yes'" in body
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/safety/status", timeout=2
        ) as response:
            assert json.loads(response.read())["fresh_profile_allowed"] is False
        assert (
            _post(
                port,
                "/api/diagnostics/start-fresh",
                {"X-Catalyst-Restart-Token": token},
            )[0]
            == 423
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_set_aside_renames_profile_to_dated_backup(monkeypatch, tmp_path):
    import mutation_gate

    desktop_app = _import_desktop_app(monkeypatch)
    monkeypatch.setattr(mutation_gate, "pid_liveness", lambda _pid, _host: False)
    profile = tmp_path / "Catalyst"
    profile.mkdir()
    (profile / "bot.db").write_bytes(b"old data")
    (tmp_path / "Catalyst-other").mkdir()

    backup = desktop_app._set_aside_profile_for_fresh_start(str(profile), 12345)

    assert backup is not None
    assert not profile.exists()
    assert os.path.basename(backup).startswith("Catalyst-backup-")
    assert (tmp_path / os.path.basename(backup) / "bot.db").read_bytes() == b"old data"


def test_backup_name_never_reuses_an_existing_folder(monkeypatch, tmp_path):
    desktop_app = _import_desktop_app(monkeypatch)
    monkeypatch.setattr(desktop_app.time, "strftime", lambda _fmt: "20261128-190000")
    profile = tmp_path / "Catalyst"
    (tmp_path / "Catalyst-backup-20261128-190000").mkdir()

    assert desktop_app._fresh_profile_backup_path(str(profile)) == str(
        tmp_path / "Catalyst-backup-20261128-190000-2"
    )


def test_fresh_request_only_moves_the_folder_this_process_would_open(
    monkeypatch, tmp_path
):
    import read_only_diagnostics

    desktop_app = _import_desktop_app(monkeypatch)
    calls = []
    monkeypatch.setattr(
        desktop_app,
        "_set_aside_profile_for_fresh_start",
        lambda data_dir, pid: calls.append((data_dir, pid)) or None,
    )
    monkeypatch.setattr(
        read_only_diagnostics, "_data_directory", lambda: tmp_path / "Catalyst"
    )

    monkeypatch.setenv(desktop_app._FRESH_PROFILE_FROM_PID_ENV, "77")
    monkeypatch.setenv(desktop_app._FRESH_PROFILE_DIR_ENV, str(tmp_path / "Elsewhere"))
    desktop_app._consume_fresh_profile_request()
    assert calls == []
    assert desktop_app._FRESH_PROFILE_DIR_ENV not in os.environ

    monkeypatch.setenv(desktop_app._FRESH_PROFILE_FROM_PID_ENV, "77")
    monkeypatch.setenv(desktop_app._FRESH_PROFILE_DIR_ENV, str(tmp_path / "Catalyst"))
    desktop_app._consume_fresh_profile_request()
    assert calls == [(str(tmp_path / "Catalyst"), 77)]
    assert desktop_app._FRESH_PROFILE_FROM_PID_ENV not in os.environ


def test_set_aside_refuses_while_another_startup_holds_the_arbiter(
    monkeypatch, tmp_path
):
    import mutation_gate
    import read_only_diagnostics

    desktop_app = _import_desktop_app(monkeypatch)
    monkeypatch.setattr(mutation_gate, "pid_liveness", lambda _pid, _host: False)
    profile = tmp_path / "Catalyst"
    profile.mkdir()

    held = read_only_diagnostics.acquire_startup_arbiter(data_dir=profile)
    assert held.acquired
    try:
        assert (
            desktop_app._set_aside_profile_for_fresh_start(
                str(profile), 12345, timeout_seconds=0.5
            )
            is None
        )
    finally:
        held.release()
    assert profile.is_dir()


def test_set_aside_refuses_when_a_live_catalyst_owns_the_folder(monkeypatch, tmp_path):
    import mutation_gate
    import read_only_diagnostics

    desktop_app = _import_desktop_app(monkeypatch)
    monkeypatch.setattr(mutation_gate, "pid_liveness", lambda _pid, _host: False)
    monkeypatch.setattr(
        read_only_diagnostics,
        "read_safety_status",
        lambda _db: {"lease": {"active": True, "owner_alive": True}},
    )
    profile = tmp_path / "Catalyst"
    profile.mkdir()
    (profile / "bot.db").write_bytes(b"in use")

    assert (
        desktop_app._set_aside_profile_for_fresh_start(
            str(profile), 12345, timeout_seconds=0.5
        )
        is None
    )
    assert (profile / "bot.db").read_bytes() == b"in use"


class _BrokenConsole:
    """Mimics a detached windowed build whose stdout handle is invalid."""

    def write(self, _text):
        raise OSError(22, "Invalid argument")

    def flush(self):
        raise OSError(22, "Invalid argument")


def test_fresh_request_survives_a_broken_console(monkeypatch, tmp_path):
    import read_only_diagnostics

    desktop_app = _import_desktop_app(monkeypatch)
    backup = str(tmp_path / "Catalyst-backup-x")
    monkeypatch.setattr(
        desktop_app,
        "_set_aside_profile_for_fresh_start",
        lambda _data_dir, _pid: backup,
    )
    monkeypatch.setattr(
        read_only_diagnostics, "_data_directory", lambda: tmp_path / "Catalyst"
    )
    monkeypatch.setenv(desktop_app._FRESH_PROFILE_FROM_PID_ENV, "77")
    monkeypatch.setenv(desktop_app._FRESH_PROFILE_DIR_ENV, str(tmp_path / "Catalyst"))
    monkeypatch.setattr(sys, "stdout", _BrokenConsole())

    desktop_app._consume_fresh_profile_request()  # must not raise


def test_fresh_start_callback_hands_over_despite_a_broken_console(monkeypatch):
    desktop_app = _import_desktop_app(monkeypatch)
    events = []
    monkeypatch.setattr(
        desktop_app.subprocess, "Popen", lambda *a, **k: events.append("popen")
    )
    monkeypatch.setattr(desktop_app.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        desktop_app.os, "_exit", lambda code: events.append(("exit", code))
    )
    monkeypatch.setattr(sys, "stdout", _BrokenConsole())

    desktop_app._start_fresh_profile_from_diagnostics()

    assert events == ["popen", ("exit", 0)]
