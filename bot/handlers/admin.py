"""Owner-only commands: /stick and /health."""

import asyncio
import html
import time
import zoneinfo
from datetime import datetime

import httpx
import psutil
from sqlalchemy import select as sa_select
from sqlalchemy import text
from telegram import Update
from telegram.ext import ContextTypes

from bot.decorator import athlete_required
from config import settings
from data.db import IqosDaily, User, get_session
from data.redis_client import get_redis
from tasks.dto import local_today


@athlete_required
async def stick(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle /stick command — increment IQOS stick counter for today. Owner only."""
    if user.role != "owner":
        await update.message.reply_text("Нет доступа.")
        return

    dt = local_today()
    row = await IqosDaily.increment(user_id=user.id, target_date=dt)
    await update.message.reply_text(f"🚬 Стик #{row.count} за {dt.strftime('%d.%m')}")


@athlete_required
async def health(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle /health command — server diagnostics. Owner only."""
    if user.role != "owner":
        await update.message.reply_text("Нет доступа.")
        return

    lines = []
    start = time.monotonic()

    # System (htop-style) — cpu_percent in thread to avoid blocking event loop
    boot = datetime.fromtimestamp(psutil.boot_time())
    uptime = datetime.now() - boot
    up_str = f"{uptime.days}d {uptime.seconds // 3600}h:{(uptime.seconds % 3600) // 60:02d}m"

    cpu_per_core = await asyncio.to_thread(psutil.cpu_percent, interval=0.5, percpu=True)
    cpu_total = psutil.cpu_percent()
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    load1, load5, load15 = psutil.getloadavg()
    tasks = len(psutil.pids())

    def _bar(pct: float, width: int = 20) -> str:
        filled = int(pct / 100 * width)
        return "█" * filled + "░" * (width - filled)

    lines.append("<pre>")
    for i, pct in enumerate(cpu_per_core):
        lines.append(f"CPU{i} [{_bar(pct)}] {pct:5.1f}%")
    mem_str = f"{mem.used / 1024**3:.2f}G/{mem.total / 1024**3:.2f}G"
    lines.append(f"Mem  [{_bar(mem.percent)}] {mem_str}")
    swap_str = f"{swap.used / 1024**3:.2f}G/{swap.total / 1024**3:.2f}G"
    lines.append(f"Swp  [{_bar(swap.percent)}] {swap_str}")
    lines.append(f"Disk [{_bar(disk.percent)}] {disk.percent}%")
    lines.append("")
    lines.append(f"Tasks: {tasks}  Load: {load1:.2f} {load5:.2f} {load15:.2f}")
    lines.append(f"Uptime: {up_str}  CPU: {cpu_total}%")
    lines.append("</pre>")

    # DB + user stats + token usage (single session)
    athletes: list[User] = []
    try:
        async with get_session() as session:
            total_users = (await session.execute(text("SELECT count(*) FROM users"))).scalar()
            active_users = (await session.execute(text("SELECT count(*) FROM users WHERE is_active = true"))).scalar()
            active_athletes = (
                await session.execute(
                    text("SELECT count(*) FROM users WHERE is_active = true AND athlete_id IS NOT NULL")
                )
            ).scalar()
            oauth_users = (
                await session.execute(
                    text("SELECT count(*) FROM users WHERE intervals_access_token_encrypted IS NOT NULL")
                )
            ).scalar()
            mcp_tokens = (
                await session.execute(text("SELECT count(*) FROM users WHERE mcp_token IS NOT NULL"))
            ).scalar()

            # Fetch active athletes for per-user Intervals.icu check
            athletes = list(
                (await session.execute(sa_select(User).where(User.is_active.is_(True), User.athlete_id.isnot(None))))
                .scalars()
                .all()
            )

            # Today's token usage per user
            today_str = datetime.now(zoneinfo.ZoneInfo(settings.TIMEZONE)).strftime("%Y-%m-%d")
            usage_rows = (
                await session.execute(
                    text(
                        "SELECT u.username, u.role, a.input_tokens, a.output_tokens, "
                        "a.cache_read_tokens, a.request_count, a.cache_creation_tokens "
                        "FROM api_usage_daily a JOIN users u ON u.id = a.user_id "
                        "WHERE a.date = :dt "
                        "ORDER BY (a.input_tokens + a.output_tokens + a.cache_creation_tokens) DESC"
                    ),
                    {"dt": today_str},
                )
            ).fetchall()

        lines.append(
            f"✅ <b>DB</b>: ok | 👥 {total_users} users | 🏃 {active_athletes} athletes | ✅ {active_users} active"
        )
        lines.append(f"🔑 <b>Auth</b>: {mcp_tokens} MCP | {oauth_users} OAuth")

        if usage_rows:
            lines.append(f"📊 <b>Tokens today</b> ({today_str}):")
            for row in usage_rows:
                username = html.escape(str(row[0] or "—"))
                role = html.escape(str(row[1] or "—"))
                inp = row[2] or 0
                out = row[3] or 0
                cache = row[4] or 0
                reqs = row[5] or 0
                # Cache writes are billed above the input price; cache reads stay apart as "cached".
                total = inp + out + (row[6] or 0)
                lines.append(f"  @{username} ({role}): {total:,}t ({reqs} reqs, {cache:,} cached)")
        else:
            lines.append("📊 <b>Tokens today</b>: no usage")
    except Exception as e:
        lines.append(f"❌ <b>DB</b>: {html.escape(str(e))}")

    # Redis + Dramatiq queues
    try:
        r = get_redis()
        await r.ping()
        info = await r.info("memory")
        used = info.get("used_memory_human", "?")
        db_size = await r.dbsize()

        queue_info = []
        keys = await r.keys("dramatiq:*")
        for key in keys:
            key_str = key.decode() if isinstance(key, bytes) else key
            key_type = await r.type(key)
            key_type_str = key_type.decode() if isinstance(key_type, bytes) else key_type
            if key_type_str == "list":
                size = await r.llen(key)
            elif key_type_str == "zset":
                size = await r.zcard(key)
            elif key_type_str == "set":
                size = await r.scard(key)
            else:
                continue
            if size > 0:
                queue_info.append(f"{html.escape(key_str.replace('dramatiq:', ''))}={size}")

        redis_line = f"✅ <b>Redis</b>: ok | {html.escape(str(used))} | {db_size} keys"
        if queue_info:
            redis_line += f"\n📬 <b>Queues</b>: {', '.join(queue_info)}"
        else:
            redis_line += "\n📬 <b>Queues</b>: empty"
        lines.append(redis_line)
    except Exception as e:
        lines.append(f"❌ <b>Redis</b>: {html.escape(str(e))}")

    # Intervals.icu — reachability + per-athlete credential check
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            resp = await http.get("https://intervals.icu/api/v1/athlete/0", auth=("x", "x"))
            reachable = resp.status_code in (200, 401, 403)
            lines.append(
                f"{'✅' if reachable else '❌'} <b>Intervals.icu</b>: "
                f"{'reachable' if reachable else f'HTTP {resp.status_code}'}"
            )
            for a in athletes:
                url = f"https://intervals.icu/api/v1/athlete/{a.athlete_id}"
                name = html.escape(str(a.username or f"id={a.id}"))
                # Presence check on the encrypted column — avoids a wasted
                # Fernet decrypt for users who never finished OAuth.
                if a.intervals_access_token_encrypted is None:
                    lines.append(f"  ⚠️ @{name}: no OAuth token")
                    continue
                token = a.intervals_access_token  # single decrypt per row
                try:
                    r = await http.get(
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if r.status_code == 200:
                        lines.append(f"  ✅ @{name}: oauth ok")
                    elif r.status_code == 401:
                        lines.append(f"  ❌ @{name}: oauth invalid")
                    else:
                        lines.append(f"  ⚠️ @{name}: oauth HTTP {r.status_code}")
                except Exception as e:
                    lines.append(f"  ❌ @{name}: {type(e).__name__}")
    except Exception as e:
        lines.append(f"❌ <b>Intervals.icu</b>: {html.escape(str(e))}")

    # Anthropic API (model list — no token cost)
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            resp = await http.get(
                "https://api.anthropic.com/v1/models",
                headers={
                    "x-api-key": settings.ANTHROPIC_API_KEY.get_secret_value(),
                    "anthropic-version": "2023-06-01",
                },
            )
            if resp.status_code == 200:
                lines.append("✅ <b>Anthropic</b>: ok")
            else:
                lines.append(f"⚠️ <b>Anthropic</b>: HTTP {resp.status_code}")
    except Exception as e:
        lines.append(f"❌ <b>Anthropic</b>: {html.escape(str(e)[:50])}")

    elapsed = round((time.monotonic() - start) * 1000)
    lines.append(f"⏱ Response: {elapsed}ms")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")
