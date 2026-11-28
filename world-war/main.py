"""WORLD WAR New Generation entrypoint."""
from __future__ import annotations

import asyncio
import logging
import sys

from config.settings import load_settings
from database import create_database
from modules.ng.game import Game
from bot.ng_ui import create_bot, register_handlers

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("worldwar")

# Fallback only; runtime uses settings.main_group
MAIN_GROUP = "@warworld3"

# quiet noisy libraries
for name in ("httpx", "httpcore", "asyncio", "bale", "aiohttp"):
    logging.getLogger(name).setLevel(logging.WARNING)


async def queue_nightly_if_needed(game: Game):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    TEHRAN = ZoneInfo("Asia/Tehran")
    today = datetime.now(TEHRAN).date().isoformat()
    try:
        meta = await game.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
        if (meta or {}).get("last_nightly_date") == today:
            return
        text = await game.build_nightly_report()
        await game.log_activity("nightly_report", text)
        # also DM owner
        try:
            if game.owner_id:
                await game.log_activity(
                    "dm_notice",
                    text[:3500],
                    None,
                    int(game.owner_id),
                )
        except Exception:
            log.exception("nightly owner dm")
        try:
            await game.db.execute(
                "UPDATE world_meta SET last_nightly_date=$1 WHERE id=1", (today,)
            )
        except Exception:
            # column may missing — try add via raw
            try:
                await game.db.execute("ALTER TABLE world_meta ADD COLUMN last_nightly_date TEXT")
                await game.db.execute(
                    "UPDATE world_meta SET last_nightly_date=$1 WHERE id=1", (today,)
                )
            except Exception:
                log.exception("set last_nightly_date")
        log.info("Nightly report queued for %s", today)
    except Exception:
        log.exception("queue_nightly_if_needed")




async def daily_loop(game: Game):
    """Pay daily income only after Tehran midnight; workshop jobs every minute."""
    from datetime import datetime, timedelta, time as dtime
    from zoneinfo import ZoneInfo
    TEHRAN = ZoneInfo("Asia/Tehran")
    while True:
        try:
            now = datetime.now(TEHRAN)
            today = now.date().isoformat()
            meta = await game.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
            last = (meta or {}).get("last_daily_date")
            # Pay once when Tehran calendar day advances (right after 00:00)
            if last != today and now.hour == 0:
                n = await game.daily_payout_all()
                try:
                    await game.db.execute(
                        "UPDATE world_meta SET last_daily_date=$1 WHERE id=1", (today,)
                    )
                except Exception:
                    log.exception("set last_daily_date")
                if n:
                    log.info("Daily payout countries=%s date=%s", n, today)
                    await queue_nightly_if_needed(game)
            elif last != today and now.hour > 0:
                # Bot was offline at midnight — catch up once after restart
                n = await game.daily_payout_all()
                try:
                    await game.db.execute(
                        "UPDATE world_meta SET last_daily_date=$1 WHERE id=1", (today,)
                    )
                except Exception:
                    log.exception("set last_daily_date catchup")
                if n:
                    log.info("Daily payout catch-up countries=%s date=%s", n, today)
                    await queue_nightly_if_needed(game)
            await queue_nightly_if_needed(game)
            done = await game.complete_due_jobs()
            if done:
                log.info("Workshop jobs completed=%s", done)
        except Exception:
            log.exception("daily/workshop loop")
        # Near midnight check more often
        now = datetime.now(TEHRAN)
        if now.hour == 23 or now.hour == 0:
            await asyncio.sleep(20)
        else:
            await asyncio.sleep(60)


