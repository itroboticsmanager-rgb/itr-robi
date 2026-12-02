"""Яскравість екрана й системна гучність планшета (D-068).

Гучність — саме системна, а не застосунку: відео в галереї грає браузер
кіоску, а не процес ROBI, тож гучність лише «свого» процесу нічого б не
змінила. Ставиться через Core Audio (`IAudioEndpointVolume`) прямо з
`ctypes`, без сторонніх пакетів: на пристрої зайва залежність — зайва
причина не стартувати.

Яскравість — через WMI (`WmiMonitorBrightnessMethods`), як і в налаштуваннях
Windows, у ОДНОМУ довгоживучому PowerShell (`PowerShellWorker`): окремий
процес на кожен виклик на планшеті стартує до 15 с. Робиться лише при зміні
цілі й ніколи в головному циклі.

Будь-яка невдача — `False`, а не виняток: кіоск, що не зміг змінити
яскравість, лишається кіоском. Причину бачить CRM у звіті пристрою.
"""

from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Protocol


class SystemControls(Protocol):
    name: str

    def set_brightness(self, percent: int) -> bool: ...

    def get_brightness(self) -> int | None: ...

    def set_volume(self, percent: int) -> bool: ...


class FakeSystemControls:
    """Пам'ятає, що просили. Для тестів і не-Windows машин."""

    name = "fake"

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.brightness: list[int] = []
        self.volume: list[int] = []
        #: Що «стоїть» на екрані зараз — для повернення після чорного екрана.
        self.current_brightness: int | None = 70

    def set_brightness(self, percent: int) -> bool:
        self.brightness.append(percent)
        if self.ok:
            self.current_brightness = percent
        return self.ok

    def get_brightness(self) -> int | None:
        return self.current_brightness if self.ok else None

    def set_volume(self, percent: int) -> bool:
        self.volume.append(percent)
        return self.ok


class PowerShellWorker:
    """Один довгоживучий процес PowerShell для коротких команд WMI.

    Кожен окремий `powershell.exe` на Surface Go 2 під навантаженням кіоску
    (Edge, камера, принтери) стартує 8–15 с. 02.12.2026 саме тому яскравість
    о 14:00 так і лишилась на нулі: `set_brightness(100)` щоразу впирався в
    тайм-аут, CRM бачила `brightness=failed`, а екран — чорним у години
    роботи. Тут процес запускається один раз, далі команда триває частки
    секунди. Помер чи завис — вбиваємо, наступний виклик запускає новий.
    """

    def __init__(
        self,
        argv: list[str] | None = None,
        *,
        start_timeout: float = 60.0,
        timeout: float = 20.0,
    ) -> None:
        self._argv = argv or ["powershell", "-NoProfile", "-NonInteractive", "-Command", "-"]
        self._start_timeout = start_timeout
        self._timeout = timeout
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._fresh = True
        self._counter = 0

    def run(self, script: str) -> tuple[bool, str]:
        """Виконує `script` (один рядок PowerShell). (успіх, текстовий результат)."""
        with self._lock:
            try:
                proc = self._ensure()
            except (OSError, subprocess.SubprocessError, ValueError):
                return False, ""
            self._counter += 1
            token = f"{os.getpid()}-{self._counter}"
            line = (
                f"try {{ $__r = $({script}); [Console]::Out.WriteLine('<<ok {token}>>' + $__r) }} "
                f"catch {{ [Console]::Out.WriteLine('<<err {token}>>' + $_.Exception.Message) }}\n"
            )
            timeout = self._start_timeout if self._fresh else self._timeout
            try:
                assert proc.stdin is not None
                proc.stdin.write(line)
                proc.stdin.flush()
            except (OSError, ValueError):
                self._kill()
                return False, ""
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    self._kill()
                    return False, ""
                try:
                    got = self._lines.get(timeout=left)
                except queue.Empty:
                    continue
                if got is None:  # процес завершився
                    self._kill()
                    return False, ""
                for status in ("ok", "err"):
                    marker = f"<<{status} {token}>>"
                    if got.startswith(marker):
                        self._fresh = False
                        return status == "ok", got[len(marker):].strip()
                # Чужий рядок (залишок від команди, що колись перевищила час) — пропускаємо.

    def close(self) -> None:
        with self._lock:
            self._kill()

    def _ensure(self) -> "subprocess.Popen[str]":
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill()
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            self._argv,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._fresh = True
        threading.Thread(target=self._pump, args=(self._proc, self._lines), name="robi-powershell", daemon=True).start()
        return self._proc

    @staticmethod
    def _pump(proc: "subprocess.Popen[str]", lines: "queue.Queue[str | None]") -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                lines.put(raw.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


class WindowsSystemControls:
    name = "windows"

    def __init__(self, worker: PowerShellWorker | None = None) -> None:
        self._ps = worker or PowerShellWorker()

    def set_brightness(self, percent: int) -> bool:
        level = max(0, min(100, int(percent)))
        # Метод екземпляра, а не класу: виклик на класі WMI відхиляє як
        # «Invalid method Parameter(s)». Типи аргументів — рівно ті, що в схемі.
        ok, _ = self._ps.run(
            "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop; "
            f"Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=[uint32]0; Brightness=[byte]{level}}} -ErrorAction Stop | Out-Null"
        )
        return ok

    def get_brightness(self) -> int | None:
        """Поточна яскравість (0–100) або None, якщо WMI не відповів."""
        ok, out = self._ps.run(
            "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop "
            "| Select-Object -First 1).CurrentBrightness"
        )
        if not ok:
            return None
        try:
            value = int(out)
        except ValueError:
            return None
        return value if 0 <= value <= 100 else None

    def set_volume(self, percent: int) -> bool:
        try:
            return _set_master_volume(max(0, min(100, int(percent))) / 100.0)
        except OSError:
            return False


def make_system_controls() -> SystemControls:
    return WindowsSystemControls() if sys.platform == "win32" else FakeSystemControls()


# -- Core Audio через ctypes ------------------------------------------------
#
# Мінімум COM без comtypes: три інтерфейси, по одному-два методи кожного.
# Номери методів — позиції у vtable з mmdeviceapi.h / endpointvolume.h.

class _GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, text: str) -> "_GUID":
        h = text.replace("-", "")
        return cls(int(h[0:8], 16), int(h[8:12], 16), int(h[12:16], 16),
                   (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:32])))


