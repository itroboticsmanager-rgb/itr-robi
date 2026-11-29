"""Завантаження й валідація конфігурації.

Секрети сюди не потрапляють: у файлі лише те, що не соромно тримати в Git
(див. принцип 6 у README). CRM-токени приходять окремо під час provisioning.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import time as clock_time
from pathlib import Path


class ConfigError(ValueError):
    """Конфігурація непридатна. Пристрій не має стартувати з такою."""


@dataclass(slots=True)
class DisplayConfig:
    width: int = 800
    height: int = 480
    fullscreen: bool = False
    target_fps: int = 60


@dataclass(slots=True)
class CrmConfig:
    #: Базова адреса real-time каналу; клієнт сам додає `/ws` і параметри.
    url: str = "ws://127.0.0.1:8765"
    enabled: bool = True
    #: Числовий id пристрою в CRM — він же `sub` у токені й `<id>` у
    #: каналі `device:<id>` (`D-056`).
    device_no: int = 1
    #: Адреса обміну секрету на короткий realtime-токен.
    token_url: str = ""
    #: Файл із секретом пристрою. **Не конфігурація, а обліковий запис**:
    #: тримається окремо саме тому, що `device.toml` не соромно показати
    #: чи покласти в Git, а секрет — ні (принцип 6).
    secret_path: str = ""
    #: Готовий токен. Лише для розробки й тестів: справжній живе хвилини,
    #: тож у бойовому конфігу тут порожньо, а токен береться обміном.
    token: str = ""
    reconnect_min_s: float = 1.0
    reconnect_max_s: float = 30.0
    allowed_url_schemes: tuple[str, ...] = ("https",)
    allowed_domains: tuple[str, ...] = ()


@dataclass(slots=True)
class FeaturesConfig:
    camera: bool = True
    scanner: bool = False
    nfc: bool = True
    voice: bool = False
    rgb: bool = True


@dataclass(slots=True)
class VisionConfig:
    """Вибір джерела детекції (D-053).

    `fake` програє записаний сценарій без камери й не потребує OpenCV.
    `camera` бере кадри з пристрою; для нього треба extra `camera`.
    """

    backend: str = "fake"
    device_index: int = 0
    # Значення з вимірювання на пристрої, а не з голови: 8 к/с при 320 px
    # з'їдали 74 % ядра й навіть не встигали, тоді як 4 к/с при 224 px
    # коштують 18 % при кращій детекції. Див. D-053.
    fps: float = 4.0
    detect_width: int = 224
    min_face_frac: float = 0.08
    # Віддзеркалення горизонталі: без нього погляд відводиться від людини
    # замість стежити за нею. Причина — в docstring `CameraVision._largest`.
    mirror: bool = True
    # У спокої детекція сповільнюється: стійка порожня більшу частину доби.
    idle_fps: float = 1.0
    idle_after_s: float = 3.0
    # Тихі години: поза ними камера не вмикається взагалі. Уночі й на
    # вихідних дивитися нема на кого, а камера в школі, яка працює
    # цілодобово, ще й важче пояснюється батькам.
    #
    # За замовчуванням обмеження вимкнене (однакові значення). Розклад —
    # це політика конкретного розгортання, і місце їй у конфігурації
    # пристрою. Якби він жив тут, поведінка коду залежала б від годинника
    # тієї машини, на якій його запустили, а тести о третій ночі йшли б
    # іншою гілкою, ніж удень.
    active_from: str = "00:00"
    active_to: str = "00:00"

    def window(self) -> tuple[clock_time, clock_time]:
        return _parse_hhmm(self.active_from), _parse_hhmm(self.active_to)

    def camera_allowed_at(self, now: clock_time) -> bool:
        """Чи дозволене захоплення о цій порі доби."""
        start, end = self.window()
        if start == end:
            return True
        if start < end:
            return start <= now < end
        # Вікно через північ, наприклад 20:00–07:00.
        return now >= start or now < end


def _parse_hhmm(text: str) -> clock_time:
    try:
        hh, _, mm = text.partition(":")
        return clock_time(int(hh), int(mm))
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"час має бути у форматі HH:MM, а не {text!r}") from exc


@dataclass(slots=True)
class ContentConfig:
    """Звідки брати контент-меню (`D-048`).

    Порожній `path` означає, що меню на цьому пристрої немає. Це не
    аварія: `mascot` і `qr` працюють без нього, а команда CRM на `info`
    буде чесно відхилена як непідтримана — краще, ніж відкрити порожній
    екран перед людиною.
    """

    path: str = ""
    assets: str = ""
    #: Скільки меню чекає на дотик, перш ніж повернутися в `mascot`.
    #: Компроміс: батько читає опис курсу довше, ніж тицяє в список, але
    #: залишений екран не має стояти вічно — наступний відвідувач мусить
    #: побачити маскота, а не чужу відкриту сторінку.
    timeout_s: float = 45.0
    #: Меню з CRM: напрями й рівні, які адміністратор увімкнув на вкладці
    #: «Кіоск ROBI». Порожній `url` — меню лише з локального `path`.
    url: str = ""
    #: Кеш обов'язковий, як у банерів: без мережі кіоск показує останній
    #: вдалий набір, а не порожнє меню.
    cache_dir: str = ""
    #: Адміністратор перемикає напрям і чекає побачити його на стійці, тому
    #: частіше, ніж банери, але без смикання CRM щохвилини.
    refresh_s: float = 300.0


@dataclass(slots=True)
class BannersConfig:
    """Вітрина: звідки беруться банери й де лежить їхній кеш (`D-058`).

    Секрет не дублюється: використовується той самий `crm.secret_path`,
    бо це той самий пристрій із тим самим ключем.
    """

    url: str = ""
    cache_dir: str = ""
    #: Як часто перепитувати CRM. Банери змінюються рідко, а зайві запити
    #: з пристрою в холі нікому не потрібні.
    refresh_s: float = 900.0


@dataclass(slots=True)
class SettingsConfig:
    """Налаштування стійки з CRM: яскравість, гучність, розклад (`D-068`).

    Порожній `url` — пристрій керується лише локально, як досі. Набір
    перепитується нечасто: зміну в CRM миттєво доносить сигнал у real-time
    каналі, а опитування лише страхує, коли сигнал загубився.
    """

    url: str = ""
    cache_dir: str = ""
    refresh_s: float = 300.0


@dataclass(slots=True)
class PrintersConfig:
    """3D-принтери школи через стійку (`D-070`).

    Вимкнено за замовчуванням: стійка без принтерів поруч не має стукати в
    CRM по їхній список. Список (з кодами доступу) приходить із CRM за
    секретом пристрою; `cache_dir` тримає останній вдалий, щоб після
    перезапуску без мережі принтери однаково підключились.
    """

    enabled: bool = False
    url: str = ""
    cache_dir: str = ""
    refresh_s: float = 300.0
    #: Пауза між кадрами камери, поки сторінку CRM хтось дивиться.
    camera_interval_s: float = 5.0


@dataclass(slots=True)
class WebConfig:
    """Локальна служба, з якої читає веб-інтерфейс.

    Вимкнена за замовчуванням: поки веб-частина не доведена на самому
    планшеті, звичайний шлях кіоску має лишатися незмінним.

    `host` навмисно є в конфігурації, хоч приймає лише петлю. Прапорець,
    якого нема, неможливо виставити помилково, але й неможливо прочитати:
    краще, щоб адреса була видима поруч із рештою налаштувань і падала на
    старті, ніж щоб вона мовчки жила в коді.
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    #: Нуль означає «будь-який вільний порт»: зручно в тестах і на розробці.
    port: int = 4173
    #: Тека зі зібраним інтерфейсом. Порожня — служба віддає лише API.
    root: str = ""


