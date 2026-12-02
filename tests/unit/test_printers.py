"""3D-принтери (D-070): протокол MQTT, звіти Bambu, події друку, менеджер.

Справжнього принтера тут немає: MQTT перевіряється байт у байт за специфікацією
3.1.1, а менеджер — проти фейкового з'єднання, що віддає записані звіти.
"""

from __future__ import annotations

import json
import queue
import threading
import time

import pytest

from robi.config import Config, ConfigError
from robi.events import Command, CommandKind, CommandStatus
from robi.integration.crm import CrmClient
from robi.printers import bambu
from robi.printers.camera import auth_packet, jpeg_size
from robi.printers.discovery import candidate_hosts, cert_common_name, discover
from robi.printers.manager import PrinterConfig, PrintersManager, is_private_ipv4, parse_config
from robi.printers.mqtt import (
    Message,
    MqttError,
    build_connect,
    build_publish,
    build_subscribe,
    encode_length,
    parse_publish,
    take_packet,
)

# -- MQTT -----------------------------------------------------------------------


def test_remaining_length_matches_spec_examples():
    # Приклади з MQTT 3.1.1, табл. 2.4.
    assert encode_length(0) == b"\x00"
    assert encode_length(127) == b"\x7f"
    assert encode_length(128) == b"\x80\x01"
    assert encode_length(16_383) == b"\xff\x7f"
    assert encode_length(16_384) == b"\x80\x80\x01"
    with pytest.raises(ValueError):
        encode_length(268_435_456)


def test_connect_packet_layout():
    packet = build_connect("robi-1", "bblp", "12345678", 30)
    assert packet[0] == 0x10
    body = packet[2:]
    assert body[:6] == b"\x00\x04MQTT"
    assert body[6] == 4  # рівень протоколу 3.1.1
    assert body[7] == 0xC2  # ім'я + пароль + чиста сесія
    assert body[8:10] == (30).to_bytes(2, "big")
    assert body.endswith(b"\x00\x04bblp\x00\x0812345678")


def test_subscribe_has_mandatory_flags():
    packet = build_subscribe(1, "device/SN/report")
    assert packet[0] == 0x82
    assert packet.endswith(b"device/SN/report\x00")


def test_publish_roundtrip_through_buffer_in_pieces():
    packet = build_publish("device/SN/report", b'{"print":{}}')
    buffer = bytearray(packet[:3])
    assert take_packet(buffer) is None  # пакет ще не весь
    buffer.extend(packet[3:] + b"\xd0\x00")  # + PINGRESP одразу за ним
    kind, flags, body = take_packet(buffer)
    assert kind == 3
    assert parse_publish(flags, body) == ("device/SN/report", b'{"print":{}}')
    assert take_packet(buffer) == (13, 0, b"")
    assert buffer == bytearray()


def test_garbage_length_is_rejected():
    with pytest.raises(MqttError):
        take_packet(bytearray(b"\x30\xff\xff\xff\xff\x01"))


# -- звіти Bambu --------------------------------------------------------------------

RUNNING = {
    "gcode_state": "RUNNING",
    "mc_percent": 42,
    "mc_remaining_time": 75,
    "layer_num": 120,
    "total_layer_num": 300,
    "nozzle_temper": 219.53,
    "nozzle_target_temper": 220,
    "bed_temper": 64.81,
    "bed_target_temper": 65,
    "subtask_name": "robi_brelok",
    "gcode_start_time": "1764400000",
    "spd_lvl": 2,
    "lights_report": [{"node": "chamber_light", "mode": "on"}],
    "print_error": 0,
    "hms": [],
    "wifi_signal": "-52dBm",
}


def test_delta_merge_keeps_unchanged_fields():
    state = bambu.merge({}, dict(RUNNING))
    bambu.merge(state, {"mc_percent": 43, "lights_report": [{"node": "chamber_light", "mode": "off"}]})
    assert state["mc_percent"] == 43
    assert state["layer_num"] == 120
    assert bambu.live(1, state, online=True, link_error="", updated_at_ms=1)["light_on"] is False


