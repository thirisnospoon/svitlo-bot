from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from ..config import HTTP_USER_AGENT


class SourceError(Exception):
    pass


def make_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=25, connect=10),
        headers={"User-Agent": HTTP_USER_AGENT, "Accept": "application/json, text/plain, */*"},
    )


async def get_json(session: aiohttp.ClientSession, url: str, params: dict | None = None, retries: int = 2) -> Any:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            async with session.get(url, params=params) as resp:
                body = await resp.read()
                if resp.status == 404:
                    raise SourceError(f"404 {url}")
                if resp.status >= 400:
                    raise SourceError(f"HTTP {resp.status}")
                try:
                    return json.loads(body.decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    # Anti-bot placeholder page or some other non-JSON response
                    raise SourceError(f"not JSON ({len(body)} bytes)") from e
        except SourceError as e:
            last = e
            if str(e).startswith("404"):
                raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            last = SourceError(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
        if attempt < retries:
            await asyncio.sleep(1.5 * (attempt + 1))
    assert last is not None
    raise last
