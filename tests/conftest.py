from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from bot.config import TZ

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 2, 15, 40, tzinfo=TZ)  # when the fixtures were captured


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.fixture
def now() -> datetime:
    return NOW