def test_live_snapshot_matches_relay_limits():
    snapshot = bambu.live(7, dict(RUNNING), online=True, link_error="", updated_at_ms=123)
    assert snapshot == {
        "printer_id": 7,
        "online": True,
        "link_error": "",
        "state": "running",
        "percent": 42,
        "remaining_min": 75,
        "layer": 120,
        "total_layers": 300,
        "nozzle": 219.5,
        "nozzle_target": 220.0,
        "bed": 64.8,
        "bed_target": 65.0,
        "job_name": "robi_brelok",
        "speed_level": 2,
        "light_on": True,
        "print_error": 0,
        "hms": [],
        "wifi_dbm": -52,
        "updated_at": 123,
    }


def test_out_of_range_values_become_none_not_garbage():
    # ws-server відкидає ВЕСЬ звіт за одне погане поле, тож тут — None.
    report = {"gcode_state": "WEIRD", "mc_percent": 250, "nozzle_temper": "nan", "spd_lvl": True, "wifi_signal": "погано"}
    snapshot = bambu.live(1, report, online=True, link_error="", updated_at_ms=1)
    assert snapshot["state"] == "unknown"
    assert snapshot["percent"] is None
    assert snapshot["nozzle"] is None
    assert snapshot["speed_level"] is None
    assert snapshot["wifi_dbm"] is None


def test_hms_and_error_codes_formatted_like_printer_screen():
    assert bambu.hms_code(0x03000100, 0x00010007) == "0300_0100_0001_0007"
    assert bambu.print_error_code(0x0300400C) == "0300_400C"


def test_job_key_is_stable_and_safe():
    key = bambu.job_key({"gcode_start_time": "1764400000", "subtask_name": "Мій робот (v2).3mf"})
    assert key.startswith("1764400000|")
    assert all(ch.isascii() and (ch.isalnum() or ch in "._-|") for ch in key)
    assert bambu.job_key({"task_id": "0", "subtask_name": "x"}) == "n|x"
    assert bambu.job_key({"task_id": "42", "subtask_name": "x"}) == "t42|x"


# -- події друку ------------------------------------------------------------------------

START = 1_764_400_000


def report(state, **extra):
    return {"gcode_state": state, "gcode_start_time": str(START), "subtask_name": "robi", **extra}


def kinds(events):
    return [e["kind"] for e in events]


def test_full_print_gives_started_then_finished_once():
    tracker = bambu.JobTracker()
    assert kinds(tracker.update(report("IDLE"), START - 10)) == []
    assert kinds(tracker.update(report("RUNNING"), START + 5)) == ["started"]
    assert kinds(tracker.update(report("RUNNING"), START + 60)) == []
    finished = tracker.update(report("FINISH"), START + 95 * 60)
    assert kinds(finished) == ["finished"]
    assert finished[0]["duration_min"] == 95
    assert kinds(tracker.update(report("FINISH"), START + 96 * 60)) == []


def test_old_finish_seen_after_restart_is_not_news():
    tracker = bambu.JobTracker()
    assert tracker.update(report("FINISH"), START + 3 * 24 * 3600) == []


def test_recent_finish_seen_after_restart_is_reported():
    # Стійка була вимкнена саме тоді, коли друк скінчився.
    tracker = bambu.JobTracker()
    assert kinds(tracker.update(report("FINISH"), START + 2 * 3600)) == ["finished"]


def test_stop_from_crm_does_not_report_failure():
    tracker = bambu.JobTracker()
    tracker.update(report("RUNNING"), START + 5)
    tracker.stopped_by_command(bambu.job_key(report("RUNNING")))
    assert tracker.update(report("FAILED"), START + 600) == []


def test_error_while_printing_reported_once_per_code():
    tracker = bambu.JobTracker()
    tracker.update(report("RUNNING"), START + 5)
    paused = report("PAUSE", print_error=0x07008011)
    events = tracker.update(paused, START + 100)
    assert kinds(events) == ["error"]
    assert events[0]["error_code"] == "0700_8011"
    assert tracker.update(paused, START + 110) == []
    failed = tracker.update(report("FAILED"), START + 200)
    assert kinds(failed) == ["failed"]


