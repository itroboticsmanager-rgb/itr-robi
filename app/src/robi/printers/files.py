"""Файли на картках принтерів: список, мініатюри, видалення, передача (D-070, етап 2).

Окремий робочий потік, бо картка повільна (~0,1 МБ/с): таймлапс на 10 МБ — це
хвилина, і стан наживо не має чекати на неї. Дії (список, видалення, передача)
йдуть раніше за мініатюри; мініатюри кешуються на диску назавжди (ключ —
принтер, шлях, розмір і час файлу), тож повторно картка не читається.

Великі файли між CRM і стійкою ходять через ws-server на VPS
(`/printer-files/<token>`): Vercel не пропускає відповідей понад 4,5 МБ.
Відповіді в CRM — повідомленнями `printers.files`, `printers.thumb`,
`printers.op` у той самий real-time канал, що й стан.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import queue
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .sdcard import SdCard, SdError, rename_paths, safe_name, safe_path, stream_thumbnail, timelapse_thumb_path

FILE_ACTIONS = ("files_list", "files_thumb", "files_delete", "files_download", "files_upload", "files_rename")
MAX_TRANSFER = 300 * 1024 * 1024
MAX_THUMB_SEND = 200_000
THUMB_BATCH = 40
IDLE_CLOSE_S = 30.0
PROGRESS_EVERY_S = 2.0
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
_REQUEST = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _log(line: str) -> None:
    try:
        print(f"{time.strftime('%H:%M:%S')} printer-files: {line}", flush=True)
    except Exception:  # noqa: BLE001
        pass


@dataclass(frozen=True, slots=True)
class FileTarget:
    """Те, що треба знати про принтер для роботи з карткою."""

    id: int
    host: str
    access_code: str
    serial: str
    online: bool
    #: Друк іде (або на паузі) — перейменування на картці тоді відхиляється.
    printing: bool = False


class FilesService:
    def __init__(
        self,
        *,
        target: Callable[[int], FileTarget | None],
        send: Callable[[dict], None],
        link_connected: Callable[[], bool],
        token: Callable[[], str],
        files_base: str,
        cache_dir: str = "",
        card_factory: Callable[[str, str], SdCard] = SdCard,
        http_open: Callable[..., object] = urllib.request.urlopen,
    ) -> None:
        self._target = target
        self._send = send
        self._link_connected = link_connected
        self._token = token
        self._files_base = files_base.rstrip("/")
        self._thumbs = Path(cache_dir) / "thumbs" if cache_dir else None
        self._card_factory = card_factory
        self._http_open = http_open
        self._ops: "queue.Queue[dict]" = queue.Queue(maxsize=50)
        self._thumb_jobs: "queue.Queue[dict]" = queue.Queue(maxsize=400)
        self._pending_thumbs: set[str] = set()
        self._cards: dict[int, tuple[SdCard, float]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- життєвий цикл -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="printer-files", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # -- команди з CRM ------------------------------------------------------------

    def handle(self, payload: dict) -> tuple[bool, str]:
        """Перевірка й постановка в чергу. Відповідь — одразу; результат прийде пізніше."""
        action = payload.get("action")
        try:
            printer_id = int(payload.get("printer_id"))
        except (TypeError, ValueError):
            return False, "unknown_printer"
        target = self._target(printer_id)
        if target is None:
            return False, "unknown_printer"
        if not target.online:
            return False, "printer_offline"
        if action == "files_rename" and target.printing:
            # Файл друку зараз читається з картки — не чіпаємо жоден, щоб не вгадувати.
            return False, "printer_busy"
        if not self._files_base and action in ("files_download", "files_upload"):
            return False, "files_not_configured"
        request_id = payload.get("request_id")
        if action != "files_thumb" and (not isinstance(request_id, str) or not _REQUEST.match(request_id)):
            return False, "bad_request"
        try:
            job = self._validate(action, payload, printer_id)
        except SdError as exc:
            return False, exc.code
        if action == "files_thumb":
            for item in job["items"]:
                key = self._thumb_key(target, item)
                if key in self._pending_thumbs:
                    continue
                cached = self._cached_thumb(key)
                if cached is not False:
                    self._send_thumb(printer_id, item["path"], cached)
                    continue
                try:
                    self._thumb_jobs.put_nowait({**item, "printer_id": printer_id, "key": key})
                    self._pending_thumbs.add(key)
                except queue.Full:
                    return False, "busy"
            return True, ""
        try:
            self._ops.put_nowait({**job, "action": action, "printer_id": printer_id, "request_id": request_id})
        except queue.Full:
            return False, "busy"
        return True, ""

    @staticmethod
    def _validate(action: object, payload: dict, printer_id: int) -> dict:
        if action == "files_list":
            return {"path": safe_path(payload.get("path", "/"), directory=True)}
        if action == "files_thumb":
            raw = payload.get("items")
            if not isinstance(raw, list) or not raw:
                raise SdError("bad_request")
            items = []
            for item in raw[:THUMB_BATCH]:
                if not isinstance(item, dict):
                    continue
                path = safe_path(item.get("path"))
                if not (path.lower().endswith(".3mf") or path.startswith("/timelapse/")):
                    continue
                size = item.get("size")
                items.append({"path": path, "size": int(size) if isinstance(size, int) else 0, "mtime": str(item.get("mtime", ""))[:20]})
            if not items:
                raise SdError("bad_request")
            return {"items": items}
        if action == "files_delete":
            raw = payload.get("paths")
            if not isinstance(raw, list) or not 1 <= len(raw) <= 500:
                raise SdError("bad_request")
            return {"paths": [safe_path(p) for p in raw]}
        if action == "files_rename":
            source, target = rename_paths(payload.get("path"), payload.get("name"))
            return {"path": source, "name": target.rsplit("/", 1)[1]}
        if action == "files_download":
            token = payload.get("token")
            if not isinstance(token, str) or not _TOKEN.match(token):
                raise SdError("bad_request")
            return {"path": safe_path(payload.get("path")), "token": token}
        if action == "files_upload":
            token = payload.get("token")
            if not isinstance(token, str) or not _TOKEN.match(token):
                raise SdError("bad_request")
            return {
                "token": token,
                "name": safe_name(payload.get("name")),
                "dir": safe_path(payload.get("dir", "/cache"), directory=True),
            }
        raise SdError("bad_action")

    # -- робочий потік --------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._ops.get_nowait()
            except queue.Empty:
                try:
                    job = self._thumb_jobs.get(timeout=1.0)
                except queue.Empty:
                    self._close_idle()
                    continue
            try:
                if "key" in job:
                    self._do_thumb(job)
                else:
                    self._do_op(job)
            except Exception as exc:  # noqa: BLE001 — потік мусить жити
                _log(f"{job.get('action', 'thumb')}: збій {type(exc).__name__}: {exc}")
                self._drop_card(job["printer_id"])
                if "key" not in job:
                    self._op_result(job, False, error=getattr(exc, "code", "failed"))
            finally:
                if "key" in job:
                    self._pending_thumbs.discard(job["key"])

    def _card(self, printer_id: int) -> SdCard:
        cached = self._cards.get(printer_id)
        if cached is not None:
            card, _ = cached
            self._cards[printer_id] = (card, time.monotonic())
            return card
        target = self._target(printer_id)
        if target is None:
            raise SdError("unknown_printer")
        card = self._card_factory(target.host, target.access_code)
        card.open()
        self._cards[printer_id] = (card, time.monotonic())
        return card

    def _drop_card(self, printer_id: int) -> None:
        cached = self._cards.pop(printer_id, None)
        if cached is not None:
            cached[0].close()

    def _close_idle(self) -> None:
        now = time.monotonic()
        for printer_id, (card, used) in list(self._cards.items()):
            if now - used > IDLE_CLOSE_S:
                card.close()
                self._cards.pop(printer_id, None)

    # -- дії -----------------------------------------------------------------------------

    def _do_op(self, job: dict) -> None:
        action = job["action"]
        printer_id = job["printer_id"]
        if action == "files_list":
            card = self._card(printer_id)
            entries = card.list_dir(job["path"])
            self._emit({
                "type": "printers.files",
                "printer_id": printer_id,
                "request_id": job["request_id"],
                "path": job["path"],
                "entries": [e.as_dict() for e in entries[:3000]],
            })
            return
        if action == "files_delete":
            card = self._card(printer_id)
            deleted, failed = [], []
            for path in job["paths"]:
                try:
                    card.delete(path)
                    deleted.append(path)
                except SdError:
                    failed.append(path)
                    self._drop_card(printer_id)
                    card = self._card(printer_id)
            _log(f"принтер {printer_id}: видалено {len(deleted)}, не вдалося {len(failed)}")
            self._op_result(job, not failed, deleted=deleted, failed=failed)
            return
        if action == "files_rename":
            card = self._card(printer_id)
            target = card.rename(job["path"], job["name"])
            _log(f"принтер {printer_id}: перейменовано {job['path']} → {target}")
            self._op_result(job, True, path=target, name=job["name"])
            return
        if action == "files_download":
            self._download(job)
            return
        if action == "files_upload":
            self._upload(job)
            return

    def _download(self, job: dict) -> None:
        card = self._card(job["printer_id"])
        progress = self._progress(job)
        with tempfile.TemporaryFile() as tmp:
            sink = _CountingWriter(tmp, progress, MAX_TRANSFER)
            card.download(job["path"], sink)
            size = tmp.tell()
            tmp.seek(0)
            name = job["path"].rsplit("/", 1)[-1]
            request = urllib.request.Request(
                f"{self._files_base}/printer-files/{job['token']}",
                data=tmp,
                method="PUT",
                headers={
                    "Authorization": f"Bearer {self._token()}",
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                    "X-File-Name": urllib.parse.quote(name),
                },
            )
            with self._http_open(request, timeout=300) as response:  # type: ignore[attr-defined]
                response.read(256)
        self._op_result(job, True, token=job["token"], name=name, size=size)

    def _upload(self, job: dict) -> None:
        request = urllib.request.Request(
            f"{self._files_base}/printer-files/{job['token']}/device",
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        progress = self._progress(job)
        with tempfile.TemporaryFile() as tmp:
            with self._http_open(request, timeout=300) as response:  # type: ignore[attr-defined]
                writer = _CountingWriter(tmp, None, MAX_TRANSFER)
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    writer.write(chunk)
            size = tmp.tell()
            tmp.seek(0)
            card = self._card(job["printer_id"])
            target = card.upload(job["dir"], job["name"], _CountingReader(tmp, progress, size), size)
        _log(f"принтер {job['printer_id']}: залито {target} ({size // 1024} КБ)")
        self._op_result(job, True, path=target, size=size)

    def _do_thumb(self, job: dict) -> None:
        card = self._card(job["printer_id"])
        path = job["path"]
        thumb: tuple[bytes, str, list[int]] | None
        try:
            if path.startswith("/timelapse/"):
                tpath = timelapse_thumb_path(path)
                buf = io.BytesIO()
                card.stream(tpath or "", buf.write)
                thumb = (buf.getvalue(), "image/jpeg", []) if buf.getvalue()[:2] == b"\xff\xd8" else None
            else:
                found = stream_thumbnail(lambda cb: card.stream(path, cb))
                thumb = (shrink_png(found.data), "image/png", list(found.plates))
        except SdError as exc:
            if exc.code in ("unreachable", "auth"):
                raise
            thumb = None
        self._store_thumb(job["key"], thumb)
        self._send_thumb(job["printer_id"], path, thumb)

    # -- кеш мініатюр -------------------------------------------------------------------

    @staticmethod
    def _thumb_key(target: FileTarget, item: dict) -> str:
        raw = f"{target.serial}|{item['path']}|{item.get('size', 0)}|{item.get('mtime', '')}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _cached_thumb(self, key: str) -> tuple[bytes, str, list[int]] | None | bool:
        """Кеш: кортеж — мініатюра; None — відомо, що її немає; False — не в кеші."""
        if self._thumbs is None:
            return False  # type: ignore[return-value]
        meta = self._thumbs / f"{key}.json"
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False  # type: ignore[return-value]
        if not info.get("ok"):
            return None
        try:
            data = (self._thumbs / f"{key}.bin").read_bytes()
        except OSError:
            return False  # type: ignore[return-value]
        return data, str(info.get("mime", "image/png")), list(info.get("plates", []))

    def _store_thumb(self, key: str, thumb: tuple[bytes, str, list[int]] | None) -> None:
        if self._thumbs is None:
            return
        try:
            self._thumbs.mkdir(parents=True, exist_ok=True)
            if thumb is not None:
                (self._thumbs / f"{key}.bin").write_bytes(thumb[0])
            info = {"ok": thumb is not None, "mime": thumb[1] if thumb else "", "plates": thumb[2] if thumb else []}
            (self._thumbs / f"{key}.json").write_text(json.dumps(info), encoding="utf-8")
        except OSError as exc:
            _log(f"кеш мініатюр не записано: {type(exc).__name__}")

    def _send_thumb(self, printer_id: int, path: str, thumb) -> None:  # noqa: ANN001
        if thumb is False:
            return
        message: dict = {"type": "printers.thumb", "printer_id": printer_id, "path": path}
        if thumb and len(thumb[0]) <= MAX_THUMB_SEND:
            message.update(mime=thumb[1], data_b64=base64.b64encode(thumb[0]).decode("ascii"), plates=thumb[2])
        self._emit(message)

    # -- службове ---------------------------------------------------------------------------

    def _emit(self, message: dict) -> None:
        if self._link_connected():
            self._send(message)

    def _op_result(self, job: dict, ok: bool, **extra: object) -> None:
        self._emit({
            "type": "printers.op",
            "printer_id": job["printer_id"],
            "request_id": job.get("request_id", ""),
            "op": job.get("action", ""),
            "stage": "done" if ok else "error",
            **({} if ok else {"error": str(extra.pop("error", "failed"))}),
            **extra,
        })

    def _progress(self, job: dict) -> Callable[[int, int], None]:
        last = [0.0]

        def report(done: int, total: int) -> None:
            now = time.monotonic()
            if now - last[0] < PROGRESS_EVERY_S:
                return
            last[0] = now
            self._emit({
                "type": "printers.op",
                "printer_id": job["printer_id"],
                "request_id": job["request_id"],
                "op": job["action"],
                "stage": "progress",
                "done": done,
                "total": total,
            })

        return report


class _CountingWriter:
    def __init__(self, sink, progress, limit: int) -> None:  # noqa: ANN001
        self._sink = sink
        self._progress = progress
        self._limit = limit
        self.count = 0

    def write(self, chunk: bytes) -> int:
        self.count += len(chunk)
        if self.count > self._limit:
            raise SdError("too_large")
        self._sink.write(chunk)
        if self._progress:
            self._progress(self.count, 0)
        return len(chunk)


class _CountingReader:
    def __init__(self, source, progress, total: int) -> None:  # noqa: ANN001
        self._source = source
        self._progress = progress
        self._total = total
        self._done = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._source.read(size)
        self._done += len(chunk)
        if self._progress:
            self._progress(self._done, self._total)
        return chunk


def shrink_png(data: bytes, limit: int = 120_000, width: int = 320) -> bytes:
    """Велика мініатюра (буває до мегабайта) — зменшити через pygame; інакше як є."""
    if len(data) <= limit:
        return data
    try:
        import pygame  # noqa: PLC0415

        surface = pygame.image.load(io.BytesIO(data), "thumb.png")
        w, h = surface.get_size()
        scaled = pygame.transform.smoothscale(surface, (width, max(1, round(h * width / max(w, 1)))))
        out = io.BytesIO()
        pygame.image.save(scaled, out, "thumb.png")
        return out.getvalue()
    except Exception:  # noqa: BLE001
        return data


def files_base_from_ws(url: str) -> str:
    """`wss://realtime.itrobotics.com.ua` → `https://realtime.itrobotics.com.ua`."""
    parts = urllib.parse.urlsplit(url)
    scheme = {"wss": "https", "ws": "http"}.get(parts.scheme, "")
    return f"{scheme}://{parts.netloc}" if scheme and parts.netloc else ""

