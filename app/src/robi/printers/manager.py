"""Модуль принтерів на стійці: потоки й зв'язок із CRM (D-070).

Потоки (усі daemon, кожен зі своїм try/except — збій принтера не валить кіоск):

- `printers-config` — список принтерів із CRM (`/api/device/printers`) раз на
  5 хв і миттєво після сигналу `printers.changed`; останній вдалий — на диску,
  щоб після перезапуску без мережі принтери однаково підключились;
- `printer-<id>`    — MQTT-з'єднання з одним принтером, з backoff;
- `printers-out`    — звіт `printers.status` у ws-server: на зміну (не частіше
  ніж раз на `STATUS_MIN_INTERVAL_S`) і серцебиття раз на `STATUS_HEARTBEAT_S`;
- `printers-events` — події друку в CRM (HTTP), з повтором до успіху;
- `printers-camera` — кадри камери, лише поки сторінку CRM хтось дивиться;
- `printers-discovery` — принтер мовчить на записаній адресі: шукає його в
  мережі за серійником (`discovery.py`), підключається туди й повідомляє CRM
  нову адресу (`/api/device/printers/host`). Роутер школи роздає адреси за DHCP.

Стан наживо йде ЛИШЕ через ws-server і лише коли зв'язок із ним є: інакше
черга CRM-клієнта заповнилась би звітами й кадрами, і підтвердження команд
(`command.status`) відкидались би як «черга повна».
"""

from __future__ import annotations

import base64
import dataclasses
import io
import ipaddress
import json
import queue
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import bambu
from . import discovery
from .camera import Frame, grab_frame
from .files import FILE_ACTIONS, FileTarget, FilesService
from .sdcard import SdError, print_command
from .mqtt import MqttConnection, MqttError

PORT = 8883
USERNAME = "bblp"
STATUS_MIN_INTERVAL_S = 2.0
STATUS_HEARTBEAT_S = 30.0
PUSHALL_EVERY_S = 600.0
CAMERA_INTERVAL_S = 5.0
#: ws-server приймає до ~300 КБ base64; більший кадр зменшуємо.
CAMERA_MAX_JPEG = 200_000
CONFIG_FILE = "printers.json"
EVENTS_MAX = 200
MAX_PRINTERS = 16
#: Помилки «на цій адресі нікого / не той пристрій» — привід шукати принтер деінде.
#: `auth` сюди не входить: код доступу пошук не виправить.
NETWORK_ERRORS = frozenset({"timeout", "unreachable", "refused", "tls"})
#: Скільки невдач поспіль, перш ніж шукати (одна — це й перезавантаження принтера).
DISCOVERY_AFTER_FAILURES = 3
#: Не частіше за раз на стільки: прохід — це ~254 TCP-з'єднання в мережі школи.
DISCOVERY_GAP_S = 180.0


def _log(line: str) -> None:
    try:
        print(f"{time.strftime('%H:%M:%S')} printers: {line}", flush=True)
    except Exception:  # noqa: BLE001 — журнал не має валити потік
        pass


def is_private_ipv4(host: str) -> bool:
    """Друга лінія оборони після CRM: стійка не стукає за межі шкільної мережі."""
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return address.is_private and not address.is_loopback and not address.is_link_local


@dataclass(frozen=True, slots=True)
class PrinterConfig:
    id: int
    name: str
    model: str
    host: str
    serial: str
    access_code: str
    camera: bool

    @staticmethod
    def parse(raw: object) -> "PrinterConfig | None":
        if not isinstance(raw, dict):
            return None
        try:
            config = PrinterConfig(
                id=int(raw["id"]),
                name=str(raw.get("name", ""))[:60],
                model=str(raw.get("model", "")),
                host=str(raw["host"]),
                serial=str(raw["serial"]).upper(),
                access_code=str(raw["access_code"]),
                camera=bool(raw.get("camera", True)),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if config.id <= 0 or not is_private_ipv4(config.host) or not config.serial.isalnum() or not config.access_code.isalnum():
            return None
        return config


def parse_config(raw: object) -> list[PrinterConfig] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("printers"), list):
        return None
    out = [p for p in (PrinterConfig.parse(item) for item in raw["printers"][:MAX_PRINTERS]) if p is not None]
    return out


