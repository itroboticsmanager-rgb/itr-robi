"""Один кадр із камери Bambu A1 / P1 (TLS, порт 6000).

Протокол (той самий, яким користується Bambu Studio й ha-bambulab): після
TLS-рукостискання клієнт шле 80 байтів — заголовок `0x40, 0x3000, 0, 0`
(4 × uint32 LE), ім'я `bblp` і код доступу, кожне доповнене нулями до 32
байтів. Далі принтер безперервно шле кадри: 16 байтів заголовка (перші 4 —
розмір JPEG, LE) і сам JPEG. Беремо перший цілий кадр і закриваємо з'єднання:
стійка знімає камеру лише поки сторінку CRM хтось дивиться.
"""

from __future__ import annotations

import socket
import ssl
import struct
from dataclasses import dataclass

PORT = 6000
MAX_FRAME = 1_500_000


@dataclass(frozen=True, slots=True)
class Frame:
    jpeg: bytes
    width: int
    height: int


def auth_packet(access_code: str) -> bytes:
    user = b"bblp".ljust(32, b"\x00")
    code = access_code.encode("ascii").ljust(32, b"\x00")[:32]
    return struct.pack("<IIII", 0x40, 0x3000, 0, 0) + user + code


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Ширина й висота з маркера SOF; None — не JPEG або зламаний."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return (width, height) if width and height else None
        i += 2 + length
    return None


def _read_exact(sock: ssl.SSLSocket, size: int) -> bytes:
    out = bytearray()
    while len(out) < size:
        chunk = sock.recv(min(65536, size - len(out)))
        if not chunk:
            raise ConnectionError("camera closed")
        out.extend(chunk)
    return bytes(out)


def grab_frame(host: str, access_code: str, *, timeout: float = 6.0) -> Frame | None:
    """Перший цілий кадр або None. Помилки мережі не кидає — камера необов'язкова."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, PORT), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=None) as sock:
                sock.settimeout(timeout)
                sock.sendall(auth_packet(access_code))
                for _ in range(3):  # перший кадр після підключення буває неповним
                    header = _read_exact(sock, 16)
                    size = int.from_bytes(header[:4], "little")
                    if not 0 < size <= MAX_FRAME:
                        return None
                    jpeg = _read_exact(sock, size)
                    if jpeg[:2] == b"\xff\xd8" and jpeg[-2:] == b"\xff\xd9":
                        dims = jpeg_size(jpeg)
                        if dims:
                            return Frame(jpeg, dims[0], dims[1])
    except (OSError, ssl.SSLError, ConnectionError, ValueError):
        return None
    return None
