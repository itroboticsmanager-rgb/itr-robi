"""Мінімальний клієнт MQTT 3.1.1 поверх TLS — рівно те, що потрібно Bambu.

Чому свій, а не paho-mqtt (D-070). Реліз стійки оновлюється сам (D-069), але
venv на планшеті він не чіпає: нова залежність означала б ручне `pip install`
на кожній стійці й тихе падіння модуля там, де його забули поставити.
Принтерові потрібна мала частина протоколу: CONNECT із логіном і паролем,
SUBSCRIBE на один топік, PUBLISH з QoS 0, PING. Це ~150 рядків, які
перевіряються тестами байт у байт.

Блокувальний сокет із тайм-аутом, один потік на принтер: так простіше
міркувати про обрив, ніж про asyncio в циклі, що й так живе окремо від CRM.
"""

from __future__ import annotations

import socket
import ssl
import time
from dataclasses import dataclass

CONNECT, CONNACK, PUBLISH, SUBSCRIBE, SUBACK, PINGREQ, PINGRESP, DISCONNECT = 1, 2, 3, 8, 9, 12, 13, 14

#: Звіт A1 із `pushall` — десятки кілобайтів; стеля захищає від сміття в потоці.
MAX_PACKET = 1024 * 1024

#: Коди відмови CONNACK (MQTT 3.1.1, 3.2.2.3).
CONNACK_REASONS = {
    1: "refused",  # unacceptable protocol version
    2: "refused",  # identifier rejected
    3: "unreachable",  # server unavailable
    4: "auth",  # bad user name or password
    5: "auth",  # not authorized
}