@dataclass(slots=True)
class PrinterRuntime:
    """Те, що знає стійка про один принтер зараз. Доступ — під `lock`."""

    config: PrinterConfig
    report: dict = field(default_factory=dict)
    online: bool = False
    link_error: str = "connecting"
    updated_at_ms: int = 0
    tracker: bambu.JobTracker = field(default_factory=bambu.JobTracker)
    #: Дія (`pause`, `light_on`…) або готова MQTT-команда в байтах (друк файлу).
    outgoing: "queue.Queue[str | bytes]" = field(default_factory=lambda: queue.Queue(maxsize=16))
    #: Чий друк з картки зараз запускали — щоб відповідь принтера дійшла в CRM.
    print_request: str = ""
    #: Невдалих спроб підключитися поспіль (для пошуку за серійником).
    failures: int = 0
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> dict:
        with self.lock:
            return bambu.live(
                self.config.id,
                self.report,
                online=self.online,
                link_error="" if self.online else self.link_error,
                updated_at_ms=self.updated_at_ms or int(time.time() * 1000),
            )


class PrintersManager:
    def __init__(
        self,
        *,
        config_url: str,
        events_url: str,
        secret: Callable[[], str],
        send: Callable[[dict], None],
        link_connected: Callable[[], bool],
        cache_dir: str = "",
        refresh_s: float = 300.0,
        camera_interval_s: float = CAMERA_INTERVAL_S,
        connection_factory: Callable[..., MqttConnection] = MqttConnection,
        camera_grab: Callable[[str, str], Frame | None] = grab_frame,
        token: Callable[[], str] = lambda: "",
        files_base: str = "",
        files: FilesService | None = None,
        host_url: str = "",
        discover: Callable[[list[str], list[str]], dict[str, str]] | None = None,
        local_ips: Callable[[], list[str]] = discovery.local_ipv4s,
    ) -> None:
        self._config_url = config_url
        self._events_url = events_url
        self._host_url = host_url
        self._discover = discover or (lambda serials, seeds: discovery.discover(serials, seeds))
        self._local_ips = local_ips
        #: Серійник → адреса, де стійка сама знайшла принтер. Сильніша за адресу з
        #: CRM, доки CRM її не підхопить (або доки принтер знову не переїде).
        self._found_hosts: dict[str, str] = {}
        self._discover_wake = threading.Event()
        self._last_discovery = 0.0
        self._secret = secret
        self._send = send
        self._link_connected = link_connected
        self._cache = Path(cache_dir) / CONFIG_FILE if cache_dir else None
        self._refresh_s = refresh_s
        self._camera_interval_s = camera_interval_s
        self._connection_factory = connection_factory
        self._camera_grab = camera_grab

        self._printers: dict[int, PrinterRuntime] = {}
        self._printers_lock = threading.Lock()
        self._stop = threading.Event()
        self._config_wake = threading.Event()
        self._changed = threading.Event()
        self._events: "queue.Queue[dict]" = queue.Queue(maxsize=EVENTS_MAX)
        self._viewers = 0
        self._threads: list[threading.Thread] = []
        self.last_config_error = ""
        self.files = files or FilesService(
            target=self._file_target,
            send=send,
            link_connected=link_connected,
            token=token,
            files_base=files_base,
            cache_dir=cache_dir,
        )

    # -- життєвий цикл -------------------------------------------------------

    def start(self) -> None:
        cached = self._load_cache()
        if cached is not None:
            self._apply_config(cached)
        for name, target in (
            ("printers-config", self._config_forever),
            ("printers-out", self._status_forever),
            ("printers-events", self._events_forever),
            ("printers-camera", self._camera_forever),
            ("printers-discovery", self._discovery_forever),
        ):
            thread = threading.Thread(target=self._guard(target, name), name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        self.files.start()

    def stop(self) -> None:
        self._stop.set()
        self.files.stop()
        self._config_wake.set()
        self._discover_wake.set()
        self._changed.set()
        with self._printers_lock:
            runtimes = list(self._printers.values())
        for runtime in runtimes:
            runtime.stop.set()

    def wake_config(self) -> None:
        """Сигнал `printers.changed` із CRM."""
        self._config_wake.set()

    def set_viewers(self, count: int) -> None:
        """Подія `printers.viewers` від ws-server: чи хтось дивиться сторінку."""
        self._viewers = max(0, int(count))

    def summary(self) -> dict:
        with self._printers_lock:
            runtimes = list(self._printers.values())
        return {
            "printers": len(runtimes),
            "online": sum(1 for r in runtimes if r.online),
            "config_error": self.last_config_error,
        }

    # -- команди з CRM ---------------------------------------------------------

    def _file_target(self, printer_id: int) -> FileTarget | None:
        with self._printers_lock:
            runtime = self._printers.get(printer_id)
        if runtime is None:
            return None
        cfg = runtime.config
        with runtime.lock:
            printing = bambu.state_of(runtime.report) in bambu.ACTIVE
        return FileTarget(cfg.id, cfg.host, cfg.access_code, cfg.serial, runtime.online, printing)

    def command(self, payload: dict) -> tuple[bool, str]:
        """`command.printer`: (прийнято, причина відмови)."""
        action = str(payload.get("action", ""))
        if action in FILE_ACTIONS:
            return self.files.handle(payload)
        if action == "print_file":
            return self._print_file(payload)
        try:
            printer_id = int(payload.get("printer_id"))
        except (TypeError, ValueError):
            return False, "unknown_printer"
        action = str(payload.get("action", ""))
        with self._printers_lock:
            runtime = self._printers.get(printer_id)
        if runtime is None:
            return False, "unknown_printer"
        with runtime.lock:
            online = runtime.online
            state = bambu.state_of(runtime.report)
            key = runtime.tracker.current_key(runtime.report)
        if not online:
            return False, "printer_offline"
        reason = bambu.check_action(action, state)
        if reason:
            return False, reason
        try:
            runtime.outgoing.put_nowait(action)
        except queue.Full:
            return False, "printer_busy"
        if action == "stop":
            with runtime.lock:
                runtime.tracker.stopped_by_command(key)
        _log(f"{runtime.config.name}: команда {action}")
        return True, ""

    def _print_file(self, payload: dict) -> tuple[bool, str]:
        """Друк файлу з картки. Принтер мусить бути вільним — стійка перевіряє сама."""
        try:
            printer_id = int(payload.get("printer_id"))
        except (TypeError, ValueError):
            return False, "unknown_printer"
        with self._printers_lock:
            runtime = self._printers.get(printer_id)
        if runtime is None:
            return False, "unknown_printer"
        with runtime.lock:
            online = runtime.online
            state = bambu.state_of(runtime.report)
        if not online:
            return False, "printer_offline"
        if state in bambu.ACTIVE:
            return False, "printer_busy"
        request_id = str(payload.get("request_id", ""))[:64]
        plate = payload.get("plate", 1)
        try:
            command = print_command(
                str(payload.get("path", "")),
                plate=int(plate) if isinstance(plate, int) and not isinstance(plate, bool) else 1,
                bed_leveling=payload.get("bed_leveling") is not False,
                timelapse=payload.get("timelapse") is True,
                sequence_id=str(int(time.time()) % 1_000_000),
            )
        except SdError as exc:
            return False, exc.code
        try:
            runtime.outgoing.put_nowait(json.dumps(command, separators=(",", ":")).encode("utf-8"))
        except queue.Full:
            return False, "printer_busy"
        runtime.print_request = request_id
        _log(f"{runtime.config.name}: друк з картки {payload.get('path')}")
        return True, ""

    # -- список принтерів --------------------------------------------------------

    def _config_forever(self) -> None:
        while not self._stop.is_set():
            config, reason = self._fetch_config()
            if config is not None:
                self.last_config_error = ""
                self._apply_config(config)
                self._save_cache(config)
            else:
                self.last_config_error = reason
                _log(f"список із CRM не отримано: {reason}")
            self._config_wake.wait(self._refresh_s)
            self._config_wake.clear()

    def _fetch_config(self) -> tuple[list[PrinterConfig] | None, str]:
        secret = self._secret()
        if not self._config_url or not secret:
            return None, "not_configured"
        request = urllib.request.Request(self._config_url, headers={"Authorization": f"Bearer {secret}"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read(256 * 1024)
        except urllib.error.HTTPError as exc:
            return None, f"http_{exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return None, f"net_{type(exc).__name__}"
        try:
            parsed = parse_config(json.loads(body.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "bad_response"
        if parsed is None:
            return None, "bad_response"
        return parsed, ""

    def _load_cache(self) -> list[PrinterConfig] | None:
        if self._cache is None:
            return None
        try:
            return parse_config(json.loads(self._cache.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return None

    def _save_cache(self, config: list[PrinterConfig]) -> None:
        if self._cache is None:
            return
        data = {"printers": [
            {"id": p.id, "name": p.name, "model": p.model, "host": p.host, "serial": p.serial,
             "access_code": p.access_code, "camera": p.camera}
            for p in config
        ]}
        try:
            self._cache.parent.mkdir(parents=True, exist_ok=True)
            pending = self._cache.with_suffix(".pending")
            pending.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            pending.replace(self._cache)
        except OSError as exc:
            _log(f"кеш списку не записано: {type(exc).__name__}")

    def _apply_config(self, config: list[PrinterConfig]) -> None:
        wanted = {p.id: self._with_found_host(p) for p in config}
        with self._printers_lock:
            for printer_id in list(self._printers):
                runtime = self._printers[printer_id]
                if wanted.get(printer_id) != runtime.config:
                    # Прибрали або змінили адресу / код — з'єднання перепідніметься з новими.
                    runtime.stop.set()
                    del self._printers[printer_id]
            for printer_id, printer in wanted.items():
                if printer_id in self._printers:
                    continue
                self._start_runtime(printer)
        self._changed.set()

    def _start_runtime(self, printer: PrinterConfig) -> None:
        """Під `_printers_lock`."""
        runtime = PrinterRuntime(config=printer)
        runtime.tracker.restore(self._load_tracker(printer.id))
        thread = threading.Thread(
            target=self._guard(lambda r=runtime: self._printer_forever(r), f"printer-{printer.id}"),
            name=f"printer-{printer.id}",
            daemon=True,
        )
        runtime.thread = thread
        self._printers[printer.id] = runtime
        thread.start()

    def _with_found_host(self, printer: PrinterConfig) -> PrinterConfig:
        """Адреса, де стійка сама знайшла принтер, — замість застарілої з CRM."""
        found = self._found_hosts.get(printer.serial)
        if not found:
            return printer
        if found == printer.host:
            # CRM уже знає нову адресу — далі просто довіряємо їй.
            self._found_hosts.pop(printer.serial, None)
            return printer
        return dataclasses.replace(printer, host=found)

    # -- з'єднання з принтером ----------------------------------------------------

    def _printer_forever(self, runtime: PrinterRuntime) -> None:
        delay = 2.0
        printer = runtime.config
        while not runtime.stop.is_set() and not self._stop.is_set():
            connection = self._connection_factory(
                printer.host, PORT, USERNAME, printer.access_code, f"robi-{printer.id}-{int(time.time()) % 100000}",
            )
            try:
                connection.connect()
                connection.subscribe(f"device/{printer.serial}/report")
                seq = bambu.Sequence()
                connection.publish(f"device/{printer.serial}/request", bambu.pushall(seq))
                last_pushall = time.monotonic()
                with runtime.lock:
                    runtime.online = True
                    runtime.link_error = ""
                    runtime.failures = 0
                self._changed.set()
                _log(f"{printer.name}: підключено ({printer.host})")
                delay = 2.0
                while not runtime.stop.is_set() and not self._stop.is_set():
                    self._flush_commands(runtime, connection, seq)
                    if time.monotonic() - last_pushall > PUSHALL_EVERY_S:
                        connection.publish(f"device/{printer.serial}/request", bambu.pushall(seq))
                        last_pushall = time.monotonic()
                    message = connection.poll(0.5)
                    if message is not None:
                        self._on_report(runtime, message.payload)
            except MqttError as exc:
                with runtime.lock:
                    was_online = runtime.online
                    runtime.online = False
                    runtime.link_error = exc.code
                    runtime.failures += 1
                    lost = exc.code in NETWORK_ERRORS and runtime.failures >= DISCOVERY_AFTER_FAILURES
                if was_online:
                    _log(f"{printer.name}: зв'язок втрачено ({exc.code})")
                if lost:
                    # Можливо, роутер видав принтеру іншу адресу — пошукати за серійником.
                    self._discover_wake.set()
                self._changed.set()
            finally:
                connection.close()
            if runtime.stop.wait(delay):
                break
            # Неправильний код доступу не виправиться сам: стукати рідше.
            delay = min(120.0 if runtime.link_error == "auth" else 30.0, delay * 2)
        with runtime.lock:
            runtime.online = False

    def _flush_commands(self, runtime: PrinterRuntime, connection: MqttConnection, seq: bambu.Sequence) -> None:
        while True:
            try:
                action = runtime.outgoing.get_nowait()
            except queue.Empty:
                return
            if isinstance(action, bytes):
                connection.publish(f"device/{runtime.config.serial}/request", action)
                continue
            connection.publish(f"device/{runtime.config.serial}/request", bambu.command_payload(action, seq))
            if action in ("light_on", "light_off"):
                # Прошивка не завжди шле lights_report одразу — показуємо очікуване.
                with runtime.lock:
                    runtime.report["lights_report"] = [{"node": "chamber_light", "mode": "on" if action == "light_on" else "off"}]
                self._changed.set()

    def _on_report(self, runtime: PrinterRuntime, payload: bytes) -> None:
        data = bambu.parse_report(payload)
        if not data or not isinstance(data.get("print"), dict):
            return
        command = data["print"].get("command")
        if command in ("project_file", "gcode_file") and "result" in data["print"]:
            # Відповідь принтера на «друкувати файл з картки» — у CRM як результат дії.
            result = str(data["print"].get("result", "")).lower()
            reason = str(data["print"].get("reason", ""))[:120]
            self._send_op({
                "type": "printers.op",
                "printer_id": runtime.config.id,
                "request_id": runtime.print_request,
                "op": "print_file",
                "stage": "done" if result == "success" else "error",
                **({} if result == "success" else {"error": reason or result or "failed"}),
            })
            runtime.print_request = ""
        with runtime.lock:
            bambu.merge(runtime.report, data["print"])
            runtime.updated_at_ms = int(time.time() * 1000)
            events = runtime.tracker.update(runtime.report)
            saved = runtime.tracker.export() if events else None
        for event in events:
            self._queue_event({"printer_id": runtime.config.id, **event})
        if saved is not None:
            self._save_tracker(runtime.config.id, saved)
        self._changed.set()

    # -- пам'ять друків між перезапусками ------------------------------------------

    def _tracker_path(self, printer_id: int) -> Path | None:
        return self._cache.parent / "jobs" / f"{printer_id}.json" if self._cache is not None else None

    def _load_tracker(self, printer_id: int) -> object:
        path = self._tracker_path(printer_id)
        if path is None:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _save_tracker(self, printer_id: int, data: dict) -> None:
        path = self._tracker_path(printer_id)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data), encoding="utf-8")
        except OSError as exc:
            _log(f"пам'ять друку не записано: {type(exc).__name__}")

    def _send_op(self, message: dict) -> None:
        if self._link_connected():
            self._send(message)

    # -- звіти в ws-server -------------------------------------------------------

    def _status_forever(self) -> None:
        last_sent = 0.0
        while not self._stop.is_set():
            woke = self._changed.wait(STATUS_HEARTBEAT_S)
            if self._stop.is_set():
                return
            wait = STATUS_MIN_INTERVAL_S - (time.monotonic() - last_sent)
            if wait > 0:
                # Злиття частих дельт в одне повідомлення.
                self._stop.wait(wait)
            self._changed.clear()
            if not self._link_connected():
                continue
            self._send({"type": "printers.status", "printers": self._snapshots()})
            last_sent = time.monotonic()
            del woke

    def _snapshots(self) -> list[dict]:
        with self._printers_lock:
            runtimes = list(self._printers.values())
        return [runtime.snapshot() for runtime in runtimes]

    # -- події в CRM ---------------------------------------------------------------

    def _queue_event(self, event: dict) -> None:
        try:
            self._events.put_nowait(event)
        except queue.Full:
            _log("черга подій повна — подію відкинуто")

    def _events_forever(self) -> None:
        delay = 5.0
        while not self._stop.is_set():
            try:
                event = self._events.get(timeout=1.0)
            except queue.Empty:
                continue
            while not self._stop.is_set():
                outcome = self._post_event(event)
                if outcome != "retry":
                    if outcome != "ok":
                        _log(f"подію {event.get('kind')} відхилено: {outcome}")
                    delay = 5.0
                    break
                # Мережа впала — та сама подія ще раз, ідемпотентно для CRM.
                self._stop.wait(delay)
                delay = min(300.0, delay * 2)

    def _post_event(self, event: dict) -> str:
        secret = self._secret()
        if not self._events_url or not secret:
            return "not_configured"
        request = urllib.request.Request(
            self._events_url,
            data=json.dumps(event).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response.read(512)
            return "ok"
        except urllib.error.HTTPError as exc:
            # 4xx — подія не прийнята за змістом, повтор не допоможе. 5xx — повторити.
            return "retry" if exc.code >= 500 or exc.code == 429 else f"http_{exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError):
            return "retry"

    # -- пошук принтера за серійником ----------------------------------------------

    def _discovery_forever(self) -> None:
        while not self._stop.is_set():
            self._discover_wake.wait(60.0)
            self._discover_wake.clear()
            if self._stop.is_set():
                return
            gap = DISCOVERY_GAP_S - (time.monotonic() - self._last_discovery)
            if gap > 0:
                self._stop.wait(gap)
                if self._stop.is_set():
                    return
            self.discover_now()

    def discover_now(self) -> dict[str, str]:
        """Один прохід: знайти мовчазні принтери й перепідключити на нові адреси."""
        with self._printers_lock:
            runtimes = list(self._printers.values())
        lost: list[PrinterConfig] = []
        for runtime in runtimes:
            with runtime.lock:
                if (not runtime.online and runtime.link_error in NETWORK_ERRORS
                        and runtime.failures >= DISCOVERY_AFTER_FAILURES):
                    lost.append(runtime.config)
        if not lost:
            return {}
        self._last_discovery = time.monotonic()
        seeds = [p.host for p in lost] + [r.config.host for r in runtimes] + list(self._local_ips())
        _log(f"шукаю в мережі: {', '.join(p.name for p in lost)}")
        try:
            found = self._discover([p.serial for p in lost], seeds)
        except Exception as exc:  # noqa: BLE001 — пошук не має валити модуль
            _log(f"пошук не вдався: {type(exc).__name__}")
            return {}
        moved: dict[str, str] = {}
        for printer in lost:
            host = found.get(printer.serial, "")
            if not host or host == printer.host or not is_private_ipv4(host):
                continue
            moved[printer.serial] = host
            self._relocate(printer, host)
        if not moved:
            _log("пошук: на інших адресах їх немає")
        return moved

    def _relocate(self, printer: PrinterConfig, host: str) -> None:
        self._found_hosts[printer.serial] = host
        with self._printers_lock:
            runtime = self._printers.get(printer.id)
            if runtime is None or runtime.config.serial != printer.serial:
                return
            runtime.stop.set()
            del self._printers[printer.id]
            self._start_runtime(dataclasses.replace(runtime.config, host=host))
        self._changed.set()
        _log(f"{printer.name}: знайдено на {host} (було {printer.host})")
        outcome = self._post_host(printer.id, printer.serial, host)
        if outcome != "ok":
            # Не страшно: стійка вже ходить на нову адресу, а CRM дізнається пізніше —
            # адреса з CRM підміняється знайденою в `_apply_config`.
            _log(f"{printer.name}: нову адресу в CRM не записано ({outcome})")

    def _post_host(self, printer_id: int, serial: str, host: str) -> str:
        secret = self._secret()
        if not self._host_url or not secret:
            return "not_configured"
        request = urllib.request.Request(
            self._host_url,
            data=json.dumps({"printer_id": printer_id, "serial": serial, "host": host}).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response.read(512)
            return "ok"
        except urllib.error.HTTPError as exc:
            return f"http_{exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return f"net_{type(exc).__name__}"

    # -- камера --------------------------------------------------------------------

    def _camera_forever(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self._camera_interval_s)
            if self._viewers <= 0 or not self._link_connected():
                continue
            with self._printers_lock:
                runtimes = [r for r in self._printers.values() if r.config.camera and r.online]
            for runtime in runtimes:
                if self._stop.is_set() or self._viewers <= 0:
                    break
                frame = self._camera_grab(runtime.config.host, runtime.config.access_code)
                if frame is None:
                    continue
                frame = shrink(frame)
                if frame is None or len(frame.jpeg) > CAMERA_MAX_JPEG:
                    continue
                self._send({
                    "type": "printers.camera",
                    "printer_id": runtime.config.id,
                    "jpeg_b64": base64.b64encode(frame.jpeg).decode("ascii"),
                    "width": frame.width,
                    "height": frame.height,
                })

    # -- службове ---------------------------------------------------------------------

    def _guard(self, target: Callable[[], None], name: str) -> Callable[[], None]:
        def run() -> None:
            while not self._stop.is_set():
                try:
                    target()
                    return
                except Exception as exc:  # noqa: BLE001 — потік мусить жити далі
                    _log(f"{name}: збій {type(exc).__name__}: {exc}")
                    self._stop.wait(10.0)
        return run


def shrink(frame: Frame) -> Frame | None:
    """Завеликий кадр — зменшити до 960 px завширшки через pygame (вже є в залежностях)."""
    if len(frame.jpeg) <= CAMERA_MAX_JPEG:
        return frame
    try:
        import pygame  # noqa: PLC0415 — лише коли кадр справді завеликий

        surface = pygame.image.load(io.BytesIO(frame.jpeg), "frame.jpg")
        width = 960
        height = max(1, round(frame.height * width / frame.width))
        scaled = pygame.transform.smoothscale(surface, (width, height))
        out = io.BytesIO()
        pygame.image.save(scaled, out, "frame.jpg")
        return Frame(out.getvalue(), width, height)
    except Exception:  # noqa: BLE001 — без кадру, але без падіння
        return None
