import importlib
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _desktop_app(monkeypatch):
    """Return desktop_app without letting its Windows import detach capture.

    On win32, importing desktop_app rewraps sys.stdout/sys.stderr, which
    detaches pytest's capture streams and breaks every later test on the
    worker. Reuse an already-imported module; otherwise import it as Linux.
    """

    module = sys.modules.get("desktop_app")
    if module is not None:
        return module
    original_platform = sys.platform
    monkeypatch.setattr(sys, "platform", "linux")
    module = importlib.import_module("desktop_app")
    monkeypatch.setattr(sys, "platform", original_platform)
    return module


def test_linux_release_build_installs_qt_webview_backend():
    workflow = (ROOT / ".github" / "workflows" / "build-release.yml").read_text(
        encoding="utf-8"
    )
    linux_requirements = ROOT / "requirements-linux.txt"

    assert "requirements-linux.txt" in workflow
    assert linux_requirements.is_file()

    requirements = linux_requirements.read_text(encoding="utf-8")
    assert "qtpy" in requirements
    assert "PyQt6-WebEngine" in requirements


def test_linux_pyinstaller_spec_bundles_qt_backend():
    spec = (ROOT / "catalyst.spec").read_text(encoding="utf-8")

    for hidden_import in (
        "webview.platforms.qt",
        "qtpy",
        "qtpy.QtWebEngineWidgets",
        "PyQt6.QtWebEngineWidgets",
    ):
        assert hidden_import in spec


def test_linux_release_ci_runs_desktop_smoke_test():
    workflow = (ROOT / ".github" / "workflows" / "build-release.yml").read_text(
        encoding="utf-8"
    )
    smoke_script = ROOT / "scripts" / "linux_desktop_smoke.sh"
    smoke_source = smoke_script.read_text(encoding="utf-8")

    assert smoke_script.is_file()
    assert "scripts/linux_desktop_smoke.sh" in workflow
    assert "xvfb-run" in smoke_source
    assert "xdotool search" in smoke_source
    assert "CATALYST_GUI_PROOF_SCREENSHOT" in smoke_source
    assert "nonblank" in smoke_source
    assert "exited before visible window proof" in smoke_source
    assert "xdotool" in workflow
    assert "x11-apps" in workflow
    assert "openbox" in workflow


def test_release_build_and_linux_package_purge_runtime_sidecars():
    build_source = (ROOT / "build.py").read_text(encoding="utf-8")
    package_source = (ROOT / "scripts" / "package_linux.sh").read_text(encoding="utf-8")

    for source in (build_source, package_source):
        assert "coin_prep_status.json" in source
        assert "coin_prep_last.json" in source
        assert "coin_prep_output.log" in source
        assert "bot_superlog_*.log" in source
        assert "user_secrets.json" in source

    assert "_purge_runtime_artifacts(OUTPUT_DIR)" in build_source
    assert 'purge_runtime_artifacts "$bundle_dir"' in package_source
    assert 'purge_runtime_artifacts "$appdir/usr/lib/catalyst"' in package_source
    assert 'purge_runtime_artifacts "$deb_root/opt/catalyst"' in package_source


def test_build_runtime_artifact_purge_keeps_worker_source(tmp_path):
    import build

    internal = tmp_path / "_internal"
    internal.mkdir()
    for name in (
        "coin_prep_status.json",
        "coin_prep_last.json",
        "coin_prep_output.log",
        "bot_superlog_20260521_000000.log",
        "user_secrets.json",
    ):
        (internal / name).write_text("stale", encoding="utf-8")
    worker = internal / "coin_prep_worker.py"
    worker.write_text("print('worker')\n", encoding="utf-8")

    removed = build._purge_runtime_artifacts(str(tmp_path))

    assert removed == 5
    assert worker.exists()
    assert not (internal / "coin_prep_status.json").exists()
    assert not (internal / "coin_prep_last.json").exists()
    assert not (internal / "coin_prep_output.log").exists()


def test_desktop_tray_start_waits_before_claiming_active():
    source = (ROOT / "desktop_app.py").read_text(encoding="utf-8")

    assert "def _start_system_tray" in source
    assert "settle_seconds" in source
    assert "desktop tray unavailable" in source
    assert 'not getattr(tray, "is_running", False)' in source
    assert "not tray_thread.is_alive()" in source