async def group_log_loop(game: Game, bot):
    """Send only NEW group logs in near-real-time. Never flush historical backlog."""
    since = getattr(game, "_group_log_since", None)
    while True:
        try:
            rows = await game.pop_group_logs(15, since_iso=since)
            for r in rows:
                text = (r.get("summary") or "").strip()
                if not text:
                    continue
                kind = r.get("kind") or ""
                # Skip ancient rows even if filter missed (created_at missing/malformed)
                try:
                    created = str(r.get("created_at") or "")
                    if since and created and created < since:
                        continue
                except Exception:
                    pass
                try:
                    # Routing:
                    # - normal logs → dedicated log group only
                    # - statements → main group + log group
                    if hasattr(game, "log_chat_targets"):
                        targets = await game.log_chat_targets(kind)
                    else:
                        targets = [game.group_id or MAIN_GROUP]
                    if not targets:
                        targets = [game.group_id or MAIN_GROUP]
                    for chat in targets:
                        msg = None
                        if hasattr(bot, "send_message"):
                            try:
                                msg = await bot.send_message(chat, text[:3500])
                            except Exception:
                                log.exception("group log send failed chat=%s kind=%s", chat, kind)
                                continue
                        # Pin UN statements / nightly only (on each successful target)
                        if kind in ("group_pin_statement", "nightly_report", "group_pin") and msg is not None:
                            mid = getattr(msg, "message_id", None) or getattr(msg, "id", None)
                            if mid is not None:
                                pinned = False
                                for method, args in (
                                    ("pin_chat_message", (chat, mid)),
                                    ("pin_message", (chat, mid)),
                                    ("pin_chat_message", (chat, mid, True)),
                                ):
                                    if hasattr(bot, method):
                                        try:
                                            await getattr(bot, method)(*args)
                                            pinned = True
                                            break
                                        except Exception:
                                            log.exception("pin via %s failed chat=%s", method, chat)
                                if not pinned:
                                    log.warning("could not pin message id=%s kind=%s chat=%s", mid, kind, chat)
                except Exception:
                    log.exception("group log send failed")
                    # do NOT re-queue failures as new activity (avoids spam loops)
        except Exception:
            log.exception("group log loop")
        await asyncio.sleep(3)


async def dm_notice_loop(game: Game, bot):
    """Send queued private notices (tax, condemn) without re-running finance."""
    while True:
        try:
            rows = await game.db.fetch(
                "SELECT * FROM ng_activity WHERE kind='dm_notice' ORDER BY id ASC"
            )
            batch = rows[:15]
            for r in batch:
                pid = r.get("player_id")
                text = r.get("summary") or ""
                try:
                    if pid and hasattr(bot, "send_message"):
                        await bot.send_message(int(pid), text[:3500])
                except Exception:
                    log.exception("dm_notice failed player=%s", pid)
                await game.db.execute("DELETE FROM ng_activity WHERE id=$1", (r["id"],))
                await asyncio.sleep(0.35)
        except Exception:
            log.exception("dm_notice loop")
        await asyncio.sleep(20)


async def owner_inbox_loop(game: Game, bot, owner_id: int):

    if not owner_id:
        return
    while True:
        try:
            rows = await game.pop_owner_inbox(5)
            for r in rows:
                text = f"{r.get('title') or ''}\n\n{r.get('body') or ''}\n\nاز پنل مالک بررسی کنید."
                try:
                    if hasattr(bot, "send_message"):
                        await bot.send_message(int(owner_id), text[:3500])
                except Exception:
                    log.exception("owner inbox send failed")
                    await game._owner_inbox(
                        r.get("kind") or "note",
                        int(r.get("ref_id") or 0),
                        r.get("title") or "",
                        r.get("body") or "",
                    )
        except Exception:
            log.exception("owner inbox loop")
        await asyncio.sleep(12)



async def world_news_loop(game: Game):
    """Every hour (Tehran): one unique world news to groups + all PVs."""
    import asyncio
    from datetime import datetime
    from zoneinfo import ZoneInfo
    TEHRAN = ZoneInfo("Asia/Tehran")
    # Align roughly to clock hours
    while True:
        try:
            from modules.ng.world_news import publish_hourly_news, hour_key, already_sent_this_hour, ensure_tables
            await ensure_tables(game.db)
            if not await already_sent_this_hour(game.db):
                text = await publish_hourly_news(game)
                if text:
                    log.info("hourly world news sent (%s)", hour_key())
            # sleep until next Tehran hour (+5s)
            now = datetime.now(TEHRAN)
            secs = 3600 - (now.minute * 60 + now.second) + 5
            if secs < 30:
                secs += 3600
            await asyncio.sleep(min(secs, 600))  # wake often enough; publish is idempotent per hour
        except Exception:
            log.exception("world_news_loop")
            await asyncio.sleep(120)



async def staff_admin_loop(game) -> None:
    """Duty heartbeat every 20 min + jail sweep."""
    import asyncio
    # restore duty once at start
    try:
        if getattr(game, "admin_sys", None):
            n = await game.admin_sys.restore_duty_sessions()
            log.info("restored duty sessions=%s", n)
    except Exception:
        log.exception("restore duty")
    while True:
        try:
            await asyncio.sleep(20 * 60)
            if getattr(game, "admin_sys", None):
                touched = await game.admin_sys.duty_heartbeat()
                expired = await game.admin_sys.sweep_expired_jails()
                log.info("staff heartbeat sessions=%s jails_expired=%s", touched, expired)
        except Exception:
            log.exception("staff_admin_loop")
            await asyncio.sleep(60)