def test_print_without_ids_gets_own_key_and_duration():
    # Друк із екрана принтера: ні часу старту, ні task_id — лише назва файлу.
    bare = lambda state: {"gcode_state": state, "subtask_name": "robi.3mf", "task_id": "0"}
    tracker = bambu.JobTracker()
    first = tracker.update(bare("RUNNING"), 1000)
    assert kinds(first) == ["started"]
    done = tracker.update(bare("FINISH"), 1000 + 50 * 60)
    assert kinds(done) == ["finished"] and done[0]["duration_min"] == 50
    # Той самий файл ще раз — це новий друк, а не повтор події.
    again = tracker.update(bare("RUNNING"), 5000)
    assert kinds(again) == ["started"] and again[0]["job_key"] != first[0]["job_key"]
    assert kinds(tracker.update(bare("FINISH"), 5000 + 600)) == ["finished"]


def test_bare_finish_seen_after_restart_is_not_news():
    tracker = bambu.JobTracker()
    assert tracker.update({"gcode_state": "FINISH", "subtask_name": "robi"}, 1000) == []


def test_stop_from_crm_on_bare_print_is_not_failure():
    bare = lambda state: {"gcode_state": state, "subtask_name": "robi"}
    tracker = bambu.JobTracker()
    tracker.update(bare("RUNNING"), 1000)
    tracker.stopped_by_command(tracker.current_key(bare("RUNNING")))
    assert tracker.update(bare("FAILED"), 1300) == []


def test_new_print_announced_while_still_finish_is_not_finished():
    # Як на проді 29.11: принтер спершу шле нову назву, а стан ще FINISH.
    bare = lambda name, state: {"gcode_state": state, "subtask_name": name}
    tracker = bambu.JobTracker()
    assert kinds(tracker.update(bare("A.3mf", "RUNNING"), 1000)) == ["started"]
    assert kinds(tracker.update(bare("A.3mf", "FINISH"), 2000)) == ["finished"]
    assert tracker.update(bare("B.3mf", "FINISH"), 2100) == []
    assert kinds(tracker.update(bare("B.3mf", "RUNNING"), 2105)) == ["started"]
    # Те саме для друку з task_id (з Bambu Studio).
    studio = lambda task, state: {"gcode_state": state, "subtask_name": "x", "task_id": task}
    tracker = bambu.JobTracker()
    tracker.update(studio("11", "RUNNING"), 1000)
    tracker.update(studio("11", "FINISH"), 2000)
    assert tracker.update(studio("12", "FINISH"), 2100) == []


def test_burst_of_error_codes_is_one_event():
    # Як на F-18: закінчився пластик — чотири коди за дві хвилини.
    tracker = bambu.JobTracker()
    run = lambda **extra: {"gcode_state": "RUNNING", "subtask_name": "owl", **extra}
    tracker.update(run(), 1000)
    first = tracker.update(run(print_error=0x07FF8010), 1100)
    assert kinds(first) == ["error"] and first[0]["error_code"] == "07FF_8010" and first[0]["error_count"] == 1
    hms = [{"attr": 0x12FF8000, "code": 0x00020001}]
    assert tracker.update(run(print_error=0x07FF8010, hms=hms), 1104) == []
    assert tracker.update({"gcode_state": "PAUSE", "subtask_name": "owl", "print_error": 0x07FF8007, "hms": hms}, 1180) == []
    # Помилки прибрали, друк пішов далі, потім нова — це вже новий епізод.
    tracker.update(run(), 1300)
    again = tracker.update(run(print_error=0x0300400C), 1400)
    assert kinds(again) == ["error"]


def test_tracker_survives_kiosk_restart():
    bare = lambda state: {"gcode_state": state, "subtask_name": "dove.stl"}
    before = bambu.JobTracker()
    assert kinds(before.update(bare("RUNNING"), 1000)) == ["started"]
    saved = json.loads(json.dumps(before.export()))
    after = bambu.JobTracker()
    after.restore(saved)
    assert after.update(bare("RUNNING"), 5000) == []  # той самий друк — без повторного «почав»
    done = after.update(bare("FINISH"), 7000)
    assert kinds(done) == ["finished"] and done[0]["duration_min"] == 100


# -- команди ---------------------------------------------------------------------------


