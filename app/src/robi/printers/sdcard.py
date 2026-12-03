"""Картка пам'яті принтера Bambu через FTPS (неявний TLS, порт 990) — D-070, етап 2.

Логін — `bblp` і той самий код доступу, що й для MQTT. Принтер (сервер
`BBL-P003`) не вміє MLSD, тож список береться з LIST і розбирається тут.

Мініатюра `.3mf` — PNG усередині архіву (`Metadata/plate_1.png`). REST сервер
не вміє (502), а читає картка повільно (~0,1 МБ/с), тож архів розбирається
потоком з початку й передача обривається, щойно картинку прочитано.

Шлях на картці перевіряє `safe_path`: лише теки моделей і таймлапсів. Службові
теки принтера (журнали, записи камери, прошивка) CRM не бачить і не чіпає.
"""

from __future__ import annotations

import ftplib
import re
import socket
import ssl
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Callable

PORT = 990
USERNAME = "bblp"

#: Теки, які показує й міняє CRM. Корінь — лише файли в ньому.
USER_DIRS = ("/cache", "/model", "/timelapse")
PRINTABLE = (".3mf", ".gcode")
MAX_THUMB_BYTES = 2_000_000
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_LIST_LINE = re.compile(
    r"^([d\-l])\S*\s+\d+\s+\S+\s+\S+\s+(\d+)\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{1,2}:\d{2}|\d{4})\s+(.+)$"
)
_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class SdError(Exception):
    """Збій картки. `code` — коротка причина для CRM."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def safe_path(path: object, *, directory: bool = False) -> str:
    """Нормалізований шлях або `SdError("bad_path")`.

    Дозволено: `/` (лише як тека), `/cache`, `/model`, `/timelapse`, файли
    просто в них і файли в корені. Жодних `..`, підтек і керівних символів.
    """
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 300:
        raise SdError("bad_path")
    if _BAD_CHARS.search(path) or "\\" in path:
        raise SdError("bad_path")
    parts = [p for p in path.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise SdError("bad_path")
    if directory:
        if not parts:
            return "/"
        if len(parts) == 1 and "/" + parts[0] in USER_DIRS:
            return "/" + parts[0]
        raise SdError("bad_path")
    if len(parts) == 1:
        # У корені — лише файли моделей: інакше під «файл» підійшли б службові
        # теки принтера (`/ipcam`, `/logger`).
        if "/" + parts[0] in USER_DIRS or not parts[0].lower().endswith(PRINTABLE):
            raise SdError("bad_path")
        return "/" + parts[0]
    if len(parts) == 2 and "/" + parts[0] in USER_DIRS:
        return "/" + "/".join(parts)
    raise SdError("bad_path")


def safe_name(name: object) -> str:
    """Ім'я файлу для заливки: без тек, керівних символів і дивних розширень."""
    if not isinstance(name, str):
        raise SdError("bad_name")
    name = name.strip()
    if not name or len(name) > 200 or "/" in name or "\\" in name or _BAD_CHARS.search(name) or name in (".", ".."):
        raise SdError("bad_name")
    if not name.lower().endswith(PRINTABLE):
        raise SdError("bad_name")
    return name


_MODEL_SUFFIXES = (".gcode.3mf", ".3mf", ".gcode")


def model_suffix(name: str) -> str:
    """Розширення моделі разом із «.gcode» нарізаного проєкту; немає — порожньо."""
    lower = name.lower()
    for suffix in _MODEL_SUFFIXES:
        if lower.endswith(suffix):
            return name[-len(suffix):]
    return ""


def rename_paths(path: object, new_name: object) -> tuple[str, str]:
    """Звідки й куди перейменувати файл моделі. Дзеркало `renameTarget` у CRM.

    Лише файли моделей (таймлапс тримає мініатюру за ім'ям), лише в межах своєї
    теки й з тим самим розширенням — інакше «перейменування» стало б переносом
    чи зміною типу файлу.
    """
    source = safe_path(path)
    old_name = source.rsplit("/", 1)[1]
    suffix = model_suffix(old_name)
    if not suffix:
        raise SdError("not_renamable")
    name = safe_name(new_name)
    if model_suffix(name).lower() != suffix.lower() or not name[: -len(suffix)].strip(" ."):
        raise SdError("bad_name")
    directory = source.rsplit("/", 1)[0] or "/"
    target = f"{directory.rstrip('/')}/{name}"
    if target == source:
        raise SdError("same_name")
    return source, target


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    is_dir: bool
    size: int
    mtime: str  # ISO без часової зони (як показує принтер)

    def as_dict(self) -> dict:
        return {"name": self.name, "dir": self.is_dir, "size": self.size, "mtime": self.mtime}


