"""Пошук принтера Bambu в шкільній мережі за серійним номером.

Роутер школи роздає адреси за DHCP і після перезапуску може видати принтеру
іншу (01.12.2026 усі три A1 mini за ніч переїхали на +1, а наступного дня
повернулися). Записана в CRM адреса тоді мовчить, і принтер «зникає».

Як упізнати принтер без коду доступу: на порту MQTT (8883) він показує
самопідписаний TLS-сертифікат, у якого CN — серійний номер (`CN=0309DA4B0803595`).
Тож досить пройти /24-мережу стійки, на кожній відкритій 8883 зробити TLS-рукостискання
й прочитати CN. Лише stdlib — реліз оновлюється сам і venv не чіпає (D-069).
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed

PORT = 8883
PROBE_TIMEOUT_S = 1.5
WORKERS = 64
#: Не більше стількох /24-мереж за прохід — щоб помилковий список не перетворив пошук на сканер.
MAX_NETWORKS = 4

_CN_OID = b"\x06\x03\x55\x04\x03"
_STRING_TAGS = {0x0C, 0x13, 0x16, 0x14}  # UTF8String, PrintableString, IA5String, T61String


def cert_common_name(der: bytes) -> str:
    """CN суб'єкта з DER-сертифіката (останній CN: суб'єкт іде після видавця).

    Без повного розбору ASN.1: шукаємо OID 2.5.4.3 і рядок одразу за ним.
    """
    found = ""
    start = 0
    while True:
        at = der.find(_CN_OID, start)
        if at < 0:
            return found
        pos = at + len(_CN_OID)
        start = pos
        if pos + 2 > len(der) or der[pos] not in _STRING_TAGS:
            continue
        length = der[pos + 1]
        if length & 0x80:  # довга форма для CN не буває — пропускаємо
            continue
        value = der[pos + 2 : pos + 2 + length]
        if len(value) != length:
            continue
        try:
            found = value.decode("utf-8")
        except UnicodeDecodeError:
            continue


def probe(host: str, port: int = PORT, timeout: float = PROBE_TIMEOUT_S) -> str:
    """Серійний номер принтера на `host` або "" — нікого немає чи це не принтер."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # сертифікат самопідписаний — нам потрібен лише CN
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            raw.settimeout(timeout)
            with context.wrap_socket(raw, server_hostname=None) as tls:
                der = tls.getpeercert(binary_form=True) or b""
    except (OSError, ssl.SSLError, ValueError):
        return ""
    return cert_common_name(der).strip().upper()


def local_ipv4s() -> list[str]:
    """Приватні IPv4 самої стійки (без пакетів назовні: UDP-«з'єднання» лише обирає маршрут)."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.connect(("10.255.255.255", 1))
            found.append(udp.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(str(info[4][0]))
    except OSError:
        pass
    out: list[str] = []
    for ip in found:
        try:
            address = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if address.is_private and not address.is_loopback and not address.is_link_local and ip not in out:
            out.append(ip)
    return out


def candidate_hosts(seeds: Iterable[str]) -> list[str]:
    """Усі адреси /24-мереж, де лежать `seeds` (записані адреси принтерів, адреса стійки).

    Порядок: мережі в порядку seeds, усередині — від .1 до .254. Лише приватні мережі.
    """
    networks: list[ipaddress.IPv4Network] = []
    for seed in seeds:
        try:
            address = ipaddress.IPv4Address(seed)
        except ValueError:
            continue
        if not address.is_private or address.is_loopback or address.is_link_local:
            continue
        network = ipaddress.IPv4Network(f"{address}/24", strict=False)
        if network not in networks:
            networks.append(network)
        if len(networks) >= MAX_NETWORKS:
            break
    return [str(host) for network in networks for host in network.hosts()]


def discover(
    serials: Iterable[str],
    seeds: Iterable[str],
    *,
    probe_fn: Callable[[str], str] = probe,
    workers: int = WORKERS,
) -> dict[str, str]:
    """{серійник: адреса} для тих із `serials`, кого знайшли. Зупиняється, щойно знайшли всіх."""
    wanted = {s.upper() for s in serials if s}
    if not wanted:
        return {}
    hosts = candidate_hosts(seeds)
    found: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="printer-scan") as pool:
        futures = {pool.submit(probe_fn, host): host for host in hosts}
        for future in as_completed(futures):
            try:
                serial = future.result()
            except Exception:  # noqa: BLE001 — один зламаний хост не зриває прохід
                continue
            if serial in wanted and serial not in found:
                found[serial] = futures[future]
                if len(found) == len(wanted):
                    for rest in futures:
                        rest.cancel()
                    break
    return found
