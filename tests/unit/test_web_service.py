"""Межа між пристроєм і веб-інтерфейсом.

Найважливіше тут — не формат відповіді, а те, що служба не виходить за
петлю й не віддає нічого за межами своєї теки. Пристрій стоїть у холі
школи, тож ці дві властивості перевіряються прямо, а не припускаються.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from robi.config import Config, ConfigError
from robi.content import Content
from robi.mascot_state import MascotState
from robi.state.coordinator import ModeName
from robi.web import LocalWebService, MemoryAsset, MemoryStream, WebServiceError, snapshot

CONTENT = {
    "root": "root",
    "node": [
        {"id": "root", "kind": "menu", "title": "Головна", "items": ["kurs"]},
        {"id": "kurs", "kind": "card", "title": "Робототехніка", "body": "Опис", "price": "1200 грн"},
    ],
}


def _service(tmp_path=None, **kwargs) -> LocalWebService:
    content = Content.from_dict(CONTENT)
    provider = lambda: snapshot(content, MascotState.IDLE, device_id="robi-1", site="kyiv")
    return LocalWebService(provider, port=0, root=str(tmp_path) if tmp_path else "", **kwargs)


def _get(service: LocalWebService, path: str) -> tuple[int, bytes]:
    url = f"http://127.0.0.1:{service.port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_snapshot_carries_content_as_data_not_markup() -> None:
    content = Content.from_dict(CONTENT)
    payload = snapshot(content, MascotState.HAPPY, device_id="robi-1", site="kyiv", revision=3)
    assert payload["revision"] == 3
    assert payload["device"] == {"id": "robi-1", "site": "kyiv"}
    assert payload["mascot"]["state"] == "happy"
    assert payload["content"]["root"] == "root"
    card = next(n for n in payload["content"]["nodes"] if n["id"] == "kurs")
    assert card["title"] == "Робототехніка"
    assert card["price"] == "1200 грн"
    # Вузол лишається набором полів: рендерити його — робота клієнта.
    assert set(card) == {
        "id", "kind", "title", "items", "body", "price", "icon", "image",
        "age_min", "age_max", "duration_months", "highlights", "accent", "media",
    }


def test_snapshot_without_content_is_still_valid() -> None:
    payload = snapshot(None, MascotState.IDLE, device_id="robi-1", site="local")
    assert payload["content"] == {"root": "", "nodes": []}


def test_service_refuses_any_address_beyond_the_loopback() -> None:
    provider = lambda: {}
    for host in ("0.0.0.0", "192.168.1.10", "localhost", ""):
        with pytest.raises(WebServiceError):
            LocalWebService(provider, host=host, port=0)


def test_config_refuses_a_non_loopback_host() -> None:
    raw = {"device_id": "robi-1", "web": {"enabled": True, "host": "0.0.0.0"}}
    with pytest.raises(ConfigError):
        Config.from_dict(raw)


def test_config_keeps_the_service_off_by_default() -> None:
    cfg = Config.from_dict({"device_id": "robi-1"})
    assert cfg.web.enabled is False
    assert cfg.web.host == "127.0.0.1"


def test_service_serves_the_snapshot() -> None:
    with _service() as service:
        status, body = _get(service, "/api/snapshot")
    assert status == 200
    payload = json.loads(body)
    assert payload["mascot"]["state"] == "idle"
    assert payload["device"]["id"] == "robi-1"


def test_health_reports_when_the_page_last_polled() -> None:
    # Наглядач питає /api/health і сам позначку не оновлює: інакше сторінка,
    # з якої Edge пішов, виглядала б живою завдяки самим перевіркам.
    with _service() as service:
        _, body = _get(service, "/api/health")
        health = json.loads(body)
        assert health["ok"] is True and health["page_age_s"] is None
        # Режим екрана — для оновлювача (міняє реліз лише на головній).
        assert "mode" in health
        _get(service, "/api/health")
        assert json.loads(_get(service, "/api/health")[1])["page_age_s"] is None
        _get(service, "/api/snapshot")
        age = json.loads(_get(service, "/api/health")[1])["page_age_s"]
    assert age is not None and 0 <= age < 5


def test_service_serves_files_from_its_own_directory(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<p>Робі</p>", encoding="utf-8")
    with _service(tmp_path) as service:
        root_status, root_body = _get(service, "/")
        named_status, _ = _get(service, "/index.html")
    assert root_status == 200 and "Робі" in root_body.decode("utf-8")
    assert named_status == 200


def test_service_does_not_serve_anything_above_its_directory(tmp_path) -> None:
    secret = tmp_path.parent / "secret.json"
    secret.write_text('{"token": "..."}', encoding="utf-8")
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("ok", encoding="utf-8")
    with _service(root) as service:
        for path in ("/../secret.json", "/..%2fsecret.json", "/web/../../secret.json"):
            status, _ = _get(service, path)
            assert status == 404, path


def test_service_refuses_a_missing_directory(tmp_path) -> None:
    provider = lambda: {}
    with pytest.raises(WebServiceError):
        LocalWebService(provider, port=0, root=str(tmp_path / "absent"))


def test_step_one_reads_and_never_writes() -> None:
    with _service() as service:
        url = f"http://127.0.0.1:{service.port}/api/snapshot"
        request = urllib.request.Request(url, data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(request, timeout=5)
    assert exc.value.code == 405


def test_service_stops_cleanly_and_can_restart() -> None:
    service = _service()
    service.start()
    port = service.port
    assert _get(service, "/api/snapshot")[0] == 200
    service.stop()
    service.stop()  # повторна зупинка не має падати
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/snapshot", timeout=2)


def _app(tmp_path, **web):
    """Кіоск у headless-режимі з увімкненою локальною службою."""
    import os

    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    from robi.bootstrap import App
    from robi.state.coordinator import ModeName  # noqa: F401

    content = tmp_path / "content.toml"
    content.write_text(
        '\n'.join(
            [
                'root = "root"',
                '[[node]]',
                'id = "root"',
                'kind = "menu"',
                'title = "Головна"',
                'items = ["kurs"]',
                '[[node]]',
                'id = "kurs"',
                'kind = "card"',
                'title = "Робототехніка"',
                'body = "Опис"',
            ]
        ),
        encoding="utf-8",
    )
    cfg = Config.from_dict(
        {
            "device_id": "robi-1",
            "site": "kyiv",
            "crm": {"enabled": False},
            "features": {"camera": False},
            "content": {"path": str(content)},
            "web": {"enabled": True, "port": 0, **web},
        }
    )
    return App(cfg, headless=True)


def test_boot_starts_the_service_and_shutdown_stops_it(tmp_path) -> None:
    app = _app(tmp_path)
    app.boot()
    try:
        assert app._web is not None
        status, body = _get(app._web, "/api/snapshot")
        assert status == 200
        payload = json.loads(body)
        # Знімок бере справжній контент і справжній стан маскота кіоску.
        assert payload["device"] == {"id": "robi-1", "site": "kyiv"}
        assert payload["mascot"]["state"] == app.modes[ModeName.MASCOT].face.state.value
        assert {n["id"] for n in payload["content"]["nodes"]} == {"root", "kurs"}
    finally:
        app.shutdown()
    assert app._web is None


def test_service_serves_ephemeral_local_media_without_a_file() -> None:
    frame = b"\xff\xd8scanner-preview\xff\xd9"
    with _service(asset=lambda path: MemoryAsset(frame, "image/jpeg") if path == "/media/scanner/frame.jpg" else None) as service:
        url = f"http://127.0.0.1:{service.port}/media/scanner/frame.jpg"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.read() == frame
            assert response.headers["Content-Type"] == "image/jpeg"
            assert response.headers["Cache-Control"] == "no-store"


def test_service_streams_preview_frames_over_one_connection_until_they_end() -> None:
    frames = [b"\xff\xd8one\xff\xd9", b"\xff\xd8two\xff\xd9"]
    route = "/media/scanner/stream.mjpg"
    with _service(asset=lambda path: MemoryStream(iter(frames)) if path == route else None) as service:
        with urllib.request.urlopen(f"http://127.0.0.1:{service.port}{route}", timeout=5) as response:
            assert response.headers["Content-Type"] == "multipart/x-mixed-replace; boundary=robi-frame"
            assert response.headers["Cache-Control"] == "no-store"
            body = response.read()
    for frame in frames:
        part = f"--robi-frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n"
        assert part.encode("ascii") + frame + b"\r\n" in body


def test_service_stays_off_unless_it_is_switched_on(tmp_path) -> None:
    app = _app(tmp_path)
    app.config.web.enabled = False
    app.boot()
    try:
        assert app._web is None
    finally:
        app.shutdown()


def test_a_busy_port_degrades_the_kiosk_instead_of_killing_it(tmp_path) -> None:
    from robi.state.machine import SystemState

    blocker = _service()
    blocker.start()
    try:
        app = _app(tmp_path, port=blocker.port)
        app.boot()
        try:
            # Кіоск на рецепції корисніший без веб-частини, ніж темний екран.
            assert app._web is None
            assert app.machine.state is SystemState.DEGRADED
        finally:
            app.shutdown()
    finally:
        blocker.stop()


def test_web_input_uses_device_priority_and_never_renews_qr(tmp_path):
    from robi.events import Command, CommandKind, CommandStatus
    app = _app(tmp_path)
    app.boot()
    try:
        result = app._web_action({"action": "menu", "node": "kurs"})
        assert result["ok"]
        token = result["snapshot"]["display"]["token"]
        app.step(.03)
        assert app._current is ModeName.INFO
        assert app.modes[ModeName.INFO].current.id == "kurs"
        cmd = Command(CommandKind.SHOW_QR, "blocked-qr", {"value": "https://example.org/pay"})
        assert app.accept_command(cmd).status is CommandStatus.REJECTED
        assert app._web_action({"action": "activity", "token": token})["ok"]
        assert app._web_snapshot()["display"]["token"] == token
        assert app._web_action({"action": "close", "token": token})["ok"]
        app.step(.03)
        qr = Command(CommandKind.SHOW_QR, "qr-1", {"value": "https://example.org/pay", "duration_ms": 2000})
        assert app.accept_command(qr).status is CommandStatus.ACCEPTED
        app.step(.03)
        display = app._web_snapshot()["display"]
        assert display["mode"] == "qr" and len(display["qr"]) >= 21
        assert "https://" not in json.dumps(display)
        assert not app._web_action({"action": "activity", "token": display["token"]})["ok"]
        assert not app._web_action({"action": "close", "token": token})["ok"]
        # Even a stalled main loop cannot serve an expired payment code.
        app._web_bridge.clock = lambda: app.coordinator.active.expires_at + 1
        expired = app._web_snapshot()["display"]
        assert expired["mode"] == "home" and expired["qr"] is None
    finally:
        app.shutdown()


def test_wifi_action_exposes_the_current_profile_only_while_screen_is_active(tmp_path):
    from robi.wifi import WifiAccess

    class ConnectedWifi:
        def current(self):
            return WifiAccess("ITRobotics Guest", "robot-password", "WPA2PSK")

    app = _app(tmp_path)
    app.wifi = ConnectedWifi()
    app.boot()
    try:
        home = app._web_snapshot()["display"]
        assert "password" not in home and "network" not in home

        result = app._web_action({"action": "wifi"})
        assert result["ok"]
        display = result["snapshot"]["display"]
        assert display["mode"] == "qr" and display["kind"] == "wifi"
        assert display["network"] == "ITRobotics Guest"
        assert display["password"] == "robot-password"
        assert len(display["qr"]) >= 21

        # Even when the main loop stalls, expiry removes both the matrix and
        # the plain-text key from the local endpoint.
        app._web_bridge.clock = lambda: app.coordinator.active.expires_at + 1
        expired = app._web_snapshot()["display"]
        assert expired["mode"] == "home" and expired["qr"] is None
        assert expired["network"] == "" and expired["password"] == ""
    finally:
        app.shutdown()


def test_wifi_action_reports_an_unavailable_key_without_changing_screen(tmp_path):
    from robi.wifi import WifiShareError

    class LockedWifi:
        def current(self):
            raise WifiShareError("permission_denied")

    app = _app(tmp_path)
    app.wifi = LockedWifi()
    app.boot()
    try:
        assert app._web_action({"action": "wifi"}) == {
            "ok": False,
            "reason": "permission_denied",
        }
        assert app._web_snapshot()["display"]["mode"] == "home"
    finally:
        app.shutdown()


def test_scanner_action_owns_camera_exposes_only_local_preview_and_clears_result(tmp_path):
    from robi.hardware.base import Health

    class Scanner:
        available = True
        capturing = False

        def __init__(self):
            self.result = {"value": "4820001234567", "format": "EAN_13"}

        def initialize(self):
            return Health("scanner", True, "fake")

        def set_preview_aspect(self, aspect):
            self.aspect = aspect

        def start_capture(self):
            self.capturing = True

        def stop_capture(self):
            self.capturing = False
            self.result = None

        def shutdown(self):
            self.stop_capture()

        def clear_result(self):
            self.result = None

        def frame(self):
            return b"\xff\xd8preview\xff\xd9" if self.capturing else None

        def snapshot(self):
            return {
                "available": True,
                "active": self.capturing,
                "ready": self.capturing,
                "error": "",
                "result": self.result,
            }

    app = _app(tmp_path)
    app.config.features.scanner = True
    app.scanner = Scanner()
    app.boot()
    try:
        opened = app._web_action({"action": "scanner", "aspect": 0.95})
        assert opened["ok"] and opened["snapshot"]["display"]["mode"] == "scanner"
        assert app.scanner.aspect == 0.95
        token = opened["snapshot"]["display"]["token"]
        # Камера ще не відкрита — потоку немає, і браузер повторить спробу.
        assert _get(app._web, "/media/scanner/stream.mjpg")[0] == 404
        app.step(.03)
        assert app.scanner.capturing
        assert _get(app._web, "/media/scanner/frame.jpg") == (200, b"\xff\xd8preview\xff\xd9")
        assert app._web_snapshot()["display"]["scanner"]["result"]["format"] == "EAN_13"

        again = app._web_action({"action": "scanner_again", "token": token})
        assert again["ok"] and again["snapshot"]["display"]["scanner"]["result"] is None

        app._web_bridge.clock = lambda: app.coordinator.active.expires_at + 1
        expired = app._web_snapshot()["display"]
        assert expired["mode"] == "home" and expired["scanner"] is None
        app._web_bridge.clock = app.clock_fn

        assert app._web_action({"action": "close", "token": token})["ok"]
        app.step(.03)
        assert not app.scanner.capturing
        assert app._web_snapshot()["display"]["mode"] == "home"
    finally:
        app.shutdown()


def test_same_mode_crm_command_enters_new_node_and_rejects_unknown_id(tmp_path):
    from robi.events import Command, CommandKind, CommandStatus
    app = _app(tmp_path)
    app.boot()
    try:
        for command_id, node in [("first", "kurs"), ("second", "root")]:
            cmd = Command(CommandKind.SET_MODE, command_id, {"mode": "info", "node": node})
            assert app.accept_command(cmd).status is CommandStatus.ACCEPTED
            app.step(.03)
            assert app.modes[ModeName.INFO].current.id == node
        unknown = Command(CommandKind.SET_MODE, "bad", {"mode": "info", "node": "missing"})
        assert app.accept_command(unknown).reason == "unknown_node"
        bypass = Command(CommandKind.SET_MODE, "bad-qr", {"mode": "qr", "value": "javascript:alert(1)"})
        assert app.accept_command(bypass).status is CommandStatus.REJECTED
    finally:
        app.shutdown()


def test_removed_workshop_action_cannot_expand_mascot(tmp_path):
    app = _app(tmp_path)
    app.boot()
    try:
        result = app._web_action({"action": "workshop"})
        assert result == {"ok": False, "reason": "unknown_action"}
        app.step(.03)
        assert not app.modes[ModeName.MASCOT].interactive
        assert app._web_snapshot()["display"]["mode"] == "home"
    finally:
        app.shutdown()


def test_service_rejects_cross_origin_inputs_and_foreign_hosts():
    service = LocalWebService(lambda: {}, port=0, action=lambda body: {"ok": True})
    service.start()
    try:
        url = f"http://127.0.0.1:{service.port}/api/action"
        for headers in [
            {"Origin": "https://unrelated.example", "Content-Type": "application/json"},
            {"Host": "attacker.example", "Content-Type": "application/json"},
            {"Content-Type": "text/plain"},
        ]:
            req = urllib.request.Request(url, data=b'{"action":"workshop"}', headers=headers)
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req, timeout=3)
            assert error.value.code == 403
        req = urllib.request.Request(url, data=b'{"action":"workshop"}', headers={"Content-Type": "application/json"})
        assert json.load(urllib.request.urlopen(req, timeout=3))["ok"]
    finally:
        service.stop()


def test_http_action_is_applied_on_main_loop(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import time
    app = _app(tmp_path)
    app.boot()
    try:
        def request():
            url = f"http://127.0.0.1:{app._web.port}/api/action"
            req = urllib.request.Request(url, data=b'{"action":"menu","node":"kurs"}', headers={"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(req, timeout=4))
        with ThreadPoolExecutor() as executor:
            future = executor.submit(request)
            stop = time.monotonic() + 3
            while not future.done() and time.monotonic() < stop:
                app.step(.03)
                time.sleep(.005)
            result = future.result(timeout=1)
        assert result["ok"] and result["snapshot"]["display"]["mode"] == "info"
    finally:
        app.shutdown()


def test_public_media_uses_cache_without_exposing_paths_or_secrets(tmp_path):
    from robi.banners import Banner, BannerStore
    app = _app(tmp_path)
    app.boot()
    try:
        directory = tmp_path / "banners"
        directory.mkdir()
        (directory / "banners.json").write_text("private index")
        app._banners = BannerStore(directory)
        app.modes[ModeName.MASCOT].banners = [Banner(7, "Новий курс", image="https://crm.example/7.png")]
        app._banners.image_path(app.modes[ModeName.MASCOT].banners[0]).write_bytes(b"image-bytes")
        app._publish_web()
        assert app._web_snapshot()["banners"][0]["image"] == "/media/banner/7"
        assert _get(app._web, "/media/banner/7") == (200, b"image-bytes")
        assert _get(app._web, "/media/banner/../banners.json")[0] == 404
        assert _get(app._web, "/media/content/../device-secret.txt")[0] == 404
    finally:
        app.shutdown()


def _range_get(service: LocalWebService, path: str, span: str) -> tuple[int, dict, bytes]:
    request = urllib.request.Request(f"http://127.0.0.1:{service.port}{path}", headers={"Range": span})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def test_video_is_served_in_ranges_so_the_browser_can_seek(tmp_path) -> None:
    """Без Range Chromium не почне відео, поки не прочитає файл цілим."""
    video = bytes(range(256)) * 40
    (tmp_path / "clip.mp4").write_bytes(video)
    with _service(tmp_path) as service:
        url = f"http://127.0.0.1:{service.port}/clip.mp4"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.read() == video
            assert response.headers["Content-Type"] == "video/mp4"
            assert response.headers["Accept-Ranges"] == "bytes"

        status, headers, body = _range_get(service, "/clip.mp4", "bytes=100-199")
        assert (status, body) == (206, video[100:200])
        assert headers["Content-Range"] == f"bytes 100-199/{len(video)}"

        status, _, body = _range_get(service, "/clip.mp4", "bytes=10000-")
        assert (status, body) == (206, video[10000:])
        status, _, body = _range_get(service, "/clip.mp4", "bytes=-16")
        assert (status, body) == (206, video[-16:])

        status, headers, _ = _range_get(service, "/clip.mp4", f"bytes={len(video)}-")
        assert status == 416
        assert headers["Content-Range"] == f"bytes */{len(video)}"
        assert _range_get(service, "/clip.mp4", "bytes=0-1,4-5")[0] == 416


def test_gallery_is_served_by_index_without_exposing_file_names(tmp_path):
    from dataclasses import replace

    from robi.content import Media

    app = _app(tmp_path)
    app.boot()
    try:
        assets = tmp_path / "assets"
        assets.mkdir()
        (assets / "kurs-a.jpg").write_bytes(b"\xff\xd8photo")
        (assets / "kurs-b.mp4").write_bytes(b"video-bytes")
        (assets / "kurs-b.jpg").write_bytes(b"\xff\xd8poster")
        card = replace(app.content.nodes["kurs"], media=(
            Media("image", "kurs-a.jpg"), Media("video", "kurs-b.mp4", "kurs-b.jpg", "WEBVTT"),
        ))
        nodes = {**app.content.nodes, "kurs": card}
        app.content = type(app.content)(root=app.content.root, nodes=nodes)
        app._content_assets = assets
        app._publish_web()

        node = next(n for n in app._web_snapshot()["content"]["nodes"] if n["id"] == "kurs")
        assert node["media"] == [
            {"kind": "image", "url": "/media/content/kurs/m/0", "poster": ""},
            {"kind": "video", "url": "/media/content/kurs/m/1", "poster": "/media/content/kurs/m/1/poster",
             "captions": "WEBVTT"},
        ]
        assert _get(app._web, "/media/content/kurs/m/0") == (200, b"\xff\xd8photo")
        assert _get(app._web, "/media/content/kurs/m/1") == (200, b"video-bytes")
        assert _get(app._web, "/media/content/kurs/m/1/poster") == (200, b"\xff\xd8poster")
        assert _get(app._web, "/media/content/kurs/m/0/poster")[0] == 404
        assert _get(app._web, "/media/content/kurs/m/2")[0] == 404
        assert _get(app._web, "/media/content/kurs/m/../../content.toml")[0] == 404
    finally:
        app.shutdown()