_CLSID_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
_IID_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
_IID_ENDPOINT_VOLUME = "5CDF2C82-841E-4546-9722-0CF74078229A"
_CLSCTX_ALL = 0x17
_E_RENDER, _E_MULTIMEDIA = 0, 1


def _method(obj: ctypes.c_void_p, index: int, *argtypes):
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
    return prototype(vtable[index])


def _release(obj: ctypes.c_void_p) -> None:
    if obj:
        _method(obj, 2)(obj)


def _set_master_volume(level: float) -> bool:
    ole32 = ctypes.windll.ole32
    initialized = ole32.CoInitializeEx(None, 0x2) in (0, 1)  # STA; S_FALSE — уже ініціалізовано
    enumerator = ctypes.c_void_p()
    device = ctypes.c_void_p()
    volume = ctypes.c_void_p()
    try:
        clsid, iid = _GUID.parse(_CLSID_ENUMERATOR), _GUID.parse(_IID_ENUMERATOR)
        if ole32.CoCreateInstance(ctypes.byref(clsid), None, _CLSCTX_ALL, ctypes.byref(iid), ctypes.byref(enumerator)):
            return False
        get_default = _method(enumerator, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        if get_default(enumerator, _E_RENDER, _E_MULTIMEDIA, ctypes.byref(device)):
            return False
        iid_volume = _GUID.parse(_IID_ENDPOINT_VOLUME)
        activate = _method(device, 3, ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        if activate(device, ctypes.byref(iid_volume), _CLSCTX_ALL, None, ctypes.byref(volume)):
            return False
        set_scalar = _method(volume, 7, ctypes.c_float, ctypes.c_void_p)
        set_mute = _method(volume, 14, ctypes.c_int, ctypes.c_void_p)
        ok = set_scalar(volume, ctypes.c_float(level), None) == 0
        # Нуль у CRM означає «тиша»: вимикаємо звук, а не лише крутимо вниз.
        set_mute(volume, 1 if level == 0 else 0, None)
        return ok
    finally:
        _release(volume)
        _release(device)
        _release(enumerator)
        if initialized:
            ole32.CoUninitialize()


def read_master_volume() -> float | None:
    """Поточна гучність 0–1. Для перевірки на пристрої й у тестах на Windows."""
    if sys.platform != "win32":
        return None
    ole32 = ctypes.windll.ole32
    initialized = ole32.CoInitializeEx(None, 0x2) in (0, 1)
    enumerator, device, volume = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        clsid, iid = _GUID.parse(_CLSID_ENUMERATOR), _GUID.parse(_IID_ENUMERATOR)
        if ole32.CoCreateInstance(ctypes.byref(clsid), None, _CLSCTX_ALL, ctypes.byref(iid), ctypes.byref(enumerator)):
            return None
        if _method(enumerator, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            enumerator, _E_RENDER, _E_MULTIMEDIA, ctypes.byref(device)
        ):
            return None
        iid_volume = _GUID.parse(_IID_ENDPOINT_VOLUME)
        if _method(device, 3, ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            device, ctypes.byref(iid_volume), _CLSCTX_ALL, None, ctypes.byref(volume)
        ):
            return None
        level = ctypes.c_float()
        if _method(volume, 9, ctypes.POINTER(ctypes.c_float))(volume, ctypes.byref(level)):
            return None
        return float(level.value)
    finally:
        _release(volume)
        _release(device)
        _release(enumerator)
        if initialized:
            ole32.CoUninitialize()
