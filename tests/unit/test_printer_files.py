"""Картки принтерів (D-070, етап 2): шляхи, список, мініатюри, команди, сервіс файлів.

Справжньої картки тут немає: FTP підмінено фейком, а архів `.3mf` будується
так само, як його пише Bambu, — з дескрипторами даних і нулями в заголовках
(zipfile робить так само, коли пише в потік без перемотування).
"""

from __future__ import annotations

import io
import json
import ssl
import zipfile
from datetime import datetime

import pytest

from robi.printers.files import FileTarget, FilesService, files_base_from_ws
from robi.printers.sdcard import (
    Entry,
    SdError,
    ZipStreamScanner,
    parse_list_line,
    print_command,
    rename_paths,
    safe_name,
    safe_path,
    stream_thumbnail,
    timelapse_thumb_path,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40 + b"IEND\xaeB`\x82"


class _Unseekable(io.RawIOBase):
    """Потік без перемотування — тоді zipfile пише дескриптори, як Bambu."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:  # noqa: ANN001
        self.buf.extend(data)
        return len(data)


def bambu_3mf(plates: int = 1, gcode_size: int = 200_000) -> bytes:
    out = _Unseekable()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo("[Content_Types].xml"), "<Types/>" * 20, compress_type=zipfile.ZIP_DEFLATED)
        for n in range(1, plates + 1):
            z.writestr(zipfile.ZipInfo(f"Metadata/plate_{n}.png"), PNG + bytes([n]) * 0, compress_type=zipfile.ZIP_STORED)
            z.writestr(zipfile.ZipInfo(f"Metadata/plate_{n}_small.png"), PNG, compress_type=zipfile.ZIP_STORED)
        z.writestr(zipfile.ZipInfo("3D/3dmodel.model"), "x" * 5000, compress_type=zipfile.ZIP_DEFLATED)
        for n in range(1, plates + 1):
            z.writestr(zipfile.ZipInfo(f"Metadata/plate_{n}.gcode"), "G1 X0\n" * (gcode_size // 6), compress_type=zipfile.ZIP_DEFLATED)
    return bytes(out.buf)


# -- шляхи ------------------------------------------------------------------------------


def test_safe_path_allows_only_user_folders():
    assert safe_path("/cache/robi.3mf") == "/cache/robi.3mf"
    assert safe_path("/model/a.gcode.3mf") == "/model/a.gcode.3mf"
    assert safe_path("/Tiny.gcode.3mf") == "/Tiny.gcode.3mf"
    assert safe_path("/", directory=True) == "/"
    assert safe_path("/timelapse", directory=True) == "/timelapse"
    for bad in ("/logger/x.log", "/cache/../ipcam/x", "/cache/sub/x.3mf", "cache/x", "/cache", "/cache/a\x00b", "/ipcam", "/verify_job"):
        with pytest.raises(SdError):
            safe_path(bad)
    with pytest.raises(SdError):
        safe_path("/logger", directory=True)


def test_safe_name_only_printable_files():
    assert safe_name(" Робі.3mf ") == "Робі.3mf"
    for bad in ("../x.3mf", "a/b.3mf", "virus.exe", "", ".", "x\x01.3mf"):
        with pytest.raises(SdError):
            safe_name(bad)


# -- список ------------------------------------------------------------------------------


def test_list_line_parsing_with_and_without_year():
    now = datetime(2026, 11, 29, 14, 0)
    e = parse_list_line("-rw-rw-rw-   1 root  root     1024905 Jul 24 13:50 SpeedBoat Race.gcode", now)
    assert e == Entry("SpeedBoat Race.gcode", False, 1024905, "2026-07-24T13:50")
    old = parse_list_line("-rw-rw-rw-   1 root  root  9896540 Apr 04 2025 video_2025-04-04.avi", now)
    assert old.mtime == "2025-04-04T00:00"
    # Місяць «з майбутнього» без року — це торік.
    dec = parse_list_line("-rw-rw-rw- 1 root root 5 Dec 20 10:00 a.3mf", now)
    assert dec.mtime.startswith("2025-12-20")
    d = parse_list_line("drw-rw-rw-   1 root  root         0 Jan 01 1980 cache", now)
    assert d.is_dir and d.name == "cache"
    assert parse_list_line("total 12", now) is None


# -- мініатюри ----------------------------------------------------------------------------


def chunks(data: bytes, size: int):
    def retr(cb):
        for i in range(0, len(data), size):
            cb(data[i : i + size])
    return retr


@pytest.mark.parametrize("chunk", [1, 7, 4096, 65536])
def test_thumbnail_read_from_start_and_stops_early(chunk):
    data = bambu_3mf(plates=2, gcode_size=500_000)
    read = {"n": 0}

    def retr(cb):
        for i in range(0, len(data), chunk):
            read["n"] += min(chunk, len(data) - i)
            cb(data[i : i + chunk])

    thumb = stream_thumbnail(retr)
    assert thumb.data == PNG
    assert thumb.plates == (1, 2)
    # Читаємо лише початок: до моделі й gcode не доходимо.
    assert read["n"] < 20_000 + chunk


def test_thumbnail_absent_and_limits():
    out = _Unseekable()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo("3D/3dmodel.model"), "x" * 1000, compress_type=zipfile.ZIP_DEFLATED)
    with pytest.raises(SdError) as err:
        stream_thumbnail(chunks(bytes(out.buf), 512))
    assert err.value.code == "no_thumbnail"
    with pytest.raises(SdError) as err:
        stream_thumbnail(chunks(b"not a zip at all" * 10, 64))
    assert err.value.code == "no_thumbnail"
    scanner = ZipStreamScanner(max_bytes=100)
    with pytest.raises(SdError):
        scanner.feed(b"x" * 200)


def test_timelapse_thumb_path():
    assert timelapse_thumb_path("/timelapse/video_2025-04-04.avi") == "/timelapse/thumbnail/video_2025-04-04.jpg"
    assert timelapse_thumb_path("/cache/a.3mf") is None


# -- команда друку ------------------------------------------------------------------------


def test_print_command_3mf_and_gcode():
    cmd = print_command("/cache/Робі.3mf", plate=2, bed_leveling=True, timelapse=False, sequence_id="7")["print"]
    assert cmd["command"] == "project_file"
    assert cmd["param"] == "Metadata/plate_2.gcode"
    assert cmd["url"] == "file:///sdcard/cache/Робі.3mf"
    assert cmd["use_ams"] is False and cmd["bed_leveling"] is True and cmd["subtask_name"] == "Робі"
    g = print_command("/cache/a.gcode", plate=1, bed_leveling=False, timelapse=False, sequence_id="8")["print"]
    assert g == {"sequence_id": "8", "command": "gcode_file", "param": "/sdcard/cache/a.gcode"}
    with pytest.raises(SdError):
        print_command("/timelapse/v.avi", plate=1, bed_leveling=True, timelapse=False, sequence_id="1")
    with pytest.raises(SdError):
        print_command("/cache/a.3mf", plate=0, bed_leveling=True, timelapse=False, sequence_id="1")


def test_files_base_from_ws():
    assert files_base_from_ws("wss://realtime.itrobotics.com.ua") == "https://realtime.itrobotics.com.ua"
    assert files_base_from_ws("nonsense") == ""


# -- сервіс файлів -------------------------------------------------------------------------


class FakeCard:
    files = {"/cache/a.3mf": bambu_3mf(), "/cache/b.gcode": b"G1\n" * 10}
    deleted: list[str] = []
    renamed: list[tuple[str, str]] = []
    uploaded: dict[str, bytes] = {}
    opened = 0

    def __init__(self, host, code):  # noqa: ANN001
        self.host = host

    def open(self):
        FakeCard.opened += 1

    def close(self):
        pass

    def list_dir(self, path):  # noqa: ANN001
        return [Entry("a.3mf", False, len(self.files["/cache/a.3mf"]), "2026-11-29T10:00")]

    def stream(self, path, cb):  # noqa: ANN001
        chunks(self.files[path], 4096)(cb)

    def delete(self, path):  # noqa: ANN001
        if path not in self.files:
            raise SdError("not_found")
        FakeCard.deleted.append(path)

    def download(self, path, sink):  # noqa: ANN001
        sink.write(self.files[path])
        return len(self.files[path])

    def upload(self, directory, name, source, size=None):  # noqa: ANN001
        FakeCard.uploaded[f"{directory}/{name}"] = source.read()
        return f"{directory}/{name}"

    def rename(self, path, name):  # noqa: ANN001
        FakeCard.renamed.append((path, name))
        return path.rsplit("/", 1)[0] + "/" + name


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):  # noqa: ANN002
        return False


PRINTING = [False]


@pytest.fixture
def service(tmp_path):
    PRINTING[0] = False
    FakeCard.deleted, FakeCard.uploaded, FakeCard.opened, FakeCard.renamed = [], {}, 0, []
    sent: list[dict] = []
    requests: list = []

    def http_open(request, timeout=0):  # noqa: ANN001
        requests.append(request)
        if request.get_method() == "PUT":
            request.data.read()
            return FakeResponse(b"{}")
        return FakeResponse(b"model bytes for the printer")

    svc = FilesService(
        target=lambda pid: FileTarget(pid, "192.168.31.56", "12345678", "SN1", True, pid == 3 and PRINTING[0]) if pid == 3 else None,
        send=sent.append,
        link_connected=lambda: True,
        token=lambda: "device-token",
        files_base="https://realtime.example",
        cache_dir=str(tmp_path),
        card_factory=FakeCard,
        http_open=http_open,
    )
    return svc, sent, requests


def run_all(svc: FilesService) -> None:
    """Виконує чергу синхронно — без потоку."""
    while not svc._ops.empty() or not svc._thumb_jobs.empty():
        job = svc._ops.get_nowait() if not svc._ops.empty() else svc._thumb_jobs.get_nowait()
        try:
            (svc._do_thumb if "key" in job else svc._do_op)(job)
        finally:
            svc._pending_thumbs.discard(job.get("key", ""))


def test_handle_validates_before_queueing(service):
    svc, _sent, _ = service
    assert svc.handle({"action": "files_list", "printer_id": 99, "request_id": "req-1"}) == (False, "unknown_printer")
    assert svc.handle({"action": "files_list", "printer_id": 3}) == (False, "bad_request")
    assert svc.handle({"action": "files_delete", "printer_id": 3, "request_id": "req-1", "paths": ["/logger/x"]}) == (False, "bad_path")
    assert svc.handle({"action": "files_download", "printer_id": 3, "request_id": "req-1", "path": "/cache/a.3mf", "token": "short"}) == (False, "bad_request")
    assert svc.handle({"action": "files_upload", "printer_id": 3, "request_id": "req-1", "token": "t" * 32, "name": "x.exe"}) == (False, "bad_name")


def test_list_delete_and_results(service):
    svc, sent, _ = service
    assert svc.handle({"action": "files_list", "printer_id": 3, "request_id": "req-1", "path": "/cache"}) == (True, "")
    assert svc.handle({"action": "files_delete", "printer_id": 3, "request_id": "req-2", "paths": ["/cache/a.3mf", "/cache/zzz.3mf"]}) == (True, "")
    run_all(svc)
    listing = next(m for m in sent if m["type"] == "printers.files")
    assert listing["entries"][0]["name"] == "a.3mf" and listing["path"] == "/cache"
    result = next(m for m in sent if m["type"] == "printers.op")
    assert result["stage"] == "error" and result["deleted"] == ["/cache/a.3mf"] and result["failed"] == ["/cache/zzz.3mf"]


def test_thumbnail_is_cached_on_disk(service):
    svc, sent, _ = service
    item = {"path": "/cache/a.3mf", "size": 100, "mtime": "2026-11-29T10:00"}
    assert svc.handle({"action": "files_thumb", "printer_id": 3, "items": [item]}) == (True, "")
    run_all(svc)
    thumb = next(m for m in sent if m["type"] == "printers.thumb")
    assert thumb["mime"] == "image/png" and thumb["plates"] == [1]
    opened = FakeCard.opened
    sent.clear()
    assert svc.handle({"action": "files_thumb", "printer_id": 3, "items": [item]}) == (True, "")
    # Другий раз — із диска, без черги й без картки.
    assert sent and sent[0]["type"] == "printers.thumb" and svc._thumb_jobs.empty()
    assert FakeCard.opened == opened


def test_download_and_upload_go_through_vps(service):
    svc, sent, requests = service
    token = "a" * 32
    svc.handle({"action": "files_download", "printer_id": 3, "request_id": "req-3", "path": "/cache/b.gcode", "token": token})
    svc.handle({"action": "files_upload", "printer_id": 3, "request_id": "req-4", "token": "b" * 32, "name": "Робі.3mf", "dir": "/cache"})
    run_all(svc)
    put = requests[0]
    assert put.get_method() == "PUT" and put.full_url == f"https://realtime.example/printer-files/{token}"
    assert put.headers["Authorization"] == "Bearer device-token"
    assert FakeCard.uploaded == {"/cache/Робі.3mf": b"model bytes for the printer"}
    done = [m for m in sent if m["type"] == "printers.op" and m["stage"] == "done"]
    assert {m["op"] for m in done} == {"files_download", "files_upload"}
    assert json.dumps(done)  # повідомлення серіалізуються


# -- заливка на картку (02.12.2026) -------------------------------------------------------


class _DataConn:
    """З'єднання даних, як у принтера: на `unwrap` відповідає помилкою TLS."""

    opened: list["_DataConn"] = []

    def __init__(self, store: dict, path: str, cut_after: int | None = None) -> None:
        self.store, self.path, self.cut_after = store, path, cut_after
        self.unwrapped = False
        self.closed = False
        store[path] = b""
        _DataConn.opened.append(self)

    def sendall(self, data: bytes) -> None:
        if self.cut_after is not None and len(self.store[self.path]) >= self.cut_after:
            raise OSError("connection reset")
        self.store[self.path] += data

    def settimeout(self, value: float) -> None:
        pass

    def unwrap(self):
        self.unwrapped = True
        raise ssl.SSLError("EOF occurred in violation of protocol")

    def close(self) -> None:
        self.closed = True


class _FakeFtp:
    def __init__(self, *, lose_reply: bool = False, cut_after: int | None = None, truncate: int | None = None) -> None:
        self.files: dict[str, bytes] = {}
        self.lose_reply, self.cut_after, self.truncate = lose_reply, cut_after, truncate

    def voidcmd(self, cmd: str) -> str:
        return "200 ok"

    def transfercmd(self, cmd: str):
        return _DataConn(self.files, cmd.split(" ", 1)[1], self.cut_after)

    def voidresp(self) -> str:
        if self.lose_reply:
            raise EOFError("no reply")
        return "226 ok"

    def retrlines(self, cmd: str, callback) -> None:
        directory = cmd.split(" ", 1)[1].rstrip("/")
        for path, data in self.files.items():
            if path.rsplit("/", 1)[0] == directory:
                size = len(data) if self.truncate is None else self.truncate
                callback(f"-rw-rw-rw-   1 root  root  {size} Dec 02 18:54 {path.rsplit('/', 1)[1]}")

    def quit(self) -> None:
        pass


def _card_with(ftp: _FakeFtp):
    from robi.printers.sdcard import SdCard

    card = SdCard("192.168.31.126", "12345678")
    card._ftp = ftp  # type: ignore[assignment]
    card.open = lambda: setattr(card, "_ftp", ftp)  # type: ignore[method-assign]
    return card


def test_upload_closes_tls_properly_and_checks_size():
    """Без close_notify принтер не друкував жодного залитого файлу (03.12.2026)."""
    data = b"x" * 200_000
    ftp = _FakeFtp()
    _DataConn.opened.clear()
    assert _card_with(ftp).upload("/cache", "5CM.3mf", io.BytesIO(data), len(data)) == "/cache/5CM.3mf"
    assert ftp.files["/cache/5CM.3mf"] == data
    conn = _DataConn.opened[-1]
    assert conn.unwrapped and conn.closed


def test_upload_lost_final_reply_still_ok_when_file_is_whole():
    data = b"y" * 70_000
    ftp = _FakeFtp(lose_reply=True)
    assert _card_with(ftp).upload("/cache", "a.gcode", io.BytesIO(data), len(data)) == "/cache/a.gcode"


def test_upload_short_file_on_card_is_an_error():
    data = b"z" * 70_000
    with pytest.raises(SdError) as exc:
        _card_with(_FakeFtp(truncate=1000)).upload("/cache", "a.3mf", io.BytesIO(data), len(data))
    assert exc.value.code == "write_failed"


def test_upload_broken_transfer_is_an_error():
    data = b"z" * 300_000
    with pytest.raises(SdError) as exc:
        _card_with(_FakeFtp(cut_after=65536)).upload("/cache", "a.3mf", io.BytesIO(data), len(data))
    assert exc.value.code == "write_failed"


# -- перейменування (02.12.2026) ------------------------------------------------------------


def test_rename_paths_keep_folder_and_extension():
    assert rename_paths("/cache/5CM.3mf", "Ялинка 5 см.3mf") == ("/cache/5CM.3mf", "/cache/Ялинка 5 см.3mf")
    assert rename_paths("/cache/a.gcode.3mf", "b.gcode.3mf") == ("/cache/a.gcode.3mf", "/cache/b.gcode.3mf")
    assert rename_paths("/x.gcode", "y.GCODE") == ("/x.gcode", "/y.GCODE")
    cases = [
        ("/cache/a.gcode.3mf", "b.3mf", "bad_name"),  # губиться «.gcode» нарізаного
        ("/cache/a.3mf", "b.gcode", "bad_name"),
        ("/cache/a.3mf", ".3mf", "bad_name"),
        ("/cache/a.3mf", "../b.3mf", "bad_name"),
        ("/cache/a.3mf", "a.3mf", "same_name"),
        ("/timelapse/v.mp4", "w.mp4", "not_renamable"),
        ("/logger/a.3mf", "b.3mf", "bad_path"),
    ]
    for path, name, code in cases:
        with pytest.raises(SdError) as exc:
            rename_paths(path, name)
        assert exc.value.code == code, (path, name)


def test_rename_through_service_and_busy_printer(service):
    svc, sent, _ = service
    assert svc.handle({"action": "files_rename", "printer_id": 3, "request_id": "req-5", "path": "/cache/a.3mf", "name": "x.gcode"}) == (False, "bad_name")
    assert svc.handle({"action": "files_rename", "printer_id": 3, "request_id": "req-5", "path": "/cache/a.3mf", "name": "Нова.3mf"}) == (True, "")
    run_all(svc)
    assert FakeCard.renamed == [("/cache/a.3mf", "Нова.3mf")]
    done = next(m for m in sent if m["type"] == "printers.op")
    assert done["stage"] == "done" and done["path"] == "/cache/Нова.3mf" and done["op"] == "files_rename"
    PRINTING[0] = True
    assert svc.handle({"action": "files_rename", "printer_id": 3, "request_id": "req-6", "path": "/cache/a.3mf", "name": "Інша.3mf"}) == (False, "printer_busy")


def test_card_rename_checks_names_on_card():
    ftp = _FakeFtp()
    ftp.files = {"/cache/a.3mf": b"1" * 10, "/cache/b.3mf": b"2" * 10}
    renames: list[tuple[str, str]] = []

    def rename(src: str, dst: str) -> str:
        renames.append((src, dst))
        ftp.files[dst] = ftp.files.pop(src)
        return "250 ok"

    ftp.rename = rename  # type: ignore[attr-defined]
    card = _card_with(ftp)
    with pytest.raises(SdError) as exc:
        card.rename("/cache/a.3mf", "b.3mf")
    assert exc.value.code == "exists" and not renames
    with pytest.raises(SdError) as exc:
        card.rename("/cache/zzz.3mf", "c.3mf")
    assert exc.value.code == "not_found"
    assert card.rename("/cache/a.3mf", "c.3mf") == "/cache/c.3mf"
    assert renames == [("/cache/a.3mf", "/cache/c.3mf")] and "/cache/c.3mf" in ftp.files