def test_command_payloads():
    seq = bambu.Sequence()
    assert json.loads(bambu.command_payload("pause", seq)) == {"print": {"sequence_id": "1", "command": "pause", "param": ""}}
    light = json.loads(bambu.command_payload("light_off", seq))["system"]
    assert light["command"] == "ledctrl" and light["led_mode"] == "off" and light["sequence_id"] == "2"
    assert json.loads(bambu.pushall(seq))["pushing"]["command"] == "pushall"
    with pytest.raises(ValueError):
        bambu.command_payload("format_sd", seq)


def test_actions_checked_against_state():
    assert bambu.check_action("pause", "running") == ""
    assert bambu.check_action("pause", "idle") == "not_printing"
    assert bambu.check_action("resume", "pause") == ""
    assert bambu.check_action("stop", "finish") == "not_printing"
    assert bambu.check_action("light_on", "idle") == ""
    assert bambu.check_action("rm -rf", "idle") == "bad_action"


# -- камера ----------------------------------------------------------------------------


def test_camera_auth_packet_layout():
    packet = auth_packet("12345678")
    assert len(packet) == 80
    assert packet[:16] == bytes.fromhex("40000000003000000000000000000000")
    assert packet[16:20] == b"bblp" and packet[48:56] == b"12345678"


def test_jpeg_size_reads_sof():
    sof = b"\xff\xc0\x00\x11\x08\x02\xd0\x05\x00\x03" + b"\x00" * 9
    data = b"\xff\xd8\xff\xe0\x00\x04\x00\x00" + sof + b"\xff\xd9"
    assert jpeg_size(data) == (1280, 720)
    assert jpeg_size(b"not a jpeg") is None


# -- список із CRM ----------------------------------------------------------------------


def test_device_refuses_printer_outside_school_network():
    assert is_private_ipv4("192.168.31.50")
    assert not is_private_ipv4("8.8.8.8")
    assert not is_private_ipv4("127.0.0.1")
    parsed = parse_config({"printers": [
        {"id": 1, "name": "A", "model": "a1_mini", "host": "192.168.31.50", "serial": "SN1", "access_code": "12345678"},
        {"id": 2, "name": "B", "model": "a1", "host": "93.184.216.34", "serial": "SN2", "access_code": "12345678"},
        {"id": 3, "name": "C", "model": "a1", "host": "192.168.31.51", "serial": "SN3", "access_code": "bad code"},
    ]})
    assert [p.id for p in parsed] == [1]
    assert parse_config({"error": "x"}) is None


def test_printers_config_section():
    cfg = Config.from_dict({"printers": {"enabled": True, "url": "https://crm.example/api/device/printers"}})
    assert cfg.printers.enabled and cfg.printers.refresh_s == 300.0
    with pytest.raises(ConfigError):
        Config.from_dict({"printers": {"enabled": True, "url": "http://crm.example/x"}})


def test_crm_client_routes_printer_events_without_command():
    seen = []
    client = CrmClient("ws://x", "robi", on_signal=lambda e: seen.append(("signal", e)), on_event=lambda e, d: seen.append((e, d)))
    assert client._parse(json.dumps({"event": "printers.changed", "data": {}})) is None
    assert client._parse(json.dumps({"event": "printers.viewers", "data": {"count": 2}})) is None
    command = client._parse(json.dumps({"event": "command.printer", "data": {"command_id": "printer-1", "payload": {"printer_id": 1, "action": "pause"}}}))
    assert seen == [("signal", "printers.changed"), ("printers.viewers", {"count": 2})]
    assert command.kind is CommandKind.PRINTER


# -- менеджер проти фейкового принтера ------------------------------------------------------


