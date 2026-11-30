"""The real-money envelope, launcher and preflight. No ports, peers or credentials."""

from decimal import Decimal

import pytest

from config import Settings
from scripts import check_live_readiness, live_worker
from scripts.live_config import (
    MAX_DAILY,
    MAX_STAKE,
    Caps,
    LiveConfigError,
    check_pin,
    parse_accounts,
    parse_caps,
    parse_money,
    pin_path,
)
from scripts.phone_demo import SetupError

LIVE = {
    "deriv_mode": "pkce",
    "deriv_client_id": "client-1",
    "deriv_demo_only": False,
    "execution_mode": "real",
    "meridian_demo_autostart": False,
    "public_origin": "https://worker.example.com",
    "meridian_accounts": ("CR2",),
    "meridian_home": "var/live",
    "max_stake": Decimal("0.35"),
    "meridian_daily_cap": Decimal("1.00"),
    "meridian_arm_s": 120,
}


def settings(tmp_path, **overrides):
    return Settings(**{**LIVE, "meridian_home": str(tmp_path), **overrides})


# --- envelope -----------------------------------------------------------------


def test_defaults_are_conservative_and_bounded():
    caps = parse_caps()
    assert caps.stake == Decimal("0.35") and caps.daily == Decimal("1.00") and caps.arm_s == 120


@pytest.mark.parametrize("value", ["0", "-1", "1e3", "1.00.0", "abc", " ", "+1", "1,00"])
def test_money_rejects_anything_but_a_plain_positive_number(value):
    with pytest.raises(LiveConfigError):
        parse_money(value, "Stake", Decimal("0.35"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"stake": "1.01"},
        {"daily": "3.01"},
        {"stake": "0.50", "daily": "0.25"},
        {"arm_s": "9"},
        {"arm_s": "301"},
        {"arm_s": "1.5"},
    ],
)
def test_caps_refuse_to_exceed_the_reviewed_envelope(kwargs):
    with pytest.raises(LiveConfigError):
        parse_caps(**kwargs)


def test_money_at_the_ceiling_is_allowed():
    caps = parse_caps(MAX_STAKE, MAX_DAILY, 300)
    assert caps.stake == MAX_STAKE and caps.daily == MAX_DAILY and caps.arm_s == 300
    assert len(caps.notes) == 3


def test_caps_must_be_decimals_not_floats():
    with pytest.raises(LiveConfigError):
        Caps(stake=0.5, daily=Decimal(1), arm_s=60)


def test_accounts_are_deduplicated_and_validated():
    assert parse_accounts("CR2, VRTC1 ,CR2") == ("CR2", "VRTC1")
    assert parse_accounts("") == ()
    with pytest.raises(LiveConfigError):
        parse_accounts("CR2,bad id")
    with pytest.raises(LiveConfigError):
        parse_accounts("A")


def test_pin_is_optional_but_never_malformed():
    assert check_pin("") == ""
    assert check_pin("b4" * 32) == "b4" * 32
    with pytest.raises(LiveConfigError):
        check_pin("B4" * 32)
    with pytest.raises(LiveConfigError):
        check_pin("b4" * 31)


def test_approval_path_matches_the_worker_ledger_name(tmp_path):
    # Same digest app.py derives from the verified account before arm time.
    path = pin_path(tmp_path, "CR2")
    assert path.parent == tmp_path and path.suffix == ".approved"
    assert len(path.stem) == 64 and path.stem == path.stem.lower()
    assert pin_path(tmp_path, "CR2") == path


# --- launcher -----------------------------------------------------------------


def test_configure_live_builds_only_a_bounded_real_config(tmp_path):
    cfg = live_worker.configure_live(
        "https://worker.example.com",
        tmp_path,
        parse_caps("0.10", "0.20", 30),
        client_id="client-1",
        pat_app_id="pat-app",
        accounts="CR2,VRTC1",
        pin="",
    )
    assert cfg.execution_mode == "real"
    assert cfg.deriv_demo_only is False
    assert cfg.meridian_demo_autostart is False
    assert cfg.meridian_accounts == ("CR2", "VRTC1")
    assert cfg.max_stake == Decimal("0.10") and cfg.meridian_daily_cap == Decimal("0.20")
    assert cfg.meridian_arm_s == 30
    assert cfg.meridian_home == str(tmp_path / "ledger")


