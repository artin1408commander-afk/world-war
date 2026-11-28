"""WORLD WAR — Staff ranks, permissions, duty, jail, warnings, admin logs.

Additive layer on existing game DB. Does not reset player data.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")

# ── Ranks (ordered low → high) ──────────────────────────────────────────
RANK_ORDER = [
    "helper",
    "helper_manager",
    "moderator",
    "admin",
    "admin_manager",
    "co_leader",
    "manager",
    "director",
    "country_manager",
    "creator",
]

RANK_FA = {
    "helper": "Helper",
    "helper_manager": "Helper Manager",
    "moderator": "Moderator",
    "admin": "Admin",
    "admin_manager": "Admin Manager",
    "co_leader": "Co-Leader",
    "manager": "Manager / Funder",
    "director": "Director",
    "country_manager": "Country Manager",
    "creator": "Creator",
}

# permission -> minimum ranks that have it (creator always has all)
_PERMS: dict[str, set[str]] = {
    "duty.use": set(RANK_ORDER),
    "players.view": set(RANK_ORDER),
    "players.search": set(RANK_ORDER),
    "players.warn": set(RANK_ORDER),
    "tickets.handle": set(RANK_ORDER),
    "rules.handle": set(RANK_ORDER),
    "statements.handle": set(RANK_ORDER),
    "countries.list": set(RANK_ORDER),
    "helpers.manage": {"helper_manager", "moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.jail": {"helper_manager", "moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.unjail": {"helper_manager", "moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.money": {"helper_manager", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.income": {"helper_manager", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.hp": {"helper_manager", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.ban": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.view_stats": {"helper_manager", "admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.warn": {"helper_manager", "admin_manager", "co_leader", "manager", "director", "creator"},
    "owner.panel": {"creator"},
    "staff.manage": {"creator"},
    "staff.broadcast": {"creator"},
    "hp.unlimited": {"creator"},
}

STAFF_MONEY = 10_000_000_000.0
STAFF_HP = 10_000_000_000.0
STAFF_COUNTRY_NAME = "Admin"
JAIL_MIN_MINUTES = 15
JAIL_MAX_MINUTES = 5 * 60
HP_STAFF_CAP = 2000  # non-creator max set


def rank_label(rank: str) -> str:
    return RANK_FA.get(rank, rank or "?")


def has_perm(rank: str | None, perm: str) -> bool:
    if not rank:
        return False
    rank = str(rank).lower().strip()
    if rank == "creator":
        return True
    allowed = _PERMS.get(perm)
    if not allowed:
        return False
    return rank in allowed


def parse_jail_duration(text: str) -> int:
    """Return minutes. Raises ValueError."""
    t = (text or "").strip().replace(" ", "")
    t = t.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not t:
        raise ValueError("مدت زمان خالی است.")
    unit = t[-1]
    num_s = t[:-1] if unit in ("د", "س", "m", "h", "M", "H") else t
    try:
        n = int(float(num_s))
    except Exception as e:
        raise ValueError("فرمت نامعتبر. مثال: 15 د یا 5 س") from e
    if unit in ("س", "h", "H"):
        minutes = n * 60
    elif unit in ("د", "m", "M") or unit.isdigit() or num_s == t:
        # bare number = minutes
        if unit.isdigit() or (unit not in ("د", "س", "m", "h", "M", "H") and num_s == t):
            minutes = int(float(t))
        else:
            minutes = n
    else:
        minutes = n
    if minutes < JAIL_MIN_MINUTES or minutes > JAIL_MAX_MINUTES:
        raise ValueError(f"مدت باید بین {JAIL_MIN_MINUTES} دقیقه تا {JAIL_MAX_MINUTES // 60} ساعت باشد.")
    return minutes


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_tehran() -> datetime:
    return datetime.now(TEHRAN)


def iso(dt: datetime | None = None) -> str:
    d = dt or now_utc()
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


class AdminSystem:
    def __init__(self, db, game=None):
        self.db = db
        self.game = game

    async def ensure_schema(self) -> None:
        stmts = [
            """
            CREATE TABLE IF NOT EXISTS ng_staff (
                player_id BIGINT PRIMARY KEY,
                rank TEXT NOT NULL,
                joined_at TEXT NOT NULL,
                duty_status TEXT NOT NULL DEFAULT 'off',
                duty_started_at TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                staff_setup INTEGER NOT NULL DEFAULT 0,
                notes TEXT DEFAULT ''
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_duty_sessions (
                id INTEGER PRIMARY KEY,
                player_id BIGINT NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                duration_sec INTEGER DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_staff_daily (
                player_id BIGINT NOT NULL,
                day TEXT NOT NULL,
                duty_seconds INTEGER NOT NULL DEFAULT 0,
                tickets INTEGER NOT NULL DEFAULT 0,
                rules INTEGER NOT NULL DEFAULT 0,
                statements INTEGER NOT NULL DEFAULT 0,
                warnings INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (player_id, day)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_player_warnings (
                id INTEGER PRIMARY KEY,
                player_id BIGINT NOT NULL,
                admin_id BIGINT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_staff_warnings (
                id INTEGER PRIMARY KEY,
                staff_id BIGINT NOT NULL,
                by_id BIGINT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_rank_history (
                id INTEGER PRIMARY KEY,
                player_id BIGINT NOT NULL,
                old_rank TEXT,
                new_rank TEXT NOT NULL,
                by_id BIGINT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_jail (
                player_id BIGINT PRIMARY KEY,
                start_at TEXT NOT NULL,
                end_at TEXT NOT NULL,
                reason TEXT NOT NULL,
                by_admin BIGINT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                released_at TEXT,
                released_by BIGINT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_admin_action_logs (
                id INTEGER PRIMARY KEY,
                admin_id BIGINT,
                admin_rank TEXT,
                action TEXT NOT NULL,
                target_id BIGINT,
                detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                posted INTEGER NOT NULL DEFAULT 0
            )
            """,
        ]
        for s in stmts:
            try:
                await self.db.execute(s)
            except Exception:
                log.exception("admin schema")
        # sequence-like ids for sqlite/postgres portability: use max+1
        for col_table in (
            "ng_duty_sessions",
            "ng_player_warnings",
            "ng_staff_warnings",
            "ng_rank_history",
            "ng_admin_action_logs",
        ):
            pass

    async def _next_id(self, table: str) -> int:
        try:
            row = await self.db.fetchrow(f"SELECT COALESCE(MAX(id),0) AS m FROM {table}")
            return int((row or {}).get("m") or 0) + 1
        except Exception:
            return int(now_utc().timestamp())

    # ── Staff CRUD ──────────────────────────────────────────────────────
    async def get_staff(self, pid: int) -> dict | None:
        try:
            row = await self.db.fetchrow(
                "SELECT * FROM ng_staff WHERE player_id=$1 AND COALESCE(active,1)=1",
                (int(pid),),
            )
            return dict(row) if row else None
        except Exception:
            log.exception("get_staff")
            return None

    async def get_rank(self, pid: int) -> str | None:
        # Creator = primary owner from game
        g = self.game
        if g and hasattr(g, "is_primary_owner") and g.is_primary_owner(int(pid)):
            return "creator"
        if g and hasattr(g, "is_owner") and g.is_owner(int(pid)):
            # co-owners treated as co_leader minimum unless staff rank higher
            st = await self.get_staff(pid)
            if st:
                return str(st.get("rank") or "co_leader")
            return "co_leader"
        st = await self.get_staff(pid)
        return str(st["rank"]) if st else None

    async def check_perm(self, pid: int, perm: str) -> bool:
        rank = await self.get_rank(pid)
        return has_perm(rank, perm)

    async def list_staff(self) -> list[dict]:
        try:
            rows = await self.db.fetch(
                "SELECT * FROM ng_staff WHERE COALESCE(active,1)=1 ORDER BY rank, player_id"
            )
            return [dict(r) for r in (rows or [])]
        except Exception:
            log.exception("list_staff")
            return []

    async def add_staff(self, actor: int, target: int, rank: str) -> str:
        rank = str(rank).lower().strip()
        if rank not in RANK_FA:
            raise ValueError("رنک نامعتبر است.")
        if not await self.check_perm(actor, "staff.manage") and not (
            self.game and self.game.is_primary_owner(actor)
        ):
            raise PermissionError("فقط Creator")
        now = iso()
        existing = await self.db.fetchrow("SELECT * FROM ng_staff WHERE player_id=$1", (int(target),))
        old = (existing or {}).get("rank") if existing else None
        if existing:
            await self.db.execute(
                "UPDATE ng_staff SET rank=$1, active=1, joined_at=COALESCE(joined_at,$2) WHERE player_id=$3",
                (rank, now, int(target)),
            )
        else:
            await self.db.execute(
                """
                INSERT INTO ng_staff (player_id, rank, joined_at, duty_status, active, staff_setup)
                VALUES ($1,$2,$3,'off',1,0)
                """,
                (int(target), rank, now),
            )
        hid = await self._next_id("ng_rank_history")
        await self.db.execute(
            """
            INSERT INTO ng_rank_history (id, player_id, old_rank, new_rank, by_id, created_at)
            VALUES ($1,$2,$3,$4,$5,$6)
            """,
            (hid, int(target), old, rank, int(actor), now),
        )
        await self.apply_staff_account(int(target))
        await self.log_action(actor, "staff_add", target, f"rank={rank}")
        return f"✅ بازیکن {target} با رنک {rank_label(rank)} به تیم مدیریت اضافه شد."

    async def remove_staff(self, actor: int, target: int) -> str:
        if not await self.check_perm(actor, "staff.manage") and not (
            self.game and self.game.is_primary_owner(actor)
        ):
            raise PermissionError("فقط Creator")
        st = await self.get_staff(target)
        if not st:
            raise ValueError("این کاربر در تیم مدیریت نیست.")
        # end duty if active
        if str(st.get("duty_status")) == "on":
            await self.go_off_duty(int(target), announce=False)
        await self.db.execute(
            "UPDATE ng_staff SET active=0, duty_status='off', duty_started_at=NULL WHERE player_id=$1",
            (int(target),),
        )
        hid = await self._next_id("ng_rank_history")
        await self.db.execute(
            """
            INSERT INTO ng_rank_history (id, player_id, old_rank, new_rank, by_id, created_at)
            VALUES ($1,$2,$3,$4,$5,$6)
            """,
            (hid, int(target), st.get("rank"), "removed", int(actor), iso()),
        )
        await self.log_action(actor, "staff_remove", target, f"was={st.get('rank')}")
        return f"✅ دسترسی مدیریتی {target} حذف شد (دادهٔ تاریخی حفظ شد)."

    async def change_rank(self, actor: int, target: int, new_rank: str) -> str:
        new_rank = str(new_rank).lower().strip()
        if new_rank not in RANK_FA:
            raise ValueError("رنک نامعتبر")
        if not await self.check_perm(actor, "staff.manage"):
            raise PermissionError("فقط Creator")
        st = await self.get_staff(target)
        if not st:
            raise ValueError("ابتدا به تیم اضافه شود.")
        old = st.get("rank")
        await self.db.execute(
            "UPDATE ng_staff SET rank=$1 WHERE player_id=$2",
            (new_rank, int(target)),
        )
        hid = await self._next_id("ng_rank_history")
        await self.db.execute(
            """
            INSERT INTO ng_rank_history (id, player_id, old_rank, new_rank, by_id, created_at)
            VALUES ($1,$2,$3,$4,$5,$6)
            """,
            (hid, int(target), old, new_rank, int(actor), iso()),
        )
        await self.log_action(actor, "rank_change", target, f"{old}->{new_rank}")
        return f"✅ رنک {target}: {rank_label(old)} → {rank_label(new_rank)}"

    async def apply_staff_account(self, pid: int) -> None:
        """Set Staff defaults without wiping unrelated player history."""
        g = self.game
        if not g:
            return
        now = iso()
        try:
            # Ensure player row
            await g.touch_player(int(pid))
        except Exception:
            pass
        try:
            # Flag staff country on player notes — use a synthetic country code STAFF_{pid} only if no country
            row = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(pid),))
            code = (row or {}).get("country_code")
            if not code:
                # leave country empty; boost wallet via country if exists
                pass
            if code:
                await self.db.execute(
                    """
                    UPDATE ng_countries SET treasury=$1, hp=$2, max_hp=$2, is_destroyed=0
                    WHERE country_code=$3 AND owner_player_id=$4
                    """,
                    (STAFF_MONEY, STAFF_HP, code, int(pid)),
                )
            await self.db.execute(
                "UPDATE ng_staff SET staff_setup=1 WHERE player_id=$1",
                (int(pid),),
            )
        except Exception:
            log.exception("apply_staff_account %s", pid)

    # ── Duty ────────────────────────────────────────────────────────────
    async def go_on_duty(self, pid: int) -> tuple[str, bool]:
        """Returns (message, newly_started)."""
        st = await self.get_staff(pid)
        rank = await self.get_rank(pid)
        if not rank or not has_perm(rank, "duty.use"):
            raise PermissionError("شما رنک مدیریتی معتبر ندارید.")
        if st and str(st.get("duty_status")) == "on" and st.get("duty_started_at"):
            return ("شما از قبل On Duty هستید.", False)
        now = iso()
        if not st:
            # auto-create staff row for owners
            await self.db.execute(
                """
                INSERT INTO ng_staff (player_id, rank, joined_at, duty_status, duty_started_at, active, staff_setup)
                VALUES ($1,$2,$3,'on',$4,1,0)
                ON CONFLICT (player_id) DO UPDATE SET duty_status='on', duty_started_at=$4, active=1, rank=COALESCE(ng_staff.rank,$2)
                """,
                (int(pid), rank, now, now),
            )
        else:
            try:
                await self.db.execute(
                    "UPDATE ng_staff SET duty_status='on', duty_started_at=$1 WHERE player_id=$2",
                    (now, int(pid)),
                )
            except Exception:
                await self.db.execute(
                    "UPDATE ng_staff SET duty_status='on', duty_started_at=$1 WHERE player_id=$2",
                    (now, int(pid)),
                )
        sid = await self._next_id("ng_duty_sessions")
        await self.db.execute(
            """
            INSERT INTO ng_duty_sessions (id, player_id, started_at, ended_at, duration_sec, active)
            VALUES ($1,$2,$3,NULL,0,1)
            """,
            (sid, int(pid), now),
        )
        await self.log_action(pid, "duty_on", pid, "")
        return ("✅ تایم کاری شروع شد — On Duty", True)

    async def go_off_duty(self, pid: int, announce: bool = True) -> str:
        st = await self.get_staff(pid)
        if not st or str(st.get("duty_status")) != "on":
            return "شما On Duty نیستید."
        started = parse_iso(st.get("duty_started_at")) or now_utc()
        end = now_utc()
        dur = max(0, int((end - started).total_seconds()))
        await self.db.execute(
            "UPDATE ng_staff SET duty_status='off', duty_started_at=NULL WHERE player_id=$1",
            (int(pid),),
        )
        # close active session
        try:
            row = await self.db.fetchrow(
                """
                SELECT id, started_at FROM ng_duty_sessions
                WHERE player_id=$1 AND COALESCE(active,1)=1
                ORDER BY id DESC LIMIT 1
                """,
                (int(pid),),
            )
            if row:
                await self.db.execute(
                    """
                    UPDATE ng_duty_sessions
                    SET ended_at=$1, duration_sec=$2, active=0 WHERE id=$3
                    """,
                    (iso(end), dur, int(row["id"])),
                )
        except Exception:
            log.exception("close duty session")
        day = now_tehran().strftime("%Y-%m-%d")
        try:
            await self.db.execute(
                """
                INSERT INTO ng_staff_daily (player_id, day, duty_seconds)
                VALUES ($1,$2,$3)
                ON CONFLICT (player_id, day) DO UPDATE SET
                  duty_seconds = ng_staff_daily.duty_seconds + $3
                """,
                (int(pid), day, dur),
            )
        except Exception:
            # sqlite upsert fallback
            try:
                ex = await self.db.fetchrow(
                    "SELECT duty_seconds FROM ng_staff_daily WHERE player_id=$1 AND day=$2",
                    (int(pid), day),
                )
                if ex:
                    await self.db.execute(
                        "UPDATE ng_staff_daily SET duty_seconds=COALESCE(duty_seconds,0)+$1 WHERE player_id=$2 AND day=$3",
                        (dur, int(pid), day),
                    )
                else:
                    await self.db.execute(
                        "INSERT INTO ng_staff_daily (player_id, day, duty_seconds) VALUES ($1,$2,$3)",
                        (int(pid), day, dur),
                    )
            except Exception:
                log.exception("staff daily")
        await self.log_action(pid, "duty_off", pid, f"sec={dur}")
        mins = dur // 60
        return f"✅ Off Duty ثبت شد. مدت این Session: {mins} دقیقه ({dur} ثانیه)."

    async def duty_status_text(self, pid: int) -> str:
        st = await self.get_staff(pid)
        rank = await self.get_rank(pid)
        if not rank:
            return "رنک مدیریتی ندارید."
        on = st and str(st.get("duty_status")) == "on"
        lines = [
            f"🎖 رنک: {rank_label(rank)}",
            f"وضعیت: {'🟢 On Duty' if on else '🔴 Off Duty'}",
        ]
        if on and st.get("duty_started_at"):
            started = parse_iso(st.get("duty_started_at"))
            if started:
                sec = int((now_utc() - started).total_seconds())
                lines.append(f"مدت Session فعلی: {sec // 60} دقیقه")
        day = now_tehran().strftime("%Y-%m-%d")
        try:
            drow = await self.db.fetchrow(
                "SELECT * FROM ng_staff_daily WHERE player_id=$1 AND day=$2",
                (int(pid), day),
            )
            if drow:
                lines.append(f"امروز: {int(drow.get('duty_seconds') or 0)//60} دقیقه Duty")
        except Exception:
            pass
        return "\n".join(lines)

    # ── Jail ────────────────────────────────────────────────────────────
    async def get_jail(self, pid: int) -> dict | None:
        try:
            row = await self.db.fetchrow(
                "SELECT * FROM ng_jail WHERE player_id=$1 AND COALESCE(active,1)=1",
                (int(pid),),
            )
            if not row:
                return None
            end = parse_iso(row.get("end_at"))
            if end and end <= now_utc():
                await self.expire_jail(int(pid), automatic=True)
                return None
            return dict(row)
        except Exception:
            log.exception("get_jail")
            return None

    async def assert_not_jailed(self, pid: int) -> None:
        j = await self.get_jail(pid)
        if not j:
            return
        end = parse_iso(j.get("end_at"))
        left = ""
        if end:
            sec = max(0, int((end - now_utc()).total_seconds()))
            left = f"{sec // 60} دقیقه و {sec % 60} ثانیه"
        raise PermissionError(
            f"🔒 شما در حبس موقت قرار دارید.\n⏳ زمان باقی‌مانده: {left or '—'}"
        )

    async def jail_player(self, admin_id: int, target: int, minutes: int, reason: str) -> str:
        if not await self.check_perm(admin_id, "players.jail"):
            raise PermissionError("مجوز Jail ندارید.")
        if minutes < JAIL_MIN_MINUTES or minutes > JAIL_MAX_MINUTES:
            raise ValueError("مدت خارج از محدوده مجاز است.")
        reason = (reason or "").strip()[:500]
        if not reason:
            raise ValueError("دلیل الزامی است.")
        start = now_utc()
        end = start + timedelta(minutes=minutes)
        await self.db.execute(
            """
            INSERT INTO ng_jail (player_id, start_at, end_at, reason, by_admin, active)
            VALUES ($1,$2,$3,$4,$5,1)
            ON CONFLICT (player_id) DO UPDATE SET
              start_at=$2, end_at=$3, reason=$4, by_admin=$5, active=1,
              released_at=NULL, released_by=NULL
            """,
            (int(target), iso(start), iso(end), reason, int(admin_id)),
        )
        await self.log_action(admin_id, "jail", target, f"min={minutes}; {reason}")
        return (
            f"🔒 بازیکن {target} به مدت {minutes} دقیقه Jail شد.\nدلیل: {reason}"
        )

    async def unjail_player(self, admin_id: int, target: int) -> str:
        if not await self.check_perm(admin_id, "players.unjail"):
            raise PermissionError("مجوز Unjail ندارید.")
        j = await self.get_jail(target)
        if not j:
            # force clear
            try:
                await self.db.execute(
                    "UPDATE ng_jail SET active=0, released_at=$1, released_by=$2 WHERE player_id=$3",
                    (iso(), int(admin_id), int(target)),
                )
            except Exception:
                pass
            return "این بازیکن در Jail نیست."
        await self.db.execute(
            "UPDATE ng_jail SET active=0, released_at=$1, released_by=$2 WHERE player_id=$3",
            (iso(), int(admin_id), int(target)),
        )
        await self.log_action(admin_id, "unjail", target, j.get("reason") or "")
        return f"🔓 بازیکن {target} از Jail خارج شد."

    async def expire_jail(self, pid: int, automatic: bool = True) -> None:
        try:
            await self.db.execute(
                "UPDATE ng_jail SET active=0, released_at=$1 WHERE player_id=$2 AND COALESCE(active,1)=1",
                (iso(), int(pid)),
            )
            if automatic:
                await self.log_action(0, "jail_expire", pid, "auto")
        except Exception:
            log.exception("expire_jail")

    async def sweep_expired_jails(self) -> int:
        n = 0
        try:
            rows = await self.db.fetch(
                "SELECT player_id, end_at FROM ng_jail WHERE COALESCE(active,1)=1"
            )
            for r in rows or []:
                end = parse_iso(r.get("end_at"))
                if end and end <= now_utc():
                    await self.expire_jail(int(r["player_id"]), automatic=True)
                    n += 1
        except Exception:
            log.exception("sweep jail")
        return n

    # ── Warnings ────────────────────────────────────────────────────────
    async def warn_player(self, admin_id: int, target: int, reason: str) -> str:
        if not await self.check_perm(admin_id, "players.warn"):
            raise PermissionError("مجوز Warning ندارید.")
        reason = (reason or "").strip()[:800]
        if not reason:
            raise ValueError("متن اخطار خالی است.")
        wid = await self._next_id("ng_player_warnings")
        await self.db.execute(
            """
            INSERT INTO ng_player_warnings (id, player_id, admin_id, reason, created_at)
            VALUES ($1,$2,$3,$4,$5)
            """,
            (wid, int(target), int(admin_id), reason, iso()),
        )
        await self._bump_stat(admin_id, "warnings")
        await self.log_action(admin_id, "player_warn", target, reason)
        return f"⚠️ اخطار برای {target} ثبت شد."

    async def list_player_warnings(self, pid: int, limit: int = 20) -> list[dict]:
        try:
            rows = await self.db.fetch(
                """
                SELECT * FROM ng_player_warnings WHERE player_id=$1
                ORDER BY id DESC LIMIT $2
                """,
                (int(pid), int(limit)),
            )
            return [dict(r) for r in (rows or [])]
        except Exception:
            return []

    async def _bump_stat(self, pid: int, field: str) -> None:
        day = now_tehran().strftime("%Y-%m-%d")
        if field not in ("tickets", "rules", "statements", "warnings"):
            return
        try:
            await self.db.execute(
                f"""
                INSERT INTO ng_staff_daily (player_id, day, {field})
                VALUES ($1,$2,1)
                ON CONFLICT (player_id, day) DO UPDATE SET {field} = ng_staff_daily.{field} + 1
                """,
                (int(pid), day),
            )
        except Exception:
            try:
                ex = await self.db.fetchrow(
                    "SELECT * FROM ng_staff_daily WHERE player_id=$1 AND day=$2",
                    (int(pid), day),
                )
                if not ex:
                    await self.db.execute(
                        f"INSERT INTO ng_staff_daily (player_id, day, {field}) VALUES ($1,$2,1)",
                        (int(pid), day),
                    )
                else:
                    await self.db.execute(
                        f"UPDATE ng_staff_daily SET {field}=COALESCE({field},0)+1 WHERE player_id=$1 AND day=$2",
                        (int(pid), day),
                    )
            except Exception:
                log.exception("bump stat")

    # ── Logs ────────────────────────────────────────────────────────────
    async def log_action(
        self,
        admin_id: int,
        action: str,
        target_id: int | None = None,
        detail: str = "",
    ) -> int:
        rank = await self.get_rank(admin_id) if admin_id else None
        lid = await self._next_id("ng_admin_action_logs")
        try:
            await self.db.execute(
                """
                INSERT INTO ng_admin_action_logs
                (id, admin_id, admin_rank, action, target_id, detail, created_at, posted)
                VALUES ($1,$2,$3,$4,$5,$6,$7,0)
                """,
                (lid, int(admin_id or 0), rank, action, int(target_id or 0), (detail or "")[:2000], iso()),
            )
        except Exception:
            log.exception("log_action")
        return lid

    async def format_staff_profile(self, pid: int) -> str:
        st = await self.get_staff(pid)
        rank = await self.get_rank(pid)
        name = str(pid)
        try:
            p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(pid),))
            if p:
                name = p.get("display_name") or p.get("username") or str(pid)
        except Exception:
            pass
        on = st and str(st.get("duty_status")) == "on"
        day = now_tehran().strftime("%Y-%m-%d")
        dsec = 0
        tickets = rules = statements = warnings = 0
        try:
            drow = await self.db.fetchrow(
                "SELECT * FROM ng_staff_daily WHERE player_id=$1 AND day=$2",
                (int(pid), day),
            )
            if drow:
                dsec = int(drow.get("duty_seconds") or 0)
                tickets = int(drow.get("tickets") or 0)
                rules = int(drow.get("rules") or 0)
                statements = int(drow.get("statements") or 0)
                warnings = int(drow.get("warnings") or 0)
        except Exception:
            pass
        total_sec = 0
        try:
            row = await self.db.fetchrow(
                "SELECT COALESCE(SUM(duration_sec),0) AS s FROM ng_duty_sessions WHERE player_id=$1 AND COALESCE(active,0)=0",
                (int(pid),),
            )
            total_sec = int((row or {}).get("s") or 0)
        except Exception:
            pass
        warn_n = 0
        try:
            row = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_staff_warnings WHERE staff_id=$1",
                (int(pid),),
            )
            warn_n = int((row or {}).get("c") or 0)
        except Exception:
            pass
        return "\n".join([
            f"👤 {name}",
            f"ID: {pid}",
            f"🎖 رنک: {rank_label(rank or (st or {}).get('rank'))}",
            f"عضویت تیم: {(st or {}).get('joined_at') or '—'}",
            f"وضعیت: {'🟢 On Duty' if on else '🔴 Off Duty'}",
            f"Time امروز: {dsec // 60} دقیقه",
            f"Time کلی: {total_sec // 60} دقیقه",
            f"تیکت امروز: {tickets} | قانون: {rules} | بیانیه: {statements}",
            f"هشدار داده‌شده امروز: {warnings}",
            f"اخطار دریافتی از مالک: {warn_n}",
        ])

    def main_panel_rows(self, rank: str) -> list[list[tuple[str, str]]]:
        """Inline button rows for duty panel by rank."""
        rows = [
            [("🔴 Off Duty", "ad:offduty")],
            [("👤 بازیکنان", "ad:players"), ("🔍 سرچ بازیکن", "ad:psearch")],
            [("🎫 تیکت‌ها", "ad:tickets"), ("📜 قوانین", "ad:rules")],
            [("📢 بیانیه‌ها", "ad:statements"), ("🌍 کشورها", "ad:countries")],
        ]
        if has_perm(rank, "helpers.manage"):
            rows.append([("🛡 مدیریت Helper", "ad:helpers")])
        if has_perm(rank, "owner.panel"):
            rows.append([("👑 پنل مالک", "ad:owner")])
        rows.append([("📊 وضعیت Duty", "ad:status")])
        return rows

    def owner_panel_rows(self) -> list[list[tuple[str, str]]]:
        return [
            [("➕ افزودن ادمین", "ad:owner:add"), ("📋 لیست ادمین‌ها", "ad:owner:list")],
            [("🔎 جستجوی ادمین", "ad:owner:search"), ("📨 پیام به ادمین‌ها", "ad:owner:bc")],
            [("🔒 مدیریت Jail", "ad:owner:jail"), ("💰 اقتصاد بازیکن", "ad:owner:eco")],
            [("❤️ HP / بن", "ad:owner:mod"), ("🎖 تغییر رنک", "ad:owner:rank")],
            [("↩️ پنل Duty", "ad:home")],
        ]
