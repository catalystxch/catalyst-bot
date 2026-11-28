"""Browser regressions for optional Splash publication and startup."""

import pytest


pytestmark = pytest.mark.e2e


def test_optional_splash_setting_and_status_are_available(app_page):
    toggle = app_page.locator("#configSplashEnabled")

    assert toggle.count() == 1
    assert toggle.get_attribute("type") == "checkbox"
    assert not toggle.is_disabled()
    app_page.evaluate("v4SwitchView('intel')")
    assert app_page.locator("#splashNetworkCard").is_visible()
    app_page.evaluate("updateSettingsLocks(true)")
    assert toggle.is_disabled()
    assert app_page.locator("#splashLock").count() == 1
    app_page.evaluate("updateSettingsLocks(false)")
    assert not toggle.is_disabled()


def test_splash_startup_gate_checks_node_before_continuing(app_page):
    app_page.route(
        "**/api/config",
        lambda route: route.fulfill(status=200, json={"SPLASH_ENABLED": True}),
    )
    splash_requests = []
    app_page.on(
        "request",
        lambda request: (
            splash_requests.append(request.url)
            if "/api/splash/" in request.url
            else None
        ),
    )

    app_page.evaluate("splashGateBegin()")
    app_page.wait_for_timeout(500)

    assert any("/api/splash/setup/check" in url for url in splash_requests)
    assert app_page.locator("#splashGateOverlay").is_visible()


def test_splash_step_appears_even_when_the_setting_is_off(app_page):
    app_page.route(
        "**/api/config",
        lambda route: route.fulfill(status=200, json={"SPLASH_ENABLED": False}),
    )
    app_page.route(
        "**/api/splash/setup/check",
        lambda route: route.fulfill(status=200, json={"installed": False}),
    )
    spacescan_requests = []
    app_page.on(
        "request",
        lambda request: (
            spacescan_requests.append(request.url)
            if "/api/spacescan" in request.url
            else None
        ),
    )

    app_page.evaluate("splashGateBegin()")
    app_page.wait_for_timeout(300)

    assert app_page.locator("#splashGateOverlay").is_visible()
    assert app_page.locator("#splashGateInstallSection").is_visible()
    assert not spacescan_requests


def test_starting_splash_from_the_step_turns_the_setting_on(app_page):
    posted = []
    order = []

    def handle_config(route):
        if route.request.method == "POST":
            posted.append(route.request.post_data_json)
            order.append("enable")
            route.fulfill(status=200, json={"success": True})
        else:
            route.fulfill(status=200, json={"SPLASH_ENABLED": False})

    def handle_start(route):
        order.append("start")
        route.fulfill(status=200, json={"success": True})

    app_page.route("**/api/config", handle_config)
    app_page.route(
        "**/api/splash/setup/check",
        lambda route: route.fulfill(
            status=200, json={"installed": True, "version": "0.2.0"}
        ),
    )
    app_page.route(
        "**/api/splash/node",
        lambda route: route.fulfill(status=200, json={"process_running": False}),
    )
    app_page.route("**/api/splash/node/start", handle_start)

    app_page.evaluate("splashGateBegin()")
    app_page.wait_for_timeout(300)
    assert app_page.locator("#splashGateStartSection").is_visible()

    app_page.evaluate("splashGateStart()")
    app_page.wait_for_timeout(500)

    assert {"key": "SPLASH_ENABLED", "value": "true"} in posted
    # The node refuses to start while Splash is off, so enable must come first.
    assert order[:2] == ["enable", "start"]


def test_splash_start_stops_if_the_setting_cannot_be_turned_on(app_page):
    started = []

    def handle_config(route):
        if route.request.method == "POST":
            route.fulfill(status=500, json={"success": False})
        else:
            route.fulfill(status=200, json={"SPLASH_ENABLED": False})

    app_page.route("**/api/config", handle_config)
    app_page.route(
        "**/api/splash/setup/check",
        lambda route: route.fulfill(
            status=200, json={"installed": True, "version": "0.2.0"}
        ),
    )
    app_page.route(
        "**/api/splash/node",
        lambda route: route.fulfill(status=200, json={"process_running": False}),
    )
    app_page.route(
        "**/api/splash/node/start",
        lambda route: (
            started.append(1) or route.fulfill(status=200, json={"success": True})
        ),
    )

    app_page.evaluate("splashGateBegin()")
    app_page.wait_for_timeout(300)
    app_page.evaluate("splashGateStart()")
    app_page.wait_for_timeout(500)

    assert not started
    assert app_page.locator("#splashGateError").is_visible()


def test_skipping_the_splash_step_leaves_the_setting_off(app_page):
    posted = []

    def handle_config(route):
        if route.request.method == "POST":
            posted.append(route.request.post_data_json)
            route.fulfill(status=200, json={"success": True})
        else:
            route.fulfill(status=200, json={"SPLASH_ENABLED": False})

    app_page.route("**/api/config", handle_config)
    app_page.route(
        "**/api/splash/setup/check",
        lambda route: route.fulfill(status=200, json={"installed": False}),
    )

    app_page.evaluate("splashGateBegin()")
    app_page.wait_for_timeout(300)
    app_page.evaluate("splashGateDismiss()")
    app_page.wait_for_timeout(300)

    assert not posted


def test_running_splash_node_does_not_claim_peer_broadcast(app_page):
    app_page.route(
        "**/api/config",
        lambda route: route.fulfill(status=200, json={"SPLASH_ENABLED": True}),
    )
    app_page.route(
        "**/api/splash/setup/check",
        lambda route: route.fulfill(
            status=200, json={"installed": True, "version": "0.2.0"}
        ),
    )
    app_page.route(
        "**/api/splash/node",
        lambda route: route.fulfill(
            status=200,
            json={"process_running": True, "api_reachable": True, "peers": 0},
        ),
    )

    app_page.evaluate("splashGateBegin()")

    assert app_page.locator("#splashGateTitle").inner_text() == "Splash node running"
    assert (
        "Peer broadcast is unverified"
        in app_page.locator("#splashGateSubtitle").inner_text()
    )