def parse_list_line(line: str, now: datetime | None = None) -> Entry | None:
    """Рядок LIST (стиль `ls -l`) → `Entry`. Невідомий формат — None."""
    match = _LIST_LINE.match(line.strip())
    if not match:
        return None
    kind, size, mon, day, time_or_year, name = match.groups()
    month = _MONTHS.get(mon.lower())
    if month is None:
        return None
    now = now or datetime.now()
    if ":" in time_or_year:
        hour, minute = (int(x) for x in time_or_year.split(":"))
        year = now.year
        # LIST без року — останні пів року; «майбутній» місяць значить торік.
        if (month, int(day)) > (now.month, now.day):
            year -= 1
    else:
        year, hour, minute = int(time_or_year), 0, 0
    try:
        stamp = datetime(year, month, int(day), hour, minute).isoformat(timespec="minutes")
    except ValueError:
        stamp = ""
    return Entry(name=name, is_dir=kind == "d", size=int(size), mtime=stamp)


class _ImplicitFtps(ftplib.FTP_TLS):
    """FTPS з неявним TLS: рукостискання одразу на 990, а не `AUTH TLS` потім."""

    def __init__(self, context: ssl.SSLContext, timeout: float) -> None:
        super().__init__(context=context, timeout=timeout)
        self._sock: socket.socket | None = None

    @property
    def sock(self):  # type: ignore[override]
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):  # type: ignore[override]
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        # Сесія TLS спільна з керуючим з'єднанням — так вимагає сервер принтера.
        conn = self.context.wrap_socket(conn, session=self.sock.session)
        return conn, size


