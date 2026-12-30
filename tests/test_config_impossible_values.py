"""Settings refuse values the bot cannot use, and a bad .env still loads.

Found by sending bad values to every setting: "NaN" for a price limit was
saved to .env and then stopped the app from starting, "2.5" or "1e12" for a
tier count was reported as saved but became 0, and the live controls accepted
a zero or negative spread on a running bot.
"""

from decimal import Decimal

import pytest

import api_server
import config
from api_test_support import api_mutations_permitted


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "_ENV_PATH", str(path))
    return path


@pytest.fixture
def saved(monkeypatch):
    """Record writes instead of touching the shared config."""
    writes = {}

    def record(key, value, **_k):
        writes[key] = value
        return True

    monkeypatch.setattr(api_server.cfg, "update", record)
    monkeypatch.setattr(api_server.cfg, "update_persisted", record)
    return writes


@pytest.fixture
def post():
    api_server._rate_limit_log.clear()
    client = api_server.app.test_client()

    def send(path, body):
        with api_mutations_permitted(api_server):
            response = client.post(
                path,
                json=body,
                headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
        return response.status_code, response.get_json()

    yield send
    api_server._rate_limit_log.clear()


@pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("key", ["HARD_MIN_PRICE_XCH", "XCH_RESERVE", "SPREAD_BPS"])
def test_a_bad_number_in_env_loads_as_the_default(monkeypatch, key, bad):
    monkeypatch.setenv(key, bad)

    assert config._decimal(key, "7") == Decimal("7")


def test_unset_side_tier_counts_load_as_numbers():
    assert config._int("A_SETTING_NOBODY_SET", "3") == 3


@pytest.mark.parametrize(
    "key,value",
    [
        ("HARD_MIN_PRICE_XCH", "NaN"),
        ("XCH_RESERVE", "Infinity"),
        ("XCH_RESERVE", "-1"),
        ("SPREAD_BPS", "abc"),
        ("SPREAD_BPS", "0"),
        ("BASE_SPREAD_BPS", "-5"),
        ("BASE_SPREAD_BPS", "0"),
        ("SELL_INNER_SIZE_XCH", "1e400"),
        ("BUY_INNER_TIER_COUNT", "2.5"),
        ("BUY_INNER_TIER_COUNT", "1e12"),
        ("BUY_INNER_TIER_COUNT", "1000000"),
        ("MAX_ACTIVE_BUY", "-1"),
        ("LOOP_SECONDS", "0"),
        ("DRY_RUN", "maybe"),
    ],
)
def test_impossible_values_are_named(key, value):
    problem = config.setting_value_problem(key, value)

    assert problem and key in problem


@pytest.mark.parametrize(
    "key,value",
    [
        ("HARD_MIN_PRICE_XCH", ""),
        ("HARD_MAX_PRICE_XCH", "0.0002"),
        ("XCH_RESERVE", 0),
        ("SPREAD_BPS", 800),
        ("SKEW_INTENSITY", 0.3),
        ("BUY_INNER_TIER_COUNT", 0),
        ("MAX_ACTIVE_BUY", 200),
        ("DRY_RUN", True),
        ("DRY_RUN", "false"),
        ("XCH_RESERVE_PCT", ""),
        ("LIQUIDITY_MODE", "two_sided"),
        ("NOT_A_SETTING", "anything"),
    ],
)
def test_usable_values_pass(key, value):
    assert config.setting_value_problem(key, value) is None


def test_a_refused_update_is_logged(env_file, monkeypatch):
    import super_log

    logged = []
    monkeypatch.setattr(super_log, "slog", lambda *a, **k: logged.append((a, k)))

    config.cfg.update("XCH_RESERVE", "-1")

    assert logged and "XCH_RESERVE" in logged[0][0][1]
    assert logged[0][1]["level"] == "warning"


def test_config_update_refuses_and_leaves_env_alone(env_file):
    assert config.cfg.update("HARD_MIN_PRICE_XCH", "NaN") is False
    assert config.cfg.update_persisted("BUY_INNER_TIER_COUNT", "2.5") is False
    assert env_file.read_text(encoding="utf-8") == ""


def test_live_controls_refuse_a_bad_value(post, saved):
    status, body = post("/api/config/live", {"key": "BASE_SPREAD_BPS", "value": "0"})

    assert status == 400
    assert body["success"] is False
    assert "BASE_SPREAD_BPS" in body["error"]
    assert saved == {}


def test_single_save_refuses_a_bad_value(post, saved):
    status, body = post("/api/config", {"key": "XCH_RESERVE", "value": "NaN"})

    assert status == 400
    assert "XCH_RESERVE" in body["error"]
    assert saved == {}


def test_bulk_save_writes_nothing_when_one_value_is_bad(post, saved):
    status, body = post(
        "/api/config", {"loop_seconds": 60, "sell_inner_size_xch": "1e400"}
    )

    assert status == 400
    assert body["success"] is False
    assert "SELL_INNER_SIZE_XCH" in body["errors"][0]
    assert saved == {}


def test_bulk_save_keeps_the_current_value_for_a_blank_field(post, saved):
    """The form sends null for a cleared number box."""
    status, body = post("/api/config", {"loop_seconds": 60, "max_position_xch": None})

    assert status == 200
    assert body["success"] is True
    assert saved == {"LOOP_SECONDS": "60"}
    assert any("MAX_POSITION_XCH" in w for w in body["warnings"])


def test_validation_reports_bad_and_blank_values_before_saving(post):
    status, body = post(
        "/api/settings/validate",
        {"buy_inner_tier_count": 2.5, "max_position_xch": None},
    )

    assert status == 200
    assert body["valid"] is False
    assert any("BUY_INNER_TIER_COUNT" in e for e in body["errors"])
    assert any("MAX_POSITION_XCH" in w for w in body["warnings"])


@pytest.mark.parametrize("value", [None, [1], "NaN", "1e400"])
@pytest.mark.parametrize("key", ["SPREAD_BPS", "NUM_OFFERS"])
def test_validation_never_crashes(post, key, value):
    status, _body = post("/api/settings/validate", {key: value})

    assert status == 200