@dataclass(slots=True)
class WifiShareConfig:
    """Optional kiosk fallback when Windows hides the saved profile key.

    The password itself stays in a separate device-only file. ``ssid`` is
    deliberately required with it so the key always names its network.
    """

    ssid: str = ""
    password_path: str = ""
    authentication: str = "WPA2PSK"


@dataclass(slots=True)
class Config:
    device_id: str = "robi-dev"
    site: str = "local"
    display: DisplayConfig = field(default_factory=DisplayConfig)
    crm: CrmConfig = field(default_factory=CrmConfig)
    features: FeaturesConfig = field(default_factory=FeaturesConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    content: ContentConfig = field(default_factory=ContentConfig)
    banners: BannersConfig = field(default_factory=BannersConfig)
    settings: SettingsConfig = field(default_factory=SettingsConfig)
    printers: PrintersConfig = field(default_factory=PrintersConfig)
    web: WebConfig = field(default_factory=WebConfig)
    wifi_share: WifiShareConfig = field(default_factory=WifiShareConfig)

    @staticmethod
    def load(path: str | Path | None) -> "Config":
        if path is None:
            return Config()
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"конфігурацію не знайдено: {p}")
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{p}: {exc}") from exc
        return Config.from_dict(raw)

    @staticmethod
    def from_dict(raw: dict) -> "Config":
        cfg = Config()
        cfg.device_id = str(raw.get("device_id", cfg.device_id))
        cfg.site = str(raw.get("site", cfg.site))

        d = raw.get("display", {})
        cfg.display = DisplayConfig(
            width=int(d.get("width", 800)),
            height=int(d.get("height", 480)),
            fullscreen=bool(d.get("fullscreen", False)),
            target_fps=int(d.get("target_fps", 60)),
        )

        c = raw.get("crm", {})
        cfg.crm = CrmConfig(
            url=str(c.get("url", "ws://127.0.0.1:8765")),
            enabled=bool(c.get("enabled", True)),
            device_no=int(c.get("device_no", 1)),
            token_url=str(c.get("token_url", "")),
            secret_path=str(c.get("secret_path", "")),
            token=str(c.get("token", "")),
            reconnect_min_s=float(c.get("reconnect_min_s", 1.0)),
            reconnect_max_s=float(c.get("reconnect_max_s", 30.0)),
            allowed_url_schemes=tuple(c.get("allowed_url_schemes", ["https"])),
            allowed_domains=tuple(c.get("allowed_domains", [])),
        )

        f = raw.get("features", {})
        cfg.features = FeaturesConfig(
            camera=bool(f.get("camera", True)),
            scanner=bool(f.get("scanner", False)),
            nfc=bool(f.get("nfc", True)),
            voice=bool(f.get("voice", False)),
            rgb=bool(f.get("rgb", True)),
        )

        v = raw.get("vision", {})
        cfg.vision = VisionConfig(
            backend=str(v.get("backend", "fake")),
            device_index=int(v.get("device_index", 0)),
            fps=float(v.get("fps", 4.0)),
            detect_width=int(v.get("detect_width", 224)),
            min_face_frac=float(v.get("min_face_frac", 0.08)),
            mirror=bool(v.get("mirror", True)),
            idle_fps=float(v.get("idle_fps", 1.0)),
            idle_after_s=float(v.get("idle_after_s", 3.0)),
            active_from=str(v.get("active_from", "00:00")),
            active_to=str(v.get("active_to", "00:00")),
        )

        k = raw.get("content", {})
        cfg.content = ContentConfig(
            path=str(k.get("path", "")),
            assets=str(k.get("assets", "")),
            timeout_s=float(k.get("timeout_s", 45.0)),
            url=str(k.get("url", "")),
            cache_dir=str(k.get("cache_dir", "")),
            refresh_s=float(k.get("refresh_s", 300.0)),
        )

        b = raw.get("banners", {})
        cfg.banners = BannersConfig(
            url=str(b.get("url", "")),
            cache_dir=str(b.get("cache_dir", "")),
            refresh_s=float(b.get("refresh_s", 900.0)),
        )

        s = raw.get("settings", {})
        cfg.settings = SettingsConfig(
            url=str(s.get("url", "")),
            cache_dir=str(s.get("cache_dir", "")),
            refresh_s=float(s.get("refresh_s", 300.0)),
        )

        pr = raw.get("printers", {})
        cfg.printers = PrintersConfig(
            enabled=bool(pr.get("enabled", False)),
            url=str(pr.get("url", "")),
            cache_dir=str(pr.get("cache_dir", "")),
            refresh_s=float(pr.get("refresh_s", 300.0)),
            camera_interval_s=float(pr.get("camera_interval_s", 5.0)),
        )

        w = raw.get("web", {})
        cfg.web = WebConfig(
            enabled=bool(w.get("enabled", False)),
            host=str(w.get("host", "127.0.0.1")),
            port=int(w.get("port", 4173)),
            root=str(w.get("root", "")),
        )

        wifi = raw.get("wifi_share", {})
        cfg.wifi_share = WifiShareConfig(
            ssid=str(wifi.get("ssid", "")),
            password_path=str(wifi.get("password_path", "")),
            authentication=str(wifi.get("authentication", "WPA2PSK")),
        )

        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not self.device_id:
            raise ConfigError("device_id не може бути порожнім")
        if self.display.width < 320 or self.display.height < 240:
            raise ConfigError("надто мала роздільність дисплея")
        if not 1 <= self.display.target_fps <= 240:
            raise ConfigError("target_fps поза розумним діапазоном")
        if self.crm.reconnect_min_s <= 0 or self.crm.reconnect_max_s < self.crm.reconnect_min_s:
            raise ConfigError("некоректне вікно reconnect")
        if self.crm.device_no <= 0:
            raise ConfigError("crm.device_no має бути додатним")
        if self.printers.enabled and not self.printers.url.startswith("https://"):
            raise ConfigError("printers.url має бути https-адресою CRM")
        if not 60 <= self.printers.refresh_s <= 3600:
            raise ConfigError("printers.refresh_s поза діапазоном 60–3600")
        if not 2 <= self.printers.camera_interval_s <= 120:
            raise ConfigError("printers.camera_interval_s поза діапазоном 2–120")
        if self.features.voice:
            raise ConfigError("voice ще не реалізовано; лишайте features.voice = false")
        if self.features.scanner and not self.features.camera:
            raise ConfigError("scanner потребує features.camera = true")
        if self.vision.backend not in ("fake", "camera"):
            raise ConfigError(f"невідомий vision.backend: {self.vision.backend!r}")
        if not 0.5 <= self.vision.fps <= 60:
            raise ConfigError("vision.fps поза розумним діапазоном")
        if not 120 <= self.vision.detect_width <= 1920:
            raise ConfigError("vision.detect_width поза розумним діапазоном")
        if not 0.02 <= self.vision.min_face_frac <= 0.9:
            raise ConfigError("vision.min_face_frac поза розумним діапазоном")
        if not 0.05 <= self.vision.idle_fps <= self.vision.fps:
            raise ConfigError("vision.idle_fps має бути в межах від 0.05 до vision.fps")
        if self.vision.idle_after_s < 0:
            raise ConfigError("vision.idle_after_s не може бути від'ємним")
        self.vision.window()  # падає з ConfigError на кривому HH:MM
        if not 5.0 <= self.content.timeout_s <= 600.0:
            raise ConfigError("content.timeout_s поза розумним діапазоном")
        if self.content.refresh_s < 60.0:
            raise ConfigError("content.refresh_s не може бути меншим за хвилину")
        if self.banners.refresh_s < 60.0:
            raise ConfigError("banners.refresh_s не може бути меншим за хвилину")
        if self.settings.refresh_s < 30.0:
            raise ConfigError("settings.refresh_s не може бути меншим за 30 с")
        if self.settings.url and not self.settings.cache_dir:
            raise ConfigError("settings.url потребує settings.cache_dir: без кешу пристрій забуде розклад після перезапуску")
        # Пристрій стоїть у холі школи поруч з анкетою на персональні дані
        # (`D-049`). Не-локальна адреса — це відкритий порт без потреби, тож
        # одруківка в конфігурації має зупинити старт, а не вийти в мережу.
        if self.web.host not in ("127.0.0.1", "::1"):
            raise ConfigError("web.host може бути лише 127.0.0.1 або ::1")
        if not 0 <= self.web.port <= 65535:
            raise ConfigError("web.port поза діапазоном")
        wifi = self.wifi_share
        if bool(wifi.ssid) != bool(wifi.password_path):
            raise ConfigError("wifi_share.ssid і wifi_share.password_path задаються разом")
        if wifi.authentication.upper() not in {
            "WEP", "WPAPSK", "WPA2PSK", "WPA3SAE", "OPEN", "NONE"
        }:
            raise ConfigError("wifi_share.authentication не підтримується QR-кодом")
