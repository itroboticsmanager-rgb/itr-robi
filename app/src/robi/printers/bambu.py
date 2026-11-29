"""Протокол принтерів Bambu Lab у локальній мережі — без мережі й без потоків.

Звіти приходять у `device/<серійний>/report` JSON-ом. A1 і P1 шлють ДЕЛЬТИ:
у кожному повідомленні лише змінені поля, тож стан збирається злиттям, а
повний знімок дає лише `pushall` (його просимо при підключенні й зрідка).

Стан наживо (`live`) — дзеркало `PrinterLive` у CRM (`printers-core.ts`) і
схеми ws-server (`printers-relay.ts`). ws-server відкидає весь звіт, якщо
бодай одне поле поза межами, тому тут кожне число обрізається до меж або
стає None, а не передається як є.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

STATES = {
    "IDLE": "idle",
    "PREPARE": "prepare",
    "SLICING": "slicing",
    "RUNNING": "running",
    "PAUSE": "pause",
    "FINISH": "finish",
    "FAILED": "failed",
}
ACTIVE = frozenset({"running", "pause", "prepare"})

#: Подію «завершено», побачену одразу після старту стійки, шлемо лише для
#: свіжих друків: старий FINISH на екрані принтера — не новина (D-070).
LATE_TERMINAL_MAX_S = 12 * 3600

ACTIONS = ("pause", "resume", "stop", "light_on", "light_off")

_JOB_KEY_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_DBM = re.compile(r"^\s*(-?\d{1,3})\s*dBm\s*$", re.IGNORECASE)


def merge(target: dict, delta: dict) -> dict:
    """Глибоке злиття дельти у стан. Списки замінюються цілком (так шле прошивка)."""
    for key, value in delta.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = value
    return target


def parse_report(payload: bytes) -> dict | None:
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _number(value: object, low: float, high: float, digits: int = 1) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or value != value:  # NaN
        return None
    if value < low or value > high:
        return None
    return round(value) if digits == 0 else round(float(value), digits)


def hms_code(attr: int, code: int) -> str:
    """Код HMS у форматі екрана принтера: «0300_0100_0001_0007»."""
    return f"{(attr >> 16) & 0xFFFF:04X}_{attr & 0xFFFF:04X}_{(code >> 16) & 0xFFFF:04X}_{code & 0xFFFF:04X}"


def print_error_code(value: int) -> str:
    """`print_error` як на екрані: «0300_400C»."""
    return f"{(value >> 16) & 0xFFFF:04X}_{value & 0xFFFF:04X}"


def _hms_list(raw: object) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        attr, code = item.get("attr"), item.get("code")
        if isinstance(attr, int) and isinstance(code, int) and not isinstance(attr, bool):
            out.append({"code": hms_code(attr, code)})
    return out


def _light(raw: object) -> bool | None:
    if not isinstance(raw, list):
        return None
    for item in raw:
        if isinstance(item, dict) and item.get("node") == "chamber_light":
            return item.get("mode") == "on"
    return None


def _wifi(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    match = _DBM.match(raw)
    if not match:
        return None
    value = int(match.group(1))
    return value if -1000 <= value <= 0 else None


def job_name(report: dict) -> str:
    name = report.get("subtask_name") or report.get("gcode_file") or ""
    if not isinstance(name, str):
        return ""
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f")
    return name[:160]


def state_of(report: dict) -> str:
    raw = report.get("gcode_state")
    return STATES.get(raw, "unknown") if isinstance(raw, str) else "unknown"


def print_error(report: dict) -> int:
    value = report.get("print_error")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        return 0
    return value


def live(printer_id: int, report: dict, *, online: bool, link_error: str, updated_at_ms: int) -> dict:
    """Знімок для ws-server. `report` — злитий розділ `print`."""
    return {
        "printer_id": printer_id,
        "online": online,
        "link_error": link_error[:40],
        "state": state_of(report),
        "percent": _number(report.get("mc_percent"), 0, 100, 0),
        "remaining_min": _number(report.get("mc_remaining_time"), 0, 60 * 24 * 30, 0),
        "layer": _number(report.get("layer_num"), 0, 100_000, 0),
        "total_layers": _number(report.get("total_layer_num"), 0, 100_000, 0),
        "nozzle": _number(report.get("nozzle_temper"), -1000, 500),
        "nozzle_target": _number(report.get("nozzle_target_temper"), -1000, 500),
        "bed": _number(report.get("bed_temper"), -1000, 200),
        "bed_target": _number(report.get("bed_target_temper"), -1000, 200),
        "job_name": job_name(report),
        "speed_level": _number(report.get("spd_lvl"), 0, 4, 0),
        "light_on": _light(report.get("lights_report")),
        "print_error": print_error(report),
        "hms": _hms_list(report.get("hms")),
        "wifi_dbm": _wifi(report.get("wifi_signal")),
        "updated_at": updated_at_ms,
    }


def start_time(report: dict) -> int | None:
    """`gcode_start_time` — epoch у секундах (рядком). 0 / сміття — None."""
    value = report.get("gcode_start_time")
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 1_500_000_000 else None


def job_key(report: dict) -> str:
    """Ключ друку: однаковий для всіх подій одного друку, і після перезапуску стійки.

    Основа — час старту з принтера: він не залежить від годинника стійки. Без
    нього (стара прошивка) — `task_id`, далі лише назва файлу: тоді два друки
    того самого файлу зіллються в одну подію, але задвоєння сповіщень гірше.
    """
    name = _JOB_KEY_SAFE.sub("_", job_name(report))[:60] or "job"
    started = start_time(report)
    if started is not None:
        return f"{started}|{name}"
    task = report.get("task_id")
    if isinstance(task, (str, int)) and str(task) not in ("", "0"):
        return f"t{_JOB_KEY_SAFE.sub('_', str(task))[:40]}|{name}"
    return f"n|{name}"


@dataclass(slots=True)
class JobTracker:
    """Перетворює послідовність станів принтера на події друку.

    - `started` — уперше побачили друк із цим ключем активним;
    - `finished` / `failed` — друк перейшов у кінцевий стан. Якщо стійка
      щойно стартувала й одразу бачить кінцевий стан, подія йде лише для
      свіжого друку (`LATE_TERMINAL_MAX_S`);
    - `error` — під час друку з'явилась помилка. Одна подія на «епізод»:
      принтер видає кілька кодів поспіль (закінчився пластик — чотири коди за
      хвилину), а людині досить одного сповіщення. Новий епізод — лише коли
      помилки зникли й з'явились знову.

    «Завершено» / «не вдався» — лише для друку, який стійка бачила в роботі:
    на старті нового друку принтер спершу шле нову назву, а стан ще кілька
    секунд лишається FINISH від попереднього — інакше новий друк «завершувався»
    одразу після запуску.

    Друк, зупинений командою з CRM, не дає `failed`: у журналі вже є
    «Зупинено з CRM», а «друк не вдався» вводило б в оману.
    """

    seen_any: bool = False
    last_state: str = "unknown"
    started_keys: set[str] = field(default_factory=set)
    terminal_keys: set[str] = field(default_factory=set)
    error_keys: set[str] = field(default_factory=set)
    stopped_key: str | None = None
    #: Друк без жодного ідентифікатора з принтера (запущений з екрана чи
    #: картки: ні `gcode_start_time`, ні `task_id`) — ключ і початок рахує
    #: стійка від моменту, коли вперше побачила друк. Інакше повторний друк
    #: того самого файлу злився б із попереднім і не дав би «завершено».
    local_base: str | None = None
    local_key: str | None = None
    local_since: float | None = None
    error_active: bool = False

    # -- пам'ять між перезапусками стійки ------------------------------------------

    def export(self) -> dict:
        """Що зберегти на диск: ключ друку без ідентифікатора й побачені друки."""
        return {
            "local_base": self.local_base,
            "local_key": self.local_key,
            "local_since": self.local_since,
            "started": sorted(self.started_keys)[-20:],
        }

    def restore(self, saved: object) -> None:
        """Після перезапуску той самий друк лишається тим самим (без повторного «почав»)."""
        if not isinstance(saved, dict):
            return
        base, key, since = saved.get("local_base"), saved.get("local_key"), saved.get("local_since")
        if isinstance(base, str) and isinstance(key, str) and isinstance(since, (int, float)):
            self.local_base, self.local_key, self.local_since = base, key, float(since)
        started = saved.get("started")
        if isinstance(started, list):
            self.started_keys.update(k for k in started[:50] if isinstance(k, str))

    def stopped_by_command(self, key: str) -> None:
        self.stopped_key = key

    def current_key(self, report: dict) -> str:
        """Ключ поточного друку так, як його бачать події (для «стоп із CRM»)."""
        key = job_key(report)
        if key.startswith("n|") and key == self.local_base and self.local_key:
            return self.local_key
        return key

    def _effective(self, report: dict, state: str, now_s: float) -> tuple[str, float | None]:
        """Ключ друку й момент його початку (з принтера або перший побачений)."""
        key = job_key(report)
        if not key.startswith("n|"):
            return key, start_time(report)
        if state in ACTIVE:
            new_print = (
                self.local_key is None
                or self.local_base != key
                or self.last_state in ("finish", "failed", "idle")
            )
            if new_print:
                self.local_base = key
                self.local_since = now_s
                self.local_key = f"l{int(now_s)}|{key[2:]}"
            return self.local_key or key, self.local_since
        if state in ("finish", "failed") and self.local_base == key and self.local_key:
            return self.local_key, self.local_since
        # Кінцевий стан друку, якого стійка не бачила активним: початку не знаємо.
        return key, None

    def update(self, report: dict, now_s: float | None = None) -> list[dict]:
        now_s = time.time() if now_s is None else now_s
        state = state_of(report)
        if state == "unknown":
            return []
        first = not self.seen_any
        self.seen_any = True
        events: list[dict] = []
        key, started = self._effective(report, state, now_s)
        duration = round((now_s - started) / 60) if started else None
        if duration is not None and duration < 0:
            duration = None
        base = {"job_key": key, "job_name": job_name(report), "total_layers": _number(report.get("total_layer_num"), 0, 100_000, 0)}

        if state in ACTIVE:
            if key not in self.started_keys:
                self.started_keys.add(key)
                events.append({**base, "kind": "started", "duration_min": None, "error_code": ""})
            codes = self._error_codes(report)
            if codes and not self.error_active:
                error_key = f"{key}#{codes[0]}"
                if error_key not in self.error_keys:
                    self.error_keys.add(error_key)
                    events.append({**base, "kind": "error", "duration_min": None, "error_code": codes[0], "error_count": len(codes)})
            self.error_active = bool(codes)
        elif state in ("finish", "failed") and key not in self.terminal_keys:
            self.terminal_keys.add(key)
            if first:
                # Стійка щойно стартувала: кінець друку, якого вона не бачила, — лише свіжий.
                fresh = started is not None and now_s - started <= LATE_TERMINAL_MAX_S
            else:
                fresh = key in self.started_keys
            by_command = state == "failed" and self.stopped_key == key
            if fresh and not by_command:
                kind = "finished" if state == "finish" else "failed"
                events.append({**base, "kind": kind, "duration_min": duration, "error_code": ""})

        if state not in ACTIVE:
            self.error_active = False
        self.last_state = state
        # Пам'ять не росте безмежно: стійка працює тижнями.
        for bucket in (self.started_keys, self.terminal_keys, self.error_keys):
            if len(bucket) > 200:
                bucket.clear()
        return events

    @staticmethod
    def _error_codes(report: dict) -> list[str]:
        codes = [h["code"] for h in _hms_list(report.get("hms"))]
        error = print_error(report)
        if error:
            codes.insert(0, print_error_code(error))
        return codes


# -- команди ------------------------------------------------------------------


@dataclass(slots=True)
class Sequence:
    value: int = 0

    def next(self) -> str:
        self.value = self.value % 1_000_000 + 1
        return str(self.value)


def pushall(seq: Sequence) -> bytes:
    return _json({"pushing": {"sequence_id": seq.next(), "command": "pushall", "version": 1, "push_target": 1}})


def command_payload(action: str, seq: Sequence) -> bytes:
    if action in ("pause", "resume", "stop"):
        return _json({"print": {"sequence_id": seq.next(), "command": action, "param": ""}})
    if action in ("light_on", "light_off"):
        return _json({
            "system": {
                "sequence_id": seq.next(),
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "on" if action == "light_on" else "off",
                "led_on_time": 500,
                "led_off_time": 500,
                "loop_times": 0,
                "interval_time": 0,
            }
        })
    raise ValueError(f"невідома дія {action!r}")


def check_action(action: str, state: str) -> str:
    """Причина відмови або порожньо. Принтер сам ігнорує безглузде, але CRM має знати чому."""
    if action not in ACTIONS:
        return "bad_action"
    if action == "pause" and state != "running":
        return "not_printing"
    if action == "resume" and state != "pause":
        return "not_printing"
    if action == "stop" and state not in ACTIVE:
        return "not_printing"
    return ""


def _json(data: dict) -> bytes:
    return json.dumps(data, separators=(",", ":")).encode("utf-8")
