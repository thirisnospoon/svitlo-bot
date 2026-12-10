"""Bot configuration from environment variables (and the project's .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Europe/Kyiv")

# YASNO serves a placeholder page instead of JSON unless the User-Agent looks like a browser.
HTTP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset[int] = field(default_factory=frozenset)
    db_path: Path = ROOT / "data" / "svitlo.sqlite3"
    refresh_seconds: int = 120
    tick_seconds: int = 20
    log_level: str = "INFO"


def load_config(require_token: bool = True) -> Config:
    _load_dotenv(ROOT / ".env")
    token = os.environ.get("BOT_TOKEN", "").strip()
    if require_token and not token:
        raise SystemExit(
            "BOT_TOKEN is not set. Create a .env file (see .env.example) or set the environment variable."
        )
    admins = frozenset(
        int(x) for x in os.environ.get("ADMIN_IDS", "").replace(";", ",").split(",") if x.strip().isdigit()
    )
    db_path = Path(os.environ.get("DB_PATH", str(ROOT / "data" / "svitlo.sqlite3")))
    return Config(
        bot_token=token,
        admin_ids=admins,
        db_path=db_path,
        refresh_seconds=max(60, int(os.environ.get("REFRESH_SECONDS", "120"))),
        tick_seconds=max(5, int(os.environ.get("TICK_SECONDS", "20"))),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    )