def _context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class SdCard:
    """Одне з'єднання з карткою одного принтера. Не потокобезпечне."""

    def __init__(self, host: str, access_code: str, *, timeout: float = 20.0) -> None:
        self.host = host
        self._code = access_code
        self._timeout = timeout
        self._ftp: _ImplicitFtps | None = None

    def open(self) -> None:
        if self._ftp is not None:
            return
        ftp = _ImplicitFtps(_context(), self._timeout)
        try:
            ftp.connect(self.host, PORT)
            ftp.login(USERNAME, self._code)
            ftp.prot_p()
        except ftplib.error_perm as exc:
            raise SdError("auth", str(exc)) from exc
        except (OSError, ssl.SSLError, ftplib.Error) as exc:
            raise SdError("unreachable", str(exc)) from exc
        self._ftp = ftp

    def close(self) -> None:
        ftp, self._ftp = self._ftp, None
        if ftp is None:
            return
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001 — закриваємо як вийде
            try:
                ftp.close()
            except Exception:  # noqa: BLE001
                pass

    @property
    def ftp(self) -> _ImplicitFtps:
        if self._ftp is None:
            self.open()
        assert self._ftp is not None
        return self._ftp

    # -- читання ------------------------------------------------------------------

    def list_dir(self, path: str) -> list[Entry]:
        path = safe_path(path, directory=True)
        lines: list[str] = []
        try:
            self.ftp.retrlines(f"LIST {path}", lines.append)
        except ftplib.error_perm as exc:
            raise SdError("not_found", str(exc)) from exc
        entries = [e for e in (parse_list_line(line) for line in lines) if e is not None]
        if path == "/":
            # Корінь: лише теки моделей/таймлапсів і файли — без службових тек.
            entries = [e for e in entries if (not e.is_dir) or ("/" + e.name) in USER_DIRS]
        else:
            entries = [e for e in entries if not e.is_dir]
        return entries

    def stream(self, path: str, callback: Callable[[bytes], None]) -> None:
        """Читання файлу потоком; виняток із `callback` обриває передачу."""
        path = safe_path(path) if not path.startswith("/timelapse/thumbnail/") else path
        ftp = self.ftp
        ftp.voidcmd("TYPE I")
        try:
            conn = ftp.transfercmd(f"RETR {path}")
        except ftplib.error_perm as exc:
            raise SdError("not_found", str(exc)) from exc
        finished = False
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    finished = True
                    break
                callback(chunk)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            if finished:
                try:
                    ftp.voidresp()
                except (ftplib.Error, EOFError, OSError):
                    self.close()
            else:
                # Обірвана передача лишає сервер у невизначеному стані — нове з'єднання.
                self.close()

    def download(self, path: str, sink: BinaryIO) -> int:
        path = safe_path(path)
        total = 0

        def write(chunk: bytes) -> None:
            nonlocal total
            total += len(chunk)
            sink.write(chunk)

        try:
            self.ftp.retrbinary(f"RETR {path}", write, blocksize=65536)
        except ftplib.error_perm as exc:
            raise SdError("not_found", str(exc)) from exc
        return total

    # -- зміни -----------------------------------------------------------------------

    def delete(self, path: str) -> None:
        path = safe_path(path)
        try:
            self.ftp.delete(path)
        except ftplib.error_perm as exc:
            raise SdError("not_found", str(exc)) from exc

    def upload(self, directory: str, name: str, source: BinaryIO, size: int | None = None) -> str:
        """Запис файлу на картку.

        Як `storbinary`, але без його падіння: після передачі з'єднання даних
        закриваємо за правилами TLS (`unwrap`, close_notify), а помилку, якою сервер
        FTPS принтера Bambu на це відповідає, ковтаємо (02.12.2026, F-22).

        ⚠️ Без `unwrap` не можна: 02–03.12.2026 жоден файл, залитий так, не друкувався
        (0500_C010), хоча розмір на картці збігався, — принтер вважає обірвану TLS-передачу
        зіпсованою, а мініатюра з початку архіву при цьому читається. Підсумкову відповідь
        сервера читаємо м'яко, а «готово» вирішує розмір файлу на картці.
        """
        directory = safe_path(directory, directory=True)
        name = safe_name(name)
        target = f"{directory.rstrip('/')}/{name}"
        ftp = self.ftp
        ftp.voidcmd("TYPE I")
        try:
            conn = ftp.transfercmd(f"STOR {target}")
        except ftplib.error_perm as exc:
            raise SdError("write_failed", str(exc)) from exc
        sent = 0
        try:
            while True:
                chunk = source.read(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
                sent += len(chunk)
        except (OSError, ssl.SSLError) as exc:
            self._drop_quietly(conn)
            self.close()
            raise SdError("write_failed", f"обрив передачі: {exc}") from exc
        self._finish_data(conn)
        try:
            ftp.voidresp()
        except ftplib.error_perm as exc:
            raise SdError("write_failed", str(exc)) from exc
        except (ftplib.Error, EOFError, OSError):
            # Відповідь загубилась — з'єднання вже ненадійне; розмір перевіримо наново.
            self.close()
        expected = sent if size is None else size
        actual = self._size_on_card(directory, name)
        if actual is None:
            raise SdError("write_failed", "файлу немає на картці після запису")
        if actual != expected:
            raise SdError("write_failed", f"на картці {actual} Б замість {expected} Б")
        return target

    def rename(self, path: str, new_name: str) -> str:
        source, target = rename_paths(path, new_name)
        directory, name = target.rsplit("/", 1)
        directory = directory or "/"
        names = {e.name for e in self.list_dir(directory)}
        if name in names:
            raise SdError("exists")
        if source.rsplit("/", 1)[1] not in names:
            raise SdError("not_found")
        try:
            self.ftp.rename(source, target)
        except ftplib.error_perm as exc:
            raise SdError("rename_failed", str(exc)) from exc
        if self._size_on_card(directory, name) is None:
            raise SdError("rename_failed", "після перейменування файлу немає")
        return target

    @staticmethod
    def _finish_data(conn: socket.socket) -> None:
        """Закрити з'єднання даних після УСПІШНОЇ передачі: close_notify, потім close."""
        try:
            conn.settimeout(10)
            conn.unwrap()  # type: ignore[attr-defined]
        except (OSError, ssl.SSLError, ValueError, AttributeError):
            pass  # сервер принтера відповідає на close_notify помилкою — файл уже дописано
        finally:
            SdCard._drop_quietly(conn)

    @staticmethod
    def _drop_quietly(conn: socket.socket) -> None:
        try:
            conn.close()
        except OSError:
            pass

    def _size_on_card(self, directory: str, name: str) -> int | None:
        for entry in self.list_dir(directory):
            if entry.name == name:
                return entry.size
        return None


# -- мініатюри --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Thumbnail:
    data: bytes
    mime: str
    #: Номери столів у `.3mf` (Metadata/plate_N.gcode) — для вибору при друці.
    plates: tuple[int, ...]


_PLATE_GCODE = re.compile(r"^Metadata/plate_(\d+)\.gcode$")
_PLATE_PNG = re.compile(r"^Metadata/plate_(\d+)\.png$")


class _Found(Exception):
    """Мініатюру знайдено — передачу можна обривати."""


_PNG_END = b"IEND\xaeB`\x82"


class ZipStreamScanner:
    """Розбирає `.3mf` ПОТОКОМ з початку файлу (REST принтер не вміє).

    Bambu пише архів з дескрипторами даних (біт 3): розмір частини стоїть ПІСЛЯ
    неї, а в заголовку — нуль. Межу частини знаходимо так: deflate — сам
    декодер (`unused_data`), нестиснутий PNG — за кінцевим блоком `IEND`.
    Мініатюри столів (`plate_N.png`) лежать поспіль на початку архіву; щойно
    після них іде інша частина — читати далі нема чого, передача обривається.
    """

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.seen = 0
        self.plates: set[int] = set()
        self.png: bytes | None = None
        self._buf = bytearray()
        self._entry: dict | None = None
        self._inflate = None
        self._out = bytearray()
        self._skip_descriptor = False

    def feed(self, chunk: bytes) -> None:
        self.seen += len(chunk)
        if self.seen > self.max_bytes:
            if self.png is not None:
                raise _Found()
            raise SdError("thumbnail_too_far")
        self._buf.extend(chunk)
        self._pump()

    def _header(self) -> bool:
        if self._skip_descriptor:
            if len(self._buf) < 16:
                return False
            del self._buf[: 16 if self._buf[:4] == b"PK\x07\x08" else 12]
            self._skip_descriptor = False
        if len(self._buf) < 30:
            return False
        if self._buf[:4] != b"PK\x03\x04":
            # Зміст архіву — частини скінчились.
            raise _Found() if self.png is not None else SdError("no_thumbnail")
        flags, method = struct.unpack_from("<HH", self._buf, 6)
        comp_size, = struct.unpack_from("<I", self._buf, 18)
        name_len, extra_len = struct.unpack_from("<HH", self._buf, 26)
        head = 30 + name_len + extra_len
        if len(self._buf) < head:
            return False
        name = bytes(self._buf[30 : 30 + name_len]).decode("utf-8", errors="replace")
        is_png = name.lower().endswith(".png")
        if self.png is not None and not is_png:
            raise _Found()  # мініатюри скінчились — далі моделі й gcode
        del self._buf[:head]
        descriptor = bool(flags & 8)
        if method == 0 and descriptor and comp_size == 0:
            if not is_png:
                raise SdError("unsupported_compression")
            mode = "png"
        elif method == 0:
            mode = "stored"
        elif method == 8:
            mode = "deflate"
        else:
            raise SdError("unsupported_compression")
        self._entry = {"name": name, "mode": mode, "left": comp_size, "descriptor": descriptor}
        self._inflate = zlib.decompressobj(-15) if mode == "deflate" else None
        self._out = bytearray()
        return True

    def _pump(self) -> None:
        while True:
            if self._entry is None and not self._header():
                return
            entry = self._entry
            assert entry is not None
            keep = bool(_PLATE_PNG.match(entry["name"]))
            if entry["mode"] == "deflate":
                data = bytes(self._buf)
                self._buf.clear()
                out = self._inflate.decompress(data)
                if keep:
                    self._out.extend(out)
                if not self._inflate.eof:
                    self._check_size()
                    return
                self._buf.extend(self._inflate.unused_data)
            elif entry["mode"] == "png":
                end = self._buf.find(_PNG_END)
                if end < 0:
                    # Хвіст лишаємо: маркер міг розрізатися між шматками.
                    cut = max(0, len(self._buf) - len(_PNG_END))
                    self._out.extend(self._buf[:cut])
                    del self._buf[:cut]
                    self._check_size()
                    return
                end += len(_PNG_END)
                self._out.extend(self._buf[:end])
                del self._buf[:end]
            else:  # stored із відомим розміром
                take = min(entry["left"], len(self._buf))
                self._out.extend(self._buf[:take])
                del self._buf[:take]
                entry["left"] -= take
                if entry["left"] > 0:
                    self._check_size()
                    return
            self._entry = None
            self._skip_descriptor = entry["descriptor"]
            match = _PLATE_PNG.match(entry["name"])
            if match and self._out.startswith(b"\x89PNG"):
                self.plates.add(int(match.group(1)))
                if self.png is None:
                    self.png = bytes(self._out)
            self._out = bytearray()

    def _check_size(self) -> None:
        if len(self._out) > MAX_THUMB_BYTES:
            raise SdError("thumbnail_too_large")


def stream_thumbnail(retr: Callable[[Callable[[bytes], None]], None], *, max_bytes: int = 3_000_000) -> Thumbnail:
    """Мініатюра `.3mf` потоком; `retr(callback)` — читання файлу з початку."""
    scanner = ZipStreamScanner(max_bytes)
    try:
        retr(scanner.feed)
    except _Found:
        pass
    if scanner.png is None:
        raise SdError("no_thumbnail")
    # Столи — з мініатюр `plate_N.png`, що лежать на початку архіву.
    return Thumbnail(data=scanner.png, mime="image/png", plates=tuple(sorted(scanner.plates)))


def timelapse_thumb_path(path: str) -> str | None:
    """`/timelapse/video_….avi` → `/timelapse/thumbnail/video_….jpg`."""
    if not path.startswith("/timelapse/") or "." not in path:
        return None
    stem = path[len("/timelapse/") :].rsplit(".", 1)[0]
    return f"/timelapse/thumbnail/{stem}.jpg"


# -- команди друку ------------------------------------------------------------------------


def print_command(path: str, *, plate: int, bed_leveling: bool, timelapse: bool, sequence_id: str) -> dict:
    """MQTT-команда «друкувати файл з картки» для A1 / P1 (локальна мережа).

    `.3mf` — `project_file` зі столом `Metadata/plate_N.gcode`; `.gcode` —
    `gcode_file`. AMS не використовується: пластик з котушки на принтері.
    """
    path = safe_path(path)
    lower = path.lower()
    name = path.rsplit("/", 1)[-1]
    if lower.endswith(".3mf"):
        if not 1 <= plate <= 64:
            raise SdError("bad_plate")
        return {
            "print": {
                "sequence_id": sequence_id,
                "command": "project_file",
                "param": f"Metadata/plate_{plate}.gcode",
                # Файл на власній картці принтера. `ftp://…` (як для X1 / P1 у відкритих
                # реалізаціях) A1 mini не відкриває: 0500_C010 на кожен друк з CRM (03.12.2026).
                "url": f"file:///sdcard{path}",
                "md5": "",
                "subtask_name": name.rsplit(".", 1)[0][:100],
                "project_id": "0",
                "profile_id": "0",
                "task_id": "0",
                "subtask_id": "0",
                "bed_type": "auto",
                "bed_leveling": bed_leveling,
                "flow_cali": False,
                "vibration_cali": False,
                "layer_inspect": False,
                "timelapse": timelapse,
                "use_ams": False,
                "ams_mapping": [],
            }
        }
    if lower.endswith(".gcode"):
        return {"print": {"sequence_id": sequence_id, "command": "gcode_file", "param": f"/sdcard{path}"}}
    raise SdError("not_printable")