class FakeConnection:
    """MQTT-з'єднання, що віддає записані звіти й пам'ятає публікації."""

    instances: list["FakeConnection"] = []
    reports: list[dict] = []
    fail_with: str | None = None
    dead_hosts: set[str] = set()

    def __init__(self, host, port, username, password, client_id, **_):
        self.host, self.password = host, password
        self.published: list[tuple[str, dict]] = []
        self.subscribed: list[str] = []
        self._queue = list(FakeConnection.reports)
        FakeConnection.instances.append(self)

    def connect(self):
        if FakeConnection.fail_with:
            raise MqttError(FakeConnection.fail_with)
        if self.host in FakeConnection.dead_hosts:
            raise MqttError("timeout")

    def subscribe(self, topic):
        self.subscribed.append(topic)

    def publish(self, topic, payload):
        self.published.append((topic, json.loads(payload)))

    def poll(self, wait):
        if self._queue:
            return Message("device/SN1/report", json.dumps({"print": self._queue.pop(0)}).encode())
        time.sleep(0.01)
        return None

    def close(self):
        pass


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def manager(tmp_path, monkeypatch):
    FakeConnection.instances = []
    FakeConnection.reports = [dict(RUNNING, gcode_start_time=str(int(time.time()) - 60))]
    FakeConnection.fail_with = None
    sent: "queue.Queue[dict]" = queue.Queue()
    events: list[dict] = []
    m = PrintersManager(
        config_url="",
        events_url="https://crm.example/api/device/printers/events",
        secret=lambda: "secret-secret-secret",
        send=sent.put,
        link_connected=lambda: True,
        cache_dir=str(tmp_path),
        connection_factory=FakeConnection,
        camera_grab=lambda host, code: None,
    )
    monkeypatch.setattr(m, "_post_event", lambda event: events.append(event) or "ok")
    m._apply_config([PrinterConfig(1, "A1 mini №1", "a1_mini", "192.168.31.50", "SN1", "12345678", True)])
    for target in (m._status_forever, m._events_forever):
        threading.Thread(target=target, daemon=True).start()
    yield m, sent, events
    m.stop()


def test_manager_connects_streams_status_and_reports_start(manager):
    m, sent, events = manager
    assert wait_for(lambda: FakeConnection.instances and FakeConnection.instances[0].published)
    connection = FakeConnection.instances[0]
    assert connection.subscribed == ["device/SN1/report"]
    assert connection.published[0][1]["pushing"]["command"] == "pushall"

    status = sent.get(timeout=3)
    assert status["type"] == "printers.status"
    assert wait_for(lambda: m._printers[1].online and bambu.state_of(m._printers[1].report) == "running")
    assert wait_for(lambda: [e["kind"] for e in events] == ["started"])
    assert events[0]["printer_id"] == 1


def test_manager_command_reaches_printer(manager):
    m, _sent, _events = manager
    assert wait_for(lambda: m._printers[1].online and bambu.state_of(m._printers[1].report) == "running")
    assert m.command({"printer_id": 1, "action": "pause"}) == (True, "")
    assert wait_for(lambda: any(p.get("print", {}).get("command") == "pause" for _, p in FakeConnection.instances[-1].published))
    assert m.command({"printer_id": 1, "action": "resume"}) == (False, "not_printing")
    assert m.command({"printer_id": 99, "action": "pause"}) == (False, "unknown_printer")


def test_app_rejects_printer_command_when_module_off():
    from robi.bootstrap import App

    app = App(Config.from_dict({"crm": {"enabled": False}}), headless=True)
    try:
        result = app.accept_command(Command(CommandKind.PRINTER, "printer-1", {"printer_id": 1, "action": "pause"}))
        assert (result.status, result.reason) == (CommandStatus.REJECTED, "printers_disabled")
    finally:
        app.shutdown()


def test_manager_reports_auth_failure(tmp_path):
    FakeConnection.instances = []
    FakeConnection.fail_with = "auth"
    m = PrintersManager(
        config_url="", events_url="", secret=lambda: "", send=lambda _m: None, link_connected=lambda: True,
        connection_factory=FakeConnection, camera_grab=lambda h, c: None,
    )
    try:
        m._apply_config([PrinterConfig(1, "A", "a1", "192.168.31.50", "SN1", "12345678", True)])
        assert wait_for(lambda: m._printers[1].link_error == "auth")
        assert m.command({"printer_id": 1, "action": "light_on"}) == (False, "printer_offline")
        snapshot = m._printers[1].snapshot()
        assert snapshot["online"] is False and snapshot["link_error"] == "auth"
    finally:
        m.stop()
        FakeConnection.fail_with = None


# -- пошук принтера за серійником (роутер видав іншу адресу) ---------------------------


def _cn(value: str) -> bytes:
    data = value.encode()
    return b"\x31\x10\x30\x0e\x06\x03\x55\x04\x03\x0c" + bytes([len(data)]) + data


