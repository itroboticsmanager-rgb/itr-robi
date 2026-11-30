"""«Екран вимкнено», а стійка працює, і приховане меню персоналу (D-071)."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime

import pytest

from robi.config import Config
from robi.events import Command, CommandKind, CommandStatus
from robi.hardware.system import FakeSystemControls
from robi.screen import DARK_BRIGHTNESS, ScreenControl
from robi.service_menu import LOCK_S, MAX_FAILS, PinHash, ServiceMenuGate
from robi.settings import KioskSettings, SettingsSet, _set_from

WEEK = {d: ["08:00", "21:00"] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
MON_NOON = datetime(2026, 11, 30, 12, 0)
MON_NIGHT = datetime(2026, 11, 30, 23, 0)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# -- ScreenControl -----------------------------------------------------------

def test_schedule_off_is_dark_only_after_hours():
    settings = KioskSettings.from_dict({"schedule_enabled": True, "schedule": WEEK, "after_hours": "off"})
    assert settings.effective(MON_NOON).screen_off is False
    night = settings.effective(MON_NIGHT)
    assert night.screen_off is True and night.sleeping is False


def test_manual_off_lasts_until_the_next_schedule_boundary():
    screen = ScreenControl(clock=Clock())
    screen.set_manual("off", open_now=True)
    assert screen.dark(open_now=True, schedule_dark=False)
    # Закриття: ручне рішення вичерпане, далі розклад («як удень» — світло).
    assert not screen.dark(open_now=False, schedule_dark=False)
    assert screen.manual == "auto"


def test_manual_on_overrides_the_schedule_until_opening():
    screen = ScreenControl(clock=Clock())
    screen.set_manual("on", open_now=False)
    assert not screen.dark(open_now=False, schedule_dark=True)
    assert screen.dark(open_now=True, schedule_dark=True)  # абсурдно, але межа пройдена — знову розклад


def test_touch_wakes_for_the_idle_timeout_then_dark_again():
    clock = Clock()
    screen = ScreenControl(clock=clock)
    screen.set_manual("off", open_now=True)
    screen.wake(45)
    assert not screen.dark(open_now=True, schedule_dark=False)
    assert screen.wanted_dark(open_now=True, schedule_dark=False)
    clock.t += 46
    assert screen.dark(open_now=True, schedule_dark=False)


def test_manual_off_cancels_a_pending_wake():
    clock = Clock()
    screen = ScreenControl(clock=clock)
    screen.wake(300)
    screen.set_manual("off", open_now=True)
    assert screen.dark(open_now=True, schedule_dark=False)


def test_manual_decision_survives_a_restart(tmp_path):
    ScreenControl(tmp_path).set_manual("off", open_now=False)
    assert ScreenControl(tmp_path).manual == "off"
    ScreenControl(tmp_path).set_manual("auto", open_now=False)
    assert not (tmp_path / "screen.json").exists()


def test_broken_file_is_ignored(tmp_path):
    (tmp_path / "screen.json").write_text("{nope", encoding="utf-8")
    assert ScreenControl(tmp_path).manual == "auto"


def test_unknown_state_is_refused():
    with pytest.raises(ValueError):
        ScreenControl().set_manual("dim", open_now=True)


# -- PIN ---------------------------------------------------------------------

def _hash(pin: str, salt: str = "a1b2") -> PinHash:
    return PinHash(salt, hashlib.sha256((salt + pin).encode()).hexdigest())


def test_pin_hash_matches_the_crm_formula():
    # Те саме, що hashTeacherPin у CRM: SHA-256(сіль + PIN), hex малими.
    assert _hash("123456").matches("123456")
    assert not _hash("123456").matches("654321")


def test_pin_hash_parse_rejects_garbage():
    assert PinHash.parse(None) is None
    assert PinHash.parse({"salt": "x", "sha256": "XYZ"}) is None
    ok = PinHash.parse({"salt": "x", "sha256": "a" * 64})
    assert ok == PinHash("x", "a" * 64)


def test_settings_set_carries_the_pin_and_a_bad_pin_does_not_reject_the_set():
    good = _set_from({"revision": 3, "settings": {}, "teacher_pin": {"salt": "s", "sha256": "b" * 64}})
    assert good.teacher_pin == PinHash("s", "b" * 64)
    bad = _set_from({"revision": 3, "settings": {"brightness": 40}, "teacher_pin": "1234"})
    assert bad.teacher_pin is None and bad.settings.brightness == 40


def test_gate_without_pin_never_opens():
    token, reason = ServiceMenuGate().login("123456", None)
    assert token is None and reason == "pin_not_set"


def test_gate_locks_after_repeated_failures():
    clock = Clock()
    gate = ServiceMenuGate(clock=clock)
    expected = _hash("123456")
    for _ in range(MAX_FAILS - 1):
        assert gate.login("000000", expected) == (None, "wrong_pin")
    assert gate.login("000000", expected) == (None, "locked")
    # Навіть правильний PIN під час паузи не пускає.
    assert gate.login("123456", expected) == (None, "locked")
    clock.t += LOCK_S + 1
    token, reason = gate.login("123456", expected)
    assert token and reason == ""


def test_session_expires_and_logout_closes_it():
    clock = Clock()
    gate = ServiceMenuGate(clock=clock)
    token, _ = gate.login("123456", _hash("123456"))
    assert gate.check(token)
    assert not gate.check("other")
    clock.t += 1000
    assert not gate.check(token)
    token, _ = gate.login("123456", _hash("123456"))
    gate.logout()
    assert not gate.check(token)


# -- служба ------------------------------------------------------------------

def _app(tmp_path, web: bool = True):
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    from robi.bootstrap import App

    cfg = Config.from_dict({
        "device_id": "robi-1", "site": "kyiv",
        "crm": {"enabled": False},
        "features": {"camera": False},
        "web": {"enabled": web, "port": 0},
        "settings": {"cache_dir": str(tmp_path)},
    })
    return App(cfg, headless=True, system=FakeSystemControls())


def test_screen_command_turns_the_backlight_down_and_restores_it(tmp_path):
    app = _app(tmp_path)
    app.system.current_brightness = 65
    result = app.accept_command(Command(CommandKind.SCREEN, "screen-abc123-0a0b0c", {"state": "off"}))
    assert result.status is CommandStatus.ACCEPTED
    app._apply_settings(now=MON_NOON)
    assert app.system.brightness[-1] == DARK_BRIGHTNESS
    assert app._settings_report.endswith("screen=dark")

    app.accept_command(Command(CommandKind.SCREEN, "screen-abc123-0a0b0d", {"state": "on"}))
    app._apply_settings(now=MON_NOON)
    # CRM яскравістю не керує — повертаємо ту, що була на планшеті.
    assert app.system.brightness[-1] == 65
    assert app._settings_report.endswith("screen=lit")


def test_managed_brightness_comes_back_from_the_settings(tmp_path):
    app = _app(tmp_path)
    app._settings_set = SettingsSet(1, KioskSettings(manage_display=True, brightness=55))
    app.set_screen("off")
    app._apply_settings(now=MON_NOON)
    assert app.system.brightness[-1] == DARK_BRIGHTNESS
    app.set_screen("auto")
    app._apply_settings(now=MON_NOON)
    assert app.system.brightness[-1] == 55


def test_screen_command_validates_the_state(tmp_path):
    app = _app(tmp_path)
    result = app.accept_command(Command(CommandKind.SCREEN, "screen-abc123-0a0b0c", {"state": "dim"}))
    assert result.status is CommandStatus.REJECTED and result.reason == "bad_state"
    bare = _app(tmp_path, web=False)
    result = bare.accept_command(Command(CommandKind.SCREEN, "screen-abc123-0a0b0d", {"state": "off"}))
    assert result.status is CommandStatus.REJECTED


def test_web_snapshot_and_touch_wake(tmp_path):
    app = _app(tmp_path)
    app.set_screen("off")
    app._publish_web()
    settings = app._web_snapshot()["settings"]
    assert settings["screen_off"] is True and settings["screen_wanted_off"] is True

    assert app._web_action({"action": "awake"}) == {"ok": True}
    app._publish_web()
    settings = app._web_snapshot()["settings"]
    assert settings["screen_off"] is False and settings["screen_wanted_off"] is True


def test_awake_does_nothing_when_the_screen_is_meant_to_be_lit(tmp_path):
    app = _app(tmp_path)
    app._web_action({"action": "awake"})
    assert app.screen_power._awake_until == 0.0


def test_service_menu_flow(tmp_path):
    app = _app(tmp_path)
    assert app._web_action({"action": "service_login", "pin": "123456"}) == {"ok": False, "reason": "pin_not_set"}
    app._settings_set = SettingsSet(1, KioskSettings(), _hash("123456"))
    assert app._web_action({"action": "service_login", "pin": "111111"})["reason"] == "wrong_pin"
    login = app._web_action({"action": "service_login", "pin": "123456"})
    assert login["ok"] and login["status"]["screen"] == "auto"
    session = login["session"]
    assert app._web_action({"action": "service", "op": "status", "session": "nope"})["reason"] == "session"
    assert app._web_action({"action": "service", "op": "screen_off", "session": session}) == {"ok": True}
    assert app.screen_power.manual == "off"
    # Дія закриває сеанс: наступну людину біля стійки PIN спитають знову.
    assert app._web_action({"action": "service", "op": "restart", "session": session})["reason"] == "session"
    assert app._restart_due is None


def test_service_menu_restart(tmp_path):
    app = _app(tmp_path)
    app._settings_set = SettingsSet(1, KioskSettings(), _hash("123456"))
    session = app._web_action({"action": "service_login", "pin": "123456"})["session"]
    assert app._web_action({"action": "service", "op": "restart", "session": session}) == {"ok": True}
    assert app._restart_due is not None
