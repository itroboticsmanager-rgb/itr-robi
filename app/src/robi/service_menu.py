"""Приховане меню персоналу на самій стійці (D-071).

Відкривається довгим утриманням у лівому верхньому куті й PIN-кодом. PIN —
той самий шкільний PIN викладача, що на ноутбуках і планшетах класу: його
задає адмін у CRM («Система школи → Пристрої»), а стійка отримує лише сіль
і SHA-256 разом зі своїми налаштуваннями (`/api/device/settings`). Сам PIN
ніде не зберігається; розрахунок той самий, що в CRM
(`classroom-teacher-pin.ts`): SHA-256(сіль + PIN), hex малими.

Перевіряє PIN служба, а не сторінка: хеш у браузер не йде. Після вдалого
входу сторінка отримує одноразовий ключ сеансу на кілька хвилин, і кожна дія
меню його пред'являє. Кілька хибних спроб поспіль — пауза, щоб PIN не
підбирали перебором просто на екрані в холі.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

PIN_RE = re.compile(r"^\d{6}$")
SESSION_S = 180.0
MAX_FAILS = 5
LOCK_S = 300.0


@dataclass(frozen=True, slots=True)
class PinHash:
    salt: str
    sha256: str

    @staticmethod
    def parse(raw: object) -> "PinHash | None":
        """Із відповіді CRM. Криве поле — «PIN не задано», а не відмова всього набору."""
        if not isinstance(raw, dict):
            return None
        salt, digest = raw.get("salt"), raw.get("sha256")
        if isinstance(salt, str) and 0 < len(salt) <= 128 and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            return PinHash(salt, digest)
        return None

    def matches(self, pin: str) -> bool:
        actual = hashlib.sha256((self.salt + pin).encode("utf-8")).hexdigest()
        return hmac.compare_digest(actual, self.sha256)


class ServiceMenuGate:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._fails = 0
        self._locked_until = 0.0
        self._session: tuple[str, float] | None = None

    def login(self, pin: object, expected: PinHash | None) -> tuple[str | None, str]:
        """`(ключ сеансу, "")` або `(None, причина)`."""
        with self._lock:
            now = self._clock()
            if expected is None:
                return None, "pin_not_set"
            if now < self._locked_until:
                return None, "locked"
            if not isinstance(pin, str) or not PIN_RE.match(pin) or not expected.matches(pin):
                self._fails += 1
                if self._fails >= MAX_FAILS:
                    self._fails = 0
                    self._locked_until = now + LOCK_S
                    return None, "locked"
                return None, "wrong_pin"
            self._fails = 0
            token = secrets.token_urlsafe(18)
            self._session = (token, now + SESSION_S)
            return token, ""

    def check(self, token: object) -> bool:
        """Чи живий сеанс; кожна дія подовжує його."""
        with self._lock:
            if self._session is None or not isinstance(token, str):
                return False
            current, until = self._session
            now = self._clock()
            if now >= until or not hmac.compare_digest(current, token):
                return False
            self._session = (current, now + SESSION_S)
            return True

    def logout(self) -> None:
        with self._lock:
            self._session = None
