"""Фактична наявність світла за Wi-Fi розеткою Tuya / Smart Life.

Розетка живиться від мережі: зникло світло - вона зникає з локальної мережі. Тому досить перевіряти,
чи відповідає вона за IP; ключі та хмара Tuya не потрібні. Щоб не сплутати відключення зі збоєм Wi-Fi,
висновок "світла немає" робимо лише тоді, коли роутер при цьому відповідає.

Знайти IP розетки: python plug.py
"""
import asyncio
import re
import socket
import subprocess
from datetime import timedelta

TUYA_PORT = 6668
OFF_CHECKS = 4  # стільки невдалих перевірок поспіль означають відключення
MAX_GAP = timedelta(minutes=2)  # довша пауза між перевірками (сон ПК, збій Wi-Fi) - дані застарілі


def _run(*cmd):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # щоб pythonw не блимав консоллю
    try:
        return subprocess.run(cmd, capture_output=True, timeout=10, creationflags=flags).stdout
    except (OSError, subprocess.TimeoutExpired):
        return b""


def ping(ip):
    # код виходу ping у Windows = 0 і для "Destination host unreachable", тому шукаємо TTL
    return b"TTL=" in _run("ping", "-n", "1", "-w", "1500", ip).upper()


def tcp_open(ip, port=TUYA_PORT, timeout=2):
    try:
        with socket.create_connection((ip, port), timeout):
            return True
    except OSError:
        return False


def mac_of(ip):
    m = re.search(rb"(?:[0-9a-f]{2}-){5}[0-9a-f]{2}", _run("arp", "-a", ip).lower())
    return m.group().decode() if m else None


def is_plug(ip, plug_mac):
    """Чи відповідає за цією адресою саме розетка, а не інший пристрій, якому роутер віддав її IP."""
    if not (ping(ip) or tcp_open(ip)):
        return False
    return not plug_mac or mac_of(ip) in (plug_mac, None)


def probe(plug_ip, router_ip, home_mac, plug_mac=None):
    """True - світло є, False - немає, None - невідомо (немає мережі або ноутбук не вдома)."""
    if is_plug(plug_ip, plug_mac):
        return True
    if not ping(router_ip):
        return None
    if home_mac and mac_of(router_ip) != home_mac:  # чужа мережа з такою ж адресою роутера
        return None
    return False


class PowerTracker:
    """Перетворює окремі перевірки на події. power: True/False/None (розетку ще жодного разу не бачили)."""

    def __init__(self, power=None, since=None):
        self.power, self.since = power, since
        self.last_seen = None  # час останньої визначеної перевірки
        self._fails, self._fail_since = 0, None

    def about_to_go_off(self):
        """Чи наступна невдала перевірка зафіксує відключення."""
        return self.power is True and self._fails >= OFF_CHECKS - 1

    def update(self, raw, now):
        """Повертає None або ("off"|"on", час події, чи час точний, час початку відключення)."""
        if raw is None:
            self._fails = 0
            return None
        fresh = self.last_seen is not None and now - self.last_seen <= MAX_GAP
        self.last_seen = now
        if raw:
            self._fails = 0
            if self.power is True:
                return None
            event = ("on", now, fresh, self.since) if self.power is False else None
            self.power, self.since = True, now
            return event
        if self.power is not True:  # уже вимкнено або розетку ще не бачили (напр. хибний IP)
            return None
        if not fresh or not self._fails:
            self._fails, self._fail_since = 0, now
        self._fails += 1
        if self._fails < OFF_CHECKS:
            return None
        self.power, self.since, self._fails = False, self._fail_since, 0
        return "off", self.since, True, self.since

    def current(self, now):
        """Стан світла, якщо дані свіжі, інакше None."""
        if self.last_seen is None or now - self.last_seen > MAX_GAP:
            return None
        return self.power


async def find_plugs():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # пакети не йдуть, лише дізнаємось свою адресу
        prefix = s.getsockname()[0].rpartition(".")[0]

    async def check(ip):
        for _ in range(3):  # розетка в режимі економії Wi-Fi може не відповісти з першого разу
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(ip, TUYA_PORT), 6)
                w.close()
                return ip
            except (OSError, asyncio.TimeoutError):
                await asyncio.sleep(0.5)
        return None

    found = await asyncio.gather(*(check(f"{prefix}.{i}") for i in range(1, 255)))
    return [ip for ip in found if ip]


async def find_by_mac(plug_mac):
    """Нова IP-адреса розетки або None, якщо в мережі її немає."""
    for ip in await find_plugs():
        if await asyncio.to_thread(mac_of, ip) == plug_mac:
            return ip
    return None


if __name__ == "__main__":
    print("Шукаю пристрої Tuya у локальній мережі ...")
    ips = asyncio.run(find_plugs())
    for addr in ips:
        print(f"PLUG_IP={addr}   (MAC {mac_of(addr)})")
    if not ips:
        print("Не знайдено. Перевірте, що розетка додана у Smart Life і в тій самій Wi-Fi мережі.")
