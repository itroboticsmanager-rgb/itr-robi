"""«Екран вимкнено», а стійка працює (D-071).

Стійка давно вже не просто вітрина: через неї CRM бачить 3D-принтери
(D-070), тримає канал команд і камеру. Справжнє вимкнення екрана засобами
Windows тут не годиться: Surface Go 2 працює в Modern Standby, і за
згаслим дисплеєм система за кілька секунд засинає разом із процесами
служби. Тому «вимкнено» — це чорна сторінка кіоску й нульова яскравість
підсвітки, а Windows вважає, що екран працює.

Звідки береться стан:

* **розклад** — `after_hours = "off"`: поза годинами роботи екран чорний;
* **вручну** — команда CRM `command.screen` або приховане меню на самій
  стійці: `off` / `on`. Ручне рішення діє до найближчої межі розкладу
  (відкриття чи закриття), потім знову керує розклад. Без розкладу межі
  немає — рішення діє, доки його не змінять;
* **дотик** — будить чорний екран на час бездіяльності, потім він гасне знову.

Чорним буває лише головний екран: QR, анкету чи меню, які щойно відкрили,
не ховаємо. Модуль без заліза й мережі — його перевіряють тести напряму.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

MANUAL_STATES = ("off", "on", "auto")
FILE = "screen.json"
#: Яскравість підсвітки, коли екран «вимкнено». Нуль на Surface ще світить
#: ледь-ледь (LCD), але чорна сторінка робить його невидимим у темряві.
DARK_BRIGHTNESS = 0


@dataclass(frozen=True, slots=True)
class Manual:
    state: str        # "off" | "on"
    #: Чи були години роботи в момент рішення. Коли це зміниться — рішення
    #: вичерпане (настала межа розкладу).
    open_now: bool


class ScreenControl:
    """Хоче розклад/людина темний екран і чи розбуджено його дотиком."""

    def __init__(self, directory: str | Path | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._path = Path(directory) / FILE if directory else None
        self._clock = clock
        self._lock = threading.Lock()
        self._manual: Manual | None = self._load()
        self._awake_until = 0.0

    # -- стан ----------------------------------------------------------------

    def set_manual(self, state: str, open_now: bool) -> None:
        if state not in MANUAL_STATES:
            raise ValueError(state)
        with self._lock:
            self._manual = None if state == "auto" else Manual(state, open_now)
            # «Вимкнути» гасить одразу, навіть якщо щойно хтось торкався.
            self._awake_until = 0.0
            self._save()

    def wake(self, seconds: float) -> None:
        with self._lock:
            self._awake_until = max(self._awake_until, self._clock() + max(1.0, seconds))

    def wanted_dark(self, *, open_now: bool, schedule_dark: bool) -> bool:
        """Що каже розклад або ручне рішення, без урахування дотику."""
        with self._lock:
            manual = self._manual
            if manual is not None and manual.open_now != open_now:
                # Межа розкладу пройдена — далі знову розклад.
                self._manual = manual = None
                self._save()
            if manual is not None:
                return manual.state == "off"
            return schedule_dark

    def dark(self, *, open_now: bool, schedule_dark: bool) -> bool:
        """Чи має бути екран чорним саме зараз."""
        if not self.wanted_dark(open_now=open_now, schedule_dark=schedule_dark):
            return False
        with self._lock:
            return self._clock() >= self._awake_until

    @property
    def manual(self) -> str:
        with self._lock:
            return self._manual.state if self._manual else "auto"

    # -- диск ----------------------------------------------------------------
    #
    # Ручне «вимкнено» переживає перезапуск служби: інакше кожен збій чи
    # оновлення вночі вмикав би екран у порожньому холі.

    def _load(self) -> Manual | None:
        if self._path is None:
            return None
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (
            isinstance(raw, dict) and raw.get("state") in ("off", "on")
            and isinstance(raw.get("open_now"), bool)
        ):
            return Manual(raw["state"], raw["open_now"])
        return None

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            if self._manual is None:
                self._path.unlink(missing_ok=True)
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            pending = self._path.with_suffix(".pending")
            pending.write_text(json.dumps({"state": self._manual.state, "open_now": self._manual.open_now}), encoding="utf-8")
            pending.replace(self._path)
        except OSError:
            # Не записали — рішення діє до перезапуску, кіоск не падає.
            pass
