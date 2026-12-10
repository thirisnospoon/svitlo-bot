"""Static map rendered from OpenStreetMap tiles with numbered markers (PNG for Telegram).

OSM tile policy (https://operations.osmfoundation.org/policies/tiles/) requires a real
User-Agent, local caching and no bulk downloading. Tiles are cached on disk for 30 days.
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from .geo import GEO_UA

log = logging.getLogger(__name__)

TILE = 256
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
TILE_TTL = 30 * 24 * 3600
ATTRIBUTION = "© OpenStreetMap contributors"


@dataclass(frozen=True)
class Marker:
    lat: float
    lon: float
    label: str = ""


def to_px(lat: float, lon: float, z: int) -> tuple[float, float]:
    n = TILE * (2 ** z)
    x = (lon + 180.0) / 360.0 * n
    lat_r = math.radians(max(-85.0, min(85.0, lat)))
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n
    return x, y


def fit_zoom(markers: list[Marker], w: int, h: int, pad: int, max_zoom: int) -> int:
    for z in range(max_zoom, 9, -1):
        xs, ys = zip(*(to_px(m.lat, m.lon, z) for m in markers))
        if max(xs) - min(xs) <= w - 2 * pad and max(ys) - min(ys) <= h - 2 * pad:
            return z
    return 10


def _font(size: int) -> ImageFont.ImageFont:
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


class MapRenderer:
    def __init__(self, cache_dir: Path, session: aiohttp.ClientSession | None):
        self.cache_dir = cache_dir
        self.session = session
        self._sem = asyncio.Semaphore(2)

    async def _tile(self, z: int, x: int, y: int) -> Image.Image | None:
        n = 2 ** z
        x %= n
        if not 0 <= y < n:
            return None
        path = self.cache_dir / str(z) / str(x) / f"{y}.png"
        if path.exists() and time.time() - path.stat().st_mtime < TILE_TTL:
            try:
                return Image.open(path).convert("RGB")
            except OSError:
                pass
        if self.session is None:
            return None
        async with self._sem:
            try:
                async with self.session.get(TILE_URL.format(z=z, x=x, y=y), headers={"User-Agent": GEO_UA}) as r:
                    if r.status != 200:
                        log.info("Tile %s/%s/%s: HTTP %s", z, x, y, r.status)
                        return None
                    body = await r.read()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.info("Tile %s/%s/%s: %s", z, x, y, e)
                return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return Image.open(io.BytesIO(body)).convert("RGB")

    async def render(self, markers: list[Marker], w: int = 720, h: int = 440, max_zoom: int = 16) -> bytes | None:
        if not markers:
            return None
        z = fit_zoom(markers, w, h, pad=50, max_zoom=max_zoom)
        pts = [to_px(m.lat, m.lon, z) for m in markers]
        cx = (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2
        cy = (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2
        left, top = cx - w / 2, cy - h / 2
        tx0, ty0 = int(left // TILE), int(top // TILE)
        tx1, ty1 = int((left + w) // TILE), int((top + h) // TILE)
        coords = [(tx, ty) for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1)]
        tiles = await asyncio.gather(*(self._tile(z, tx, ty) for tx, ty in coords))
        if not any(tiles):
            return None
        img = Image.new("RGB", (w, h), (235, 235, 235))
        for (tx, ty), t in zip(coords, tiles):
            if t is not None:
                img.paste(t, (int(tx * TILE - left), int(ty * TILE - top)))

        d = ImageDraw.Draw(img, "RGBA")
        font = _font(17)
        for m, (px, py) in zip(markers, pts):
            x, y = px - left, py - top
            r = 15
            # Map pin: a circle with a pointer below it.
            d.polygon([(x - 8, y - r - 6), (x + 8, y - r - 6), (x, y)], fill=(211, 47, 47, 255))
            d.ellipse([x - r, y - 2 * r - 8, x + r, y - 8], fill=(211, 47, 47, 255), outline=(255, 255, 255, 255), width=3)
            if m.label:
                d.text((x, y - r - 8), m.label, fill=(255, 255, 255, 255), font=font, anchor="mm")
        small = _font(12)
        tw = d.textlength(ATTRIBUTION, font=small)
        d.rectangle([w - tw - 10, h - 20, w, h], fill=(255, 255, 255, 200))
        d.text((w - tw - 5, h - 18), ATTRIBUTION, fill=(60, 60, 60, 255), font=small)

        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        return out.getvalue()