def test_linux_qt_xcb_runtime_dependencies_are_declared():
    workflow = (ROOT / ".github" / "workflows" / "build-release.yml").read_text(
        encoding="utf-8"
    )
    package_script = (ROOT / "scripts" / "package_linux.sh").read_text(encoding="utf-8")

    for package in (
        "libxcb-cursor0",
        "libxcb-icccm4",
        "libxcb-image0",
        "libxcb-keysyms1",
        "libxcb-randr0",
        "libxcb-render-util0",
        "libxcb-shape0",
        "libxcb-sync1",
        "libxcb-xinerama0",
        "libxcb-xkb1",
        "libxkbcommon-x11-0",
    ):
        assert package in workflow
        assert package in package_script


def test_linux_notification_runtime_dependencies_are_declared():
    workflow = (ROOT / ".github" / "workflows" / "build-release.yml").read_text(
        encoding="utf-8"
    )
    package_script = (ROOT / "scripts" / "package_linux.sh").read_text(encoding="utf-8")

    assert "libnotify-bin" in workflow
    assert "libnotify-bin" in package_script


def test_linux_desktop_smoke_uses_isolated_configured_identity():
    script = (ROOT / "scripts" / "linux_desktop_smoke.sh").read_text(encoding="utf-8")

    assert (
        'data_dir="${CATALYST_DESKTOP_SMOKE_DATA_DIR:-$proof_dir/catalyst-data}"'
        in script
    )
    assert 'export CMM_DATA_DIR="$data_dir"' in script
    assert 'export WALLET_TYPE="sage"' in script
    assert 'export SAGE_FINGERPRINT="123456789"' in script
    assert 'export WALLET_EXPECTED_NAME="Linux Desktop Smoke Sage"' in script
    assert 'export WALLET_EXPECTED_KEY_KIND="bls"' in script
    assert 'export CATALYST_NETWORK_ID="mainnet"' in script
    assert 'export _CATALYST_PRESERVE_PROCESS_ENV="1"' in script


def test_linux_desktop_smoke_cleans_up_the_complete_app_process_group():
    script = (ROOT / "scripts" / "linux_desktop_smoke.sh").read_text(encoding="utf-8")

    assert 'setsid "$exe" >"$log" 2>&1 &' in script
    assert 'kill -TERM -- "-$app_pid"' in script
    assert 'kill -KILL -- "-$app_pid"' in script


def test_linux_initial_desktop_url_uses_loopback(monkeypatch):
    sys.modules.pop("desktop_app", None)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("CATALYST_FLASK_PORT", "5000")
    desktop_app = importlib.import_module("desktop_app")

    import api_server

    assert desktop_app._initial_desktop_url() == (
        "http://127.0.0.1:5000/?bootstrap=" + api_server._LOCAL_API_BOOTSTRAP_TOKEN
    )


def test_windows_splash_url_carries_local_bootstrap(monkeypatch):
    import api_server

    desktop_app = _desktop_app(monkeypatch)

    monkeypatch.setattr(desktop_app.sys, "platform", "win32")
    monkeypatch.setattr(desktop_app, "FLASK_PORT", 5000)
    monkeypatch.setattr(desktop_app, "_bundle_path", lambda name: str(ROOT / name))

    assert desktop_app._initial_desktop_url() == (
        (ROOT / "splash.html").as_uri()
        + "#bootstrap="
        + api_server._LOCAL_API_BOOTSTRAP_TOKEN
    )


def test_desktop_startup_log_omits_private_bootstrap_credential(monkeypatch):
    desktop_app = _desktop_app(monkeypatch)

    assert (
        desktop_app._redacted_desktop_url(
            "file:///E:/Catalyst/splash.html#bootstrap=private-token"
        )
        == "file:///E:/Catalyst/splash.html"
    )
    assert (
        desktop_app._redacted_desktop_url(
            "http://127.0.0.1:5000/?bootstrap=private-token"
        )
        == "http://127.0.0.1:5000/"
    )