def test_launcher_ignores_a_hostile_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("EXECUTION_MODE", "off")
    monkeypatch.setenv("DERIV_DEMO_ONLY", "true")
    monkeypatch.setenv("MERIDIAN_DAILY_CAP", "99")
    cfg = live_worker.configure_live(
        "https://worker.example.com", tmp_path, parse_caps(), client_id="client-1"
    )
    assert cfg.execution_mode == "real" and cfg.deriv_demo_only is False
    assert cfg.meridian_daily_cap == Decimal("1.00")
    assert cfg.meridian_accounts == ()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"client_id": ""},
        {"client_id": "client-1", "pat_app_id": "client-1"},
        {"client_id": "client-1", "accounts": "bad id"},
        {"client_id": "client-1", "pin": "nope"},
        {"client_id": "client-1", "origin": "http://worker.example.com"},
    ],
)
def test_configure_live_refuses_incomplete_or_unsafe_input(tmp_path, kwargs):
    kwargs = dict(kwargs)
    origin = kwargs.pop("origin", "https://worker.example.com")
    with pytest.raises(LiveConfigError):
        live_worker.configure_live(origin, tmp_path, parse_caps(), **kwargs)


def test_origin_resolution(monkeypatch):
    monkeypatch.delenv("CLOUD_SHELL", raising=False)
    monkeypatch.delenv("PUBLIC_ORIGIN", raising=False)
    assert live_worker.resolve_origin() == ("http://localhost:8000", False)
    monkeypatch.setenv("PUBLIC_ORIGIN", "https://stable.example.com/")
    assert live_worker.resolve_origin() == ("https://stable.example.com", False)
    monkeypatch.setenv("CLOUD_SHELL", "true")
    monkeypatch.setenv("WEB_HOST", "cs-1.cs-region.cloudshell.dev")
    assert live_worker.resolve_origin() == ("https://8000-cs-1.cs-region.cloudshell.dev", True)


def test_launcher_requires_an_explicit_acknowledgement(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    with pytest.raises(SetupError):
        live_worker.main(accept=False)


# --- preflight ----------------------------------------------------------------


def test_preflight_blocks_an_observe_only_configuration(tmp_path):
    cfg = Settings(
        deriv_mode="pkce",
        deriv_client_id="client-1",
        deriv_demo_only=True,
        execution_mode="off",
        public_origin="https://worker.example.com",
        meridian_home=str(tmp_path),
    )
    report = check_live_readiness.evaluate(cfg)
    assert not report.ok
    assert any("EXECUTION_MODE" in f for f in report.failures)
    assert any("DERIV_DEMO_ONLY" in f for f in report.failures)


def test_preflight_blocks_an_empty_allowlist_and_flags_temporary_storage(tmp_path):
    cfg = settings(tmp_path, meridian_accounts=())
    report = check_live_readiness.evaluate(cfg)
    assert any("MERIDIAN_ACCOUNTS is empty" in f for f in report.failures)
    assert any("temporary storage" in w for w in report.warnings)


def test_preflight_accepts_a_bounded_pinned_live_config(tmp_path):
    cfg = settings(tmp_path, meridian_model_hash="b4" * 32)
    report = check_live_readiness.evaluate(cfg)
    assert report.ok, report.failures
    assert any("pinned in configuration" in line for line in report.lines)


def test_preflight_reports_the_approval_file_instead_of_failing(tmp_path):
    report = check_live_readiness.evaluate(settings(tmp_path))
    assert report.ok, report.failures
    path = pin_path(tmp_path, "CR2")
    assert any(path.name in line for line in report.lines)
    assert any("No model approval for CR2" in w for w in report.warnings)


def test_preflight_refuses_a_malformed_approval_file(tmp_path):
    pin_path(tmp_path, "CR2").write_text("NOT-A-HASH\n")
    report = check_live_readiness.evaluate(settings(tmp_path))
    assert not report.ok
    assert any("invalid" in f for f in report.failures)


def test_preflight_exit_codes(tmp_path, monkeypatch, capsys):
    env = tmp_path / "live.env"
    env.write_text(
        "PUBLIC_ORIGIN=https://worker.example.com\n"
        "DERIV_MODE=pkce\nDERIV_CLIENT_ID=client-1\nDERIV_DEMO_ONLY=false\n"
        "EXECUTION_MODE=real\nMERIDIAN_ACCOUNTS=CR2\n"
        f"MERIDIAN_HOME={tmp_path}\nMERIDIAN_MODEL_HASH={'b4' * 32}\n"
    )
    for key in ("EXECUTION_MODE", "DERIV_MODE", "DERIV_CLIENT_ID", "MERIDIAN_ACCOUNTS"):
        monkeypatch.delenv(key, raising=False)
    assert check_live_readiness.main(["--env", str(env)]) == 2
    assert check_live_readiness.main(["--env", str(env), "--accept-real-risk"]) == 0
    assert "LIVE READY" in capsys.readouterr().out
    assert check_live_readiness.main(["--env", str(tmp_path / "missing.env")]) == 1
