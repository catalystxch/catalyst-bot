"""Fresh profiles start with Coin Prep switched on."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _env_example_value(key):
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"{key} missing from .env.example")


def test_env_example_enables_coin_prep():
    assert _env_example_value("ENABLE_COIN_PREP").lower() == "true"


def test_config_default_enables_coin_prep():
    source = (ROOT / "src" / "catalyst" / "config.py").read_text(encoding="utf-8")
    assert 'self.ENABLE_COIN_PREP = _bool("ENABLE_COIN_PREP", True)' in source