def test_linux_desktop_window_wires_loopback_initial_url():
    text = (ROOT / "desktop_app.py").read_text(encoding="utf-8")

    assert "_initial_desktop_url()" in text
    assert "_configure_linux_webengine_env()" in text
    assert '_splash_path = _bundle_path("splash.html")' not in text


def test_linux_package_launchers_export_loopback_runtime_env():
    package_script = (ROOT / "scripts" / "package_linux.sh").read_text(encoding="utf-8")

    assert "QTWEBENGINE_CHROMIUM_FLAGS" in package_script
    assert "BlockInsecurePrivateNetworkRequests" in package_script
    assert "PrivateNetworkAccessSendPreflights" in package_script
    assert "PrivateNetworkAccessRespectPreflightResults" in package_script
    assert "--allow-insecure-localhost" in package_script
    assert "FONTCONFIG_FILE" in package_script
    assert "FONTCONFIG_PATH" in package_script
    assert 'rm -f "$appdir/usr/lib/catalyst/splash.html"' in package_script
    assert 'rm -f "$deb_root/opt/catalyst/splash.html"' in package_script


def test_linux_desktop_smoke_requires_loopback_url():
    smoke = (ROOT / "scripts" / "linux_desktop_smoke.sh").read_text(encoding="utf-8")

    assert "grep -Eq 'Desktop window URL: http://127\\.0\\.0\\.1:[0-9]+/'" in smoke
    assert 'grep -Fq "Desktop window URL: http://127.0.0.1:5000/"' not in smoke


def test_linux_detect_gui_backend_prefers_qt_when_available(monkeypatch):
    sys.modules.pop("desktop_app", None)
    monkeypatch.setattr(sys, "platform", "linux")
    desktop_app = importlib.import_module("desktop_app")

    monkeypatch.setattr(
        desktop_app.importlib.util,
        "find_spec",
        lambda name: object() if name == "qtpy" else None,
    )

    assert desktop_app._detect_gui_backend() == "qt"


def test_linux_saved_window_position_is_not_restored_by_default(monkeypatch):
    sys.modules.pop("desktop_app", None)
    original_platform = sys.platform
    try:
        sys.platform = "linux"
        desktop_app = importlib.import_module("desktop_app")
        should_restore = desktop_app._should_restore_saved_window_position()
    finally:
        sys.platform = original_platform

    assert should_restore is False


def test_windows_saved_window_position_is_restored_by_default(monkeypatch):
    sys.modules.pop("desktop_app", None)
    original_platform = sys.platform
    try:
        sys.platform = "linux"
        desktop_app = importlib.import_module("desktop_app")
        desktop_app.sys.platform = "win32"
        should_restore = desktop_app._should_restore_saved_window_position()
    finally:
        sys.platform = original_platform

    assert should_restore is True


def test_coin_prep_runtime_sidecars_use_user_data_dir():
    import user_paths
    import api_server  # noqa: F401 - load blueprints through the app entry point
    from blueprints import coin_prep

    data_dir = Path(user_paths.data_dir())

    paths = [
        Path(user_paths.coin_prep_status_file()),
        Path(user_paths.coin_prep_output_log_file()),
        Path(user_paths.coin_prep_last_file()),
        Path(coin_prep._coin_prep_status_file()),
        Path(coin_prep._coin_prep_output_log_file()),
        Path(coin_prep._coin_prep_last_file()),
    ]

    for path in paths:
        assert path.parent == data_dir


def test_coin_prep_last_file_falls_back_to_legacy_install_copy(tmp_path, monkeypatch):
    import api_server  # noqa: F401 - load blueprints through the app entry point
    import user_paths
    from blueprints import coin_prep

    data_last = tmp_path / "data" / "coin_prep_last.json"
    legacy_dir = tmp_path / "install"
    legacy_dir.mkdir()
    legacy_last = legacy_dir / "coin_prep_last.json"
    legacy_last.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(user_paths, "coin_prep_last_file", lambda: str(data_last))
    monkeypatch.setattr(coin_prep, "_PACKAGE_DIR", str(legacy_dir))

    assert Path(coin_prep._coin_prep_last_file()) == legacy_last
