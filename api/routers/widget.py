"""Public `GET /widget.json` — aggregates of the owner for the iPhone widget.

No auth: the widget cannot hold a key or a token. The response has only
aggregates (load, volume, training strain, shares of time per intensity zone,
plan), never HRV, heart rate, sleep or weight.
The cache and the lock limit the database work to one build per `CACHE_TTL_SEC`.
"""

import asyncio
import time
import zoneinfo
from datetime import datetime

from fastapi import APIRouter, HTTPException

from config import settings
from data.db import User
from data.widget_service import build_widget_payload

router = APIRouter()

CACHE_TTL_SEC = 300

# Per-process, fine on single-worker uvicorn (same caveat as `changelog.py`).
_CACHE: dict = {"payload": None, "expires_at": 0.0}
_CACHE_REFRESH_LOCK = asyncio.Lock()


def _cached() -> dict | None:
    return _CACHE["payload"] if time.monotonic() < _CACHE["expires_at"] else None


@router.get("/widget.json")
async def get_widget() -> dict:
    """404 if `WIDGET_ENABLED` is off, 503 (not cached) if there is no load data."""
    if not settings.WIDGET_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")

    if (payload := _cached()) is not None:
        return payload

    async with _CACHE_REFRESH_LOCK:
        # Another request may have filled the cache while this one waited.
        if (payload := _cached()) is not None:
            return payload

        owner = await User.get_owner()
        now = datetime.now(zoneinfo.ZoneInfo(settings.TIMEZONE))
        payload = None if owner is None else await build_widget_payload(owner.id, now)
        if payload is None:
            raise HTTPException(status_code=503, detail="No load data")

        _CACHE.update(payload=payload, expires_at=time.monotonic() + CACHE_TTL_SEC)
        return payload