async def async_main() -> None:
    settings = load_settings()
    logging.getLogger().setLevel(settings.log_level)
    for name in ("httpx", "httpcore", "asyncio", "bale", "aiohttp"):
        logging.getLogger(name).setLevel(logging.WARNING)
    db = await create_database(settings)
    log.info("DATABASE_BACKEND=postgresql (Railway) — SQLite runtime disabled")

    try:
        if not await db.health_check():
            raise RuntimeError("DB health failed")
        game = Game(db, owner_id=settings.owner_id, group_id=settings.main_group)
        game.apply_settings(settings)
        await game.bootstrap()
        log.info(
            "New Generation world ready owner_id=%s mode=%s",
            settings.owner_id,
            settings.database_mode,
        )
        # Free countries of players inactive 3+ days on every startup
        try:
            purged = await game.purge_inactive_players(days=3)
            if purged:
                log.info("startup inactive purge: %s players", len(purged))
            else:
                log.info("startup inactive purge: none")
        except Exception:
            log.exception("startup inactive purge")

        asyncio.create_task(daily_loop(game))
        asyncio.create_task(world_news_loop(game))

        if not settings.bale_token:
            log.error("BALE_TOKEN missing — offline bootstrap only")
            await game.daily_payout_all()
            return

        bot = await create_bot(settings.bale_token)
        game.bot = bot
        register_handlers(bot, {"game": game, "settings": settings, "db": db})
        # Drop old queued group logs so restart does not spam the group
        try:
            from datetime import datetime, timezone
            dropped = await game.discard_pending_group_logs()
            game._group_log_since = datetime.now(timezone.utc).isoformat()
            log.info("group logs: discarded %s stale queued rows; since=%s", dropped, game._group_log_since)
        except Exception:
            log.exception("discard stale group logs")
            game._group_log_since = None
        asyncio.create_task(group_log_loop(game, bot))
        asyncio.create_task(owner_inbox_loop(game, bot, settings.owner_id))
        asyncio.create_task(dm_notice_loop(game, bot))
        game._bot_ref = bot
        asyncio.create_task(staff_admin_loop(game))
        log.info("Starting Bale bot (python-bale-bot)")
        # python-bale-bot on Railway is the 2.5.0-style package:
        #   Bot.connect() -> get_me() + updater.start() (long-poll forever)
        # Newer experimental APIs use setup()/start_polling(); support both.
        async with bot:
            if hasattr(bot, "connect") and callable(getattr(bot, "connect")):
                log.info("Using bot.connect() (python-bale-bot classic)")
                await bot.connect()
            else:
                me = await bot.get_me()
                uname = getattr(me, "username", None) or getattr(me, "first_name", None)
                uid = getattr(me, "id", None) or getattr(me, "user_id", None)
                log.info("Bale identity ok user=%s id=%s", uname, uid)
                updater = getattr(bot, "updater", None)
                if updater is None:
                    raise RuntimeError("Bot.updater missing")
                if hasattr(updater, "start") and callable(updater.start):
                    log.info("Using updater.start()")
                    await updater.start()
                elif hasattr(updater, "start_polling") and callable(updater.start_polling):
                    if hasattr(updater, "setup"):
                        await updater.setup()
                    fetcher = getattr(bot, "_updater_fetcher_wrapper", None)
                    if callable(fetcher):
                        asyncio.create_task(fetcher())
                    log.info("Using updater.start_polling()")
                    await updater.start_polling()
                    await asyncio.Event().wait()
                else:
                    # Last resort: manual long-poll + event dispatch
                    log.info("Using manual get_updates loop")
                    offset = None
                    bot.dispatch("ready") if hasattr(bot, "dispatch") else None
                    while True:
                        try:
                            updates = await bot.get_updates(offset=offset)
                        except Exception:
                            log.exception("get_updates failed")
                            await asyncio.sleep(2)
                            continue
                        if not updates:
                            await asyncio.sleep(0.3)
                            continue
                        for upd in updates:
                            try:
                                uid = getattr(upd, "update_id", None)
                                if uid is not None:
                                    offset = int(uid) + 1
                                if hasattr(bot, "process_update"):
                                    await bot.process_update(upd)
                                else:
                                    msg = getattr(upd, "message", None)
                                    cb = getattr(upd, "callback_query", None)
                                    if msg is not None and hasattr(bot, "dispatch"):
                                        bot.dispatch("message", msg)
                                        bot.dispatch("on_message", msg)
                                    if cb is not None and hasattr(bot, "dispatch"):
                                        bot.dispatch("callback", cb)
                                        bot.dispatch("on_callback", cb)
                            except Exception:
                                log.exception("process update failed")
    finally:
        await db.close()


def main():
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        log.info("stop")


if __name__ == "__main__":
    main()