def test_common_name_is_subject_not_issuer():
    # Видавець (BBL CA) іде в сертифікаті раніше за суб'єкта — потрібен останній CN.
    der = b"\x30\x82\x01\x00" + _cn("BBL Device CA N2-V2") + b"\x17\x0d" + b"0" * 13 + _cn("0309DA4B0803595")
    assert cert_common_name(der) == "0309DA4B0803595"
    assert cert_common_name(b"no certificate here") == ""


def test_candidate_hosts_only_private_slash24_once():
    hosts = candidate_hosts(["192.168.31.125", "192.168.31.222", "8.8.8.8", "bad", "127.0.0.1"])
    assert len(hosts) == 254
    assert hosts[0] == "192.168.31.1" and hosts[-1] == "192.168.31.254"


def test_discover_maps_serials_to_hosts_and_ignores_others():
    seen = {"192.168.31.56": "0309DA4A2101237", "192.168.31.125": "0309DA4B0803595", "192.168.31.1": "XIAOQIANG"}
    found = discover(["0309DA4B0803595", "0309da4a2101237", "MISSING"], ["192.168.31.10"],
                     probe_fn=lambda host: seen.get(host, ""), workers=8)
    assert found == {"0309DA4B0803595": "192.168.31.125", "0309DA4A2101237": "192.168.31.56"}
    assert discover([], ["192.168.31.10"], probe_fn=lambda h: "X") == {}


def test_manager_follows_printer_to_new_address(tmp_path):
    FakeConnection.instances = []
    FakeConnection.reports = []
    FakeConnection.fail_with = None
    FakeConnection.dead_hosts = {"192.168.31.50"}
    posted: list[tuple] = []
    calls: list[tuple] = []

    def fake_discover(serials, seeds):
        calls.append((list(serials), list(seeds)))
        return {"SN1": "192.168.31.60"}

    m = PrintersManager(
        config_url="", events_url="", secret=lambda: "secret-secret-secret", send=lambda _m: None,
        link_connected=lambda: True, connection_factory=FakeConnection, camera_grab=lambda h, c: None,
        discover=fake_discover, local_ips=lambda: ["192.168.31.222"],
    )
    m._post_host = lambda pid, serial, host: posted.append((pid, serial, host)) or "ok"
    old = PrinterConfig(1, "F-22", "a1_mini", "192.168.31.50", "SN1", "12345678", True)
    try:
        m._apply_config([old])
        assert wait_for(lambda: m._printers[1].link_error == "timeout")
        # Невдачі поспіль накопичуються з backoff; тут — одразу поріг.
        with m._printers[1].lock:
            m._printers[1].failures = 3
        assert m.discover_now() == {"SN1": "192.168.31.60"}
        assert calls[0][0] == ["SN1"] and "192.168.31.222" in calls[0][1]
        assert posted == [(1, "SN1", "192.168.31.60")]
        assert m._printers[1].config.host == "192.168.31.60"
        assert wait_for(lambda: m._printers[1].online)

        # CRM ще віддає стару адресу — стійка лишається на знайденій.
        m._apply_config([old])
        assert m._printers[1].config.host == "192.168.31.60"
        # CRM підхопила нову адресу — пам'ять про знайдену більше не потрібна.
        m._apply_config([PrinterConfig(1, "F-22", "a1_mini", "192.168.31.60", "SN1", "12345678", True)])
        assert m._found_hosts == {}
    finally:
        m.stop()
        FakeConnection.dead_hosts = set()


def test_manager_does_not_search_on_wrong_access_code(tmp_path):
    FakeConnection.instances = []
    FakeConnection.fail_with = "auth"
    m = PrintersManager(
        config_url="", events_url="", secret=lambda: "", send=lambda _m: None, link_connected=lambda: True,
        connection_factory=FakeConnection, camera_grab=lambda h, c: None,
        discover=lambda s, seeds: pytest.fail("код доступу пошук не виправить"), local_ips=lambda: [],
    )
    try:
        m._apply_config([PrinterConfig(1, "A", "a1", "192.168.31.50", "SN1", "12345678", True)])
        assert wait_for(lambda: m._printers[1].link_error == "auth")
        with m._printers[1].lock:
            m._printers[1].failures = 5
        assert m.discover_now() == {}
    finally:
        m.stop()
        FakeConnection.fail_with = None