class MqttError(Exception):
    """Збій з'єднання. `code` — коротка причина для CRM (`auth`, `timeout`…)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# -- кодування ----------------------------------------------------------------


def encode_length(n: int) -> bytes:
    """Remaining Length — змінна довжина, 7 біт на байт."""
    if n < 0 or n > 268_435_455:
        raise ValueError("довжина поза межами MQTT")
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n:
            byte |= 0x80
        out.append(byte)
        if not n:
            return bytes(out)


def _utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return len(raw).to_bytes(2, "big") + raw


def _packet(kind: int, flags: int, body: bytes) -> bytes:
    return bytes([(kind << 4) | flags]) + encode_length(len(body)) + body


def build_connect(client_id: str, username: str, password: str, keepalive: int) -> bytes:
    # Прапорці: ім'я (0x80) + пароль (0x40) + чиста сесія (0x02).
    variable = _utf8("MQTT") + bytes([4, 0xC2]) + keepalive.to_bytes(2, "big")
    payload = _utf8(client_id) + _utf8(username) + _utf8(password)
    return _packet(CONNECT, 0, variable + payload)


def build_subscribe(packet_id: int, topic: str) -> bytes:
    # SUBSCRIBE мусить мати прапорці 0b0010 (3.8.1).
    return _packet(SUBSCRIBE, 0x02, packet_id.to_bytes(2, "big") + _utf8(topic) + bytes([0]))


def build_publish(topic: str, payload: bytes) -> bytes:
    """QoS 0: без ідентифікатора пакета й без підтвердження."""
    return _packet(PUBLISH, 0, _utf8(topic) + payload)


PINGREQ_PACKET = bytes([PINGREQ << 4, 0])
DISCONNECT_PACKET = bytes([DISCONNECT << 4, 0])


def parse_publish(flags: int, body: bytes) -> tuple[str, bytes]:
    """Топік і корисне навантаження вхідного PUBLISH."""
    if len(body) < 2:
        raise MqttError("protocol", "short publish")
    topic_len = int.from_bytes(body[:2], "big")
    if len(body) < 2 + topic_len:
        raise MqttError("protocol", "bad topic length")
    topic = body[2 : 2 + topic_len].decode("utf-8", errors="replace")
    offset = 2 + topic_len
    qos = (flags >> 1) & 0x03
    if qos:
        offset += 2  # ідентифікатор пакета; підтвердження не шлемо — підписка на QoS 0
    return topic, body[offset:]


# -- з'єднання ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Message:
    topic: str
    payload: bytes


def _tls_context() -> ssl.SSLContext:
    """Принтер показує самопідписаний сертифікат Bambu.

    Перевірка ланцюжка тут неможлива без CA Bambu, а її підпис змінюється з
    прошивками. Захист інший: адреса — лише приватна мережа школи (перевіряють
    і CRM, і `manager.is_private_ipv4`), а пароль — код доступу самого принтера.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class MqttConnection:
    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        client_id: str,
        *,
        keepalive: int = 30,
        timeout: float = 8.0,
    ) -> None:
        self.host = host
        self.port = port
        self._username = username
        self._password = password
        self._client_id = client_id
        self.keepalive = keepalive
        self._timeout = timeout
        self._sock: ssl.SSLSocket | None = None
        self._buffer = bytearray()
        self._last_sent = 0.0
        self._packet_id = 0

    # -- життєвий цикл -------------------------------------------------------

    def connect(self) -> None:
        try:
            raw = socket.create_connection((self.host, self.port), timeout=self._timeout)
        except socket.timeout as exc:
            raise MqttError("timeout", str(exc)) from exc
        except ConnectionRefusedError as exc:
            raise MqttError("refused", str(exc)) from exc
        except OSError as exc:
            raise MqttError("unreachable", str(exc)) from exc
        try:
            self._sock = _tls_context().wrap_socket(raw, server_hostname=None)
        except (ssl.SSLError, OSError) as exc:
            raw.close()
            raise MqttError("tls", str(exc)) from exc
        self._sock.settimeout(self._timeout)
        self._send(build_connect(self._client_id, self._username, self._password, self.keepalive))
        kind, _flags, body = self._read_packet()
        if kind != CONNACK or len(body) < 2:
            self.close()
            raise MqttError("protocol", f"expected CONNACK, got {kind}")
        if body[1] != 0:
            self.close()
            raise MqttError(CONNACK_REASONS.get(body[1], "refused"), f"connack {body[1]}")

    def close(self) -> None:
        sock, self._sock = self._sock, None
        self._buffer.clear()
        if sock is None:
            return
        try:
            sock.sendall(DISCONNECT_PACKET)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    @property
    def connected(self) -> bool:
        return self._sock is not None

    # -- обмін ----------------------------------------------------------------

    def subscribe(self, topic: str) -> None:
        self._packet_id = self._packet_id % 65535 + 1
        self._send(build_subscribe(self._packet_id, topic))

    def publish(self, topic: str, payload: bytes) -> None:
        self._send(build_publish(topic, payload))

    def poll(self, wait: float) -> Message | None:
        """Один вхідний PUBLISH або None за `wait` секунд. PING — тут же."""
        if self._sock is None:
            raise MqttError("closed")
        if time.monotonic() - self._last_sent >= self.keepalive * 0.6:
            self._send(PINGREQ_PACKET)
        self._sock.settimeout(max(0.05, wait))
        try:
            kind, flags, body = self._read_packet()
        except socket.timeout:
            return None
        finally:
            if self._sock is not None:
                self._sock.settimeout(self._timeout)
        if kind == PUBLISH:
            topic, payload = parse_publish(flags, body)
            return Message(topic, payload)
        return None  # SUBACK, PINGRESP та інше службове

    # -- нижній рівень -----------------------------------------------------------

    def _send(self, data: bytes) -> None:
        if self._sock is None:
            raise MqttError("closed")
        try:
            self._sock.sendall(data)
        except socket.timeout as exc:
            raise MqttError("timeout", "send") from exc
        except OSError as exc:
            raise MqttError("unreachable", str(exc)) from exc
        self._last_sent = time.monotonic()

    def _recv_into_buffer(self) -> None:
        assert self._sock is not None
        try:
            chunk = self._sock.recv(65536)
        except socket.timeout:
            raise
        except ssl.SSLWantReadError as exc:
            raise socket.timeout("ssl want read") from exc
        except OSError as exc:
            raise MqttError("unreachable", str(exc)) from exc
        if not chunk:
            raise MqttError("unreachable", "connection closed by printer")
        self._buffer.extend(chunk)

    def _read_packet(self) -> tuple[int, int, bytes]:
        """Цілий пакет із буфера. Частково прочитане лишається в буфері між викликами."""
        while True:
            parsed = take_packet(self._buffer)
            if parsed is not None:
                return parsed
            self._recv_into_buffer()


def take_packet(buffer: bytearray) -> tuple[int, int, bytes] | None:
    """Вирізає з початку буфера один повний пакет; None — даних ще замало."""
    if len(buffer) < 2:
        return None
    length = 0
    multiplier = 1
    index = 1
    while True:
        if index >= len(buffer):
            return None
        byte = buffer[index]
        length += (byte & 0x7F) * multiplier
        index += 1
        if not byte & 0x80:
            break
        multiplier *= 128
        if multiplier > 128**3:
            raise MqttError("protocol", "bad remaining length")
    if length > MAX_PACKET:
        raise MqttError("protocol", "packet too large")
    end = index + length
    if len(buffer) < end:
        return None
    header = buffer[0]
    body = bytes(buffer[index:end])
    del buffer[:end]
    return header >> 4, header & 0x0F, body
