from dataclasses import dataclass
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[2]
PORTALS = {"lms.binus.ac.id", "ol.binus.ac.id", "newbinusmaya.binus.ac.id"}


def secure_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None):
            return parsed.hostname or ""
    except ValueError:
        pass
    return ""


@dataclass(frozen=True)
class Schedule:
    daily_time: str = "08:00"
    approaching_hours: int = 72
    high_hours: int = 24
    emergency_hours: int = 6
    critical_hours: int = 1
    max_cpu_percent: int = 0
    max_gpu_percent: int = 0
    defer_minutes: int = 10
    max_defer_minutes: int = 30

    def __post_init__(self):
        if not isinstance(self.daily_time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.daily_time):
            raise ValueError("Set daily_time to HH:MM in Jakarta time.")
        hours = [self.critical_hours, self.emergency_hours, self.high_hours, self.approaching_hours]
        if any(type(n) is not int or not 1 <= n <= 8760 for n in hours) or hours != sorted(set(hours)):
            raise ValueError("Deadline thresholds must be increasing positive hours.")
        if any(type(n) is not int or not 0 <= n <= 100 for n in (self.max_cpu_percent, self.max_gpu_percent)):
            raise ValueError("Load thresholds must be whole percentages.")
        if any(type(n) is not int for n in (self.defer_minutes, self.max_defer_minutes)) or not 1 <= self.defer_minutes <= self.max_defer_minutes <= 1440:
            raise ValueError("Invalid load deferral interval.")


@dataclass(frozen=True)
class Settings:
    entry_url: str
    navigation_seconds: int
    login_minutes: int
    schedule: Schedule = Schedule()
    telegram_idle_seconds: int = 300
    navigation_detail: bool = False

    def __post_init__(self):
        host = secure_host(self.entry_url)
        if host not in PORTALS or self.entry_url != f"https://{host}/":
            raise ValueError("Choose a documented HTTPS portal root in config/local.toml.")
        for value, limit in ((self.navigation_seconds, 120), (self.login_minutes, 60)):
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError("Browser timeout is outside its supported range.")
        if type(self.navigation_detail) is not bool:
            raise ValueError("Navigation detail must be enabled or disabled.")
        if type(self.telegram_idle_seconds) is not int or not 60 <= self.telegram_idle_seconds <= 86400:
            raise ValueError("Set the Telegram polling interval between 60 and 86400 seconds.")


def load_settings(directory: Path = ROOT / "config") -> Settings:
    values = {}
    schedule = {}
    telegram = {}
    diagnostics = {}
    for filename in ("default.toml", "local.toml"):
        path = directory / filename
        if filename == "local.toml" and not path.exists():
            continue
        with path.open("rb") as stream:
            document = tomllib.load(stream)
        if set(document) - {"browser", "schedule", "telegram", "diagnostics"}:
            raise ValueError("Unknown configuration section.")
        values.update(document.get("browser", {}))
        schedule.update(document.get("schedule", {}))
        telegram.update(document.get("telegram", {}))
        diagnostics.update(document.get("diagnostics", {}))
    if set(values) != {"entry_url", "navigation_seconds", "login_minutes"}:
        raise ValueError("Missing or unrecognized browser setting.")
    if not isinstance(values["entry_url"], str):
        raise ValueError("Invalid portal URL.")
    if set(telegram) - {"idle_seconds"}:
        raise ValueError("Unknown Telegram setting.")
    if set(diagnostics) - {"navigation_detail"} or type(diagnostics.get("navigation_detail", False)) is not bool:
        raise ValueError("Invalid diagnostics setting.")
    return Settings(**values, schedule=Schedule(**schedule),
                    **{"telegram_" + key: value for key, value in telegram.items()},
                    **diagnostics)
