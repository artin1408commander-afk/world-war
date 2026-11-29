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
    "tickets.handle": set(RANK_ORDER),  # helper+
    "rules.handle": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "statements.handle": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "countries.list": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.jail": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.unjail": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.ban": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.unban": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.money": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.income": {"admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.hp": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.reset": {"admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "players.country": {"admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "mass.money": {"admin_manager", "co_leader", "manager", "director", "creator"},
    "mass.hp": {"admin_manager", "co_leader", "manager", "director", "creator"},
    "world.reset": {"co_leader", "manager", "director", "creator"},
    "helpers.manage": {"helper_manager", "moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.view_stats": {"helper_manager", "moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.warn": {"helper_manager", "admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.promote_limited": {"moderator", "admin", "admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.manage": {"admin_manager", "co_leader", "manager", "director", "creator"},
    "staff.broadcast": {"admin_manager", "co_leader", "manager", "director", "creator"},
    "owner.panel": {"co_leader", "manager", "director", "creator"},
    "hp.unlimited": {"creator"},
}

STAFF_MONEY = 10_000_000_000.0
STAFF_HP = 10_000_000_000.0
STAFF_COUNTRY_NAME = "Admin"
# Hidden staff countries (not listed publicly)
STAFF_COUNTRY_BY_RANK = {
    "helper": "HELPER",
    "helper_manager": "HELPER",
    "moderator": "MSTAFF",
    "admin": "ASTAFF",
    "admin_manager": "ASTAFF",
    "co_leader": "COSTAFF",
}
STAFF_COUNTRY_META = {
    "HELPER": ("Helper Country", "HC"),
    "MSTAFF": ("M Country", "MC"),
    "ASTAFF": ("Admin Country", "AC"),
    "COSTAFF": ("Co Country", "CC"),
}
JAIL_MIN_MINUTES = 15
JAIL_MAX_MINUTES = 5 * 60
HP_STAFF_CAP = 2000  # non-creator max set


def format_duty_duration(seconds: int | float) -> str:
    """Human FA duration: N ساعت و M دقیقه."""
    try:
        sec = max(0, int(seconds))
    except Exception:
        sec = 0
    h, rem = divmod(sec, 3600)
    m, _ = divmod(rem, 60)
    if h <= 0 and m <= 0:
        return "۰ دقیقه"
    parts = []
    if h > 0:
        parts.append(f"{h} ساعت")
    parts.append(f"{m} دقیقه")
    return " و ".join(parts)


def rank_label(rank: str) -> str:
    return RANK_FA.get(rank, rank or "?")


def can_assign_rank(actor_rank: str | None, target_new_rank: str) -> bool:
    """Who may grant which ranks."""
    ar = (actor_rank or "").lower()
    nr = (target_new_rank or "").lower()
    if ar == "creator" or ar in ("co_leader", "manager", "director"):
        return nr in RANK_FA and nr != "creator"
    if ar == "admin_manager":
        return nr in ("helper", "helper_manager", "moderator", "admin")
    if ar == "admin":
        return nr in ("helper", "helper_manager", "moderator")
    if ar == "moderator":
        return nr in ("helper", "helper_manager")
    return False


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
        self._confirm_tokens: dict[str, dict] = {}
        self._log_dest_cache: dict[str, str] = {}


    def create_confirm_token(self, actor: int, payload: dict) -> str:
        import secrets
        tok = secrets.token_hex(8)
        self._confirm_tokens[tok] = {
            "actor": int(actor),
            "payload": dict(payload),
            "used": False,
            "ts": now_utc().timestamp(),
        }
        # purge old
        cutoff = now_utc().timestamp() - 900
        dead = [k for k, v in self._confirm_tokens.items() if float(v.get("ts") or 0) < cutoff]
        for k in dead:
            self._confirm_tokens.pop(k, None)
        return tok

    def pop_confirm_token(self, actor: int, tok: str) -> dict | None:
        st = self._confirm_tokens.get(tok)
        if not st:
            return None
        if int(st.get("actor") or 0) != int(actor):
            return None
        if st.get("used"):
            return None
        st["used"] = True
        return st.get("payload")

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
                notes TEXT DEFAULT '',
                country_code TEXT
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
        for alt in (
            "ALTER TABLE ng_staff ADD COLUMN country_code TEXT",
            "ALTER TABLE ng_tickets ADD COLUMN handled_by BIGINT",
            "ALTER TABLE ng_tickets ADD COLUMN accepted_by BIGINT",
            "ALTER TABLE ng_tickets ADD COLUMN accepted_at TEXT",
        ):
            try:
                await self.db.execute(alt)
            except Exception:
                try:
                    await self.db.execute(alt.replace(" ADD COLUMN ", " ADD COLUMN IF NOT EXISTS "))
                except Exception:
                    pass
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
        ar = await self.get_rank(actor)
        if not (
            await self.check_perm(actor, "staff.manage")
            or await self.check_perm(actor, "staff.promote_limited")
            or (self.game and getattr(self.game, "is_primary_owner", lambda x: False)(actor))
            or (self.game and getattr(self.game, "is_owner", lambda x: False)(actor))
        ):
            raise PermissionError("مجوز مدیریت استاف ندارید")
        if not can_assign_rank(ar, rank) and not (
            self.game and getattr(self.game, "is_primary_owner", lambda x: False)(actor)
        ):
            raise PermissionError(f"رنک شما اجازه اعطای «{rank}» را ندارد.")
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

    
    STAFF_KIT = (
        ("cyber_hack_def", 5),
        ("cyber_hack_asset", 5),
        ("g_inf", 100),
    )

    async def ensure_staff_inventory(self, pid: int) -> None:
        """Grant staff kit once; never duplicate on re-init."""
        st = await self.get_staff(pid)
        if not st or int(st.get("staff_setup") or 0) != 1:
            # still try after apply
            pass
        g = self.game
        if not g:
            return
        try:
            code = await g.resolve_country_for_player(int(pid))
        except Exception:
            code = None
        if not code:
            return
        # flag in staff notes or separate column — use staff_setup==1 and kit marker
        notes = (st or {}).get("notes") or ""
        if "kit:v1" in notes:
            return
        for item, qty in self.STAFF_KIT:
            try:
                row = await self.db.fetchrow(
                    "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                    (code, item),
                )
                have = float((row or {}).get("quantity") or 0)
                need = max(0.0, float(qty) - have)
                if need <= 0:
                    continue
                if row:
                    await self.db.execute(
                        "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                        (have + need, code, item),
                    )
                else:
                    await self.db.execute(
                        "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                        (code, item, float(qty)),
                    )
            except Exception:
                log.exception("staff kit item %s", item)
        try:
            new_notes = (notes + "|kit:v1").strip("|")
            await self.db.execute(
                "UPDATE ng_staff SET notes=$1 WHERE player_id=$2",
                (new_notes, int(pid)),
            )
        except Exception:
            pass



    async def _free_player_normal_country(self, pid: int, *, keep_codes: set[str] | None = None) -> None:
        """Detach player from any non-staff (or wrong staff) country and free ownership."""
        keep = {c.upper() for c in (keep_codes or set())}
        g = self.game
        pid = int(pid)
        # countries owned by this player
        try:
            owned = await self.db.fetch(
                "SELECT country_code, entity_type FROM ng_countries WHERE owner_player_id=$1",
                (pid,),
            )
        except Exception:
            owned = []
        for r in owned or []:
            code = str(r.get("country_code") or "").upper()
            et = str(r.get("entity_type") or "country")
            if code in keep and et == "staff_hidden":
                continue
            # free normal or wrong country
            try:
                await self.db.execute(
                    """
                    UPDATE ng_countries
                    SET owner_player_id=NULL
                    WHERE country_code=$1 AND owner_player_id=$2
                    """,
                    (r.get("country_code"), pid),
                )
            except Exception:
                log.exception("free owned country %s", code)
        # clear player.country_code if not keep
        try:
            prow = await self.db.fetchrow(
                "SELECT country_code FROM ng_players WHERE player_id=$1", (pid,)
            )
            cur = str((prow or {}).get("country_code") or "").upper()
            if cur and cur not in keep:
                await self.db.execute(
                    "UPDATE ng_players SET country_code=NULL WHERE player_id=$1",
                    (pid,),
                )
        except Exception:
            log.exception("clear player country_code")

    async def ensure_staff_country(self, pid: int, rank: str) -> str | None:
        """Reset previous country, then assign hidden staff country by rank.

        Creator keeps UN — no change.
        """
        rank = (rank or "").lower()
        pid = int(pid)
        if rank == "creator":
            return None
        code = STAFF_COUNTRY_BY_RANK.get(rank)
        if not code:
            return None
        g = self.game
        if not g:
            return None
        meta = STAFF_COUNTRY_META.get(code) or (code, code)
        name_fa, flag = meta

        # 1) Always reset previous non-matching country first
        await self._free_player_normal_country(pid, keep_codes={code})

        # 2) Ensure staff country exists
        row = await self.db.fetchrow(
            "SELECT country_code, owner_player_id FROM ng_countries WHERE country_code=$1",
            (code,),
        )
        if not row:
            try:
                await self.db.execute(
                    """
                    INSERT INTO ng_countries (
                        country_code, name_fa, flag, owner_player_id, treasury, daily_income,
                        daily_expense, hp, max_hp, is_destroyed, entity_type, leader_fa,
                        leader_title_fa, capital_fa, currency_name_fa, npt_member
                    ) VALUES (
                        $1,$2,$3,$4,$5,0,0,$6,$6,0,'staff_hidden','Staff','مدیر','HQ','Credit',0
                    )
                    """,
                    (code, name_fa, flag, pid, STAFF_MONEY, STAFF_HP),
                )
            except Exception:
                try:
                    await self.db.execute(
                        """
                        INSERT INTO ng_countries (country_code, name_fa, owner_player_id, treasury, hp, max_hp, entity_type)
                        VALUES ($1,$2,$3,$4,$5,$5,'staff_hidden')
                        """,
                        (code, name_fa, pid, STAFF_MONEY, STAFF_HP),
                    )
                except Exception:
                    log.exception("create staff country %s", code)
                    return None
        else:
            try:
                await self.db.execute(
                    """
                    UPDATE ng_countries
                    SET owner_player_id=$1,
                        entity_type='staff_hidden',
                        name_fa=$2,
                        is_destroyed=0,
                        hp=CASE WHEN COALESCE(hp,0)<1 THEN $4 ELSE hp END,
                        max_hp=CASE WHEN COALESCE(max_hp,0)<1 THEN $4 ELSE max_hp END
                    WHERE country_code=$3
                    """,
                    (pid, name_fa, code, STAFF_HP),
                )
            except Exception:
                log.exception("update staff country owner")

        # 3) Bind player
        try:
            await self.db.execute(
                "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
                (code, pid),
            )
        except Exception:
            log.exception("bind player staff country")
        try:
            await self.db.execute(
                "UPDATE ng_staff SET country_code=$1 WHERE player_id=$2",
                (code, pid),
            )
        except Exception:
            pass
        return code

    async def sync_all_staff_countries(self) -> int:
        """Ensure every active staff (non-creator) has the correct hidden country.

        Returns number of staff fixed.
        """
        fixed = 0
        try:
            rows = await self.db.fetch(
                "SELECT player_id, rank, country_code FROM ng_staff WHERE COALESCE(active,1)=1"
            )
        except Exception:
            log.exception("sync staff list")
            return 0
        for r in rows or []:
            pid = int(r["player_id"])
            rank = str(r.get("rank") or "").lower()
            if rank == "creator":
                continue
            want = STAFF_COUNTRY_BY_RANK.get(rank)
            if not want:
                continue
            # current player country
            try:
                prow = await self.db.fetchrow(
                    "SELECT country_code FROM ng_players WHERE player_id=$1", (pid,)
                )
                cur = str((prow or {}).get("country_code") or "").upper()
            except Exception:
                cur = ""
            # also if they still own a normal country
            try:
                owned = await self.db.fetch(
                    """
                    SELECT country_code FROM ng_countries
                    WHERE owner_player_id=$1
                      AND COALESCE(entity_type,'country') <> 'staff_hidden'
                    """,
                    (pid,),
                )
            except Exception:
                owned = []
            need = (cur != want) or bool(owned)
            if need:
                try:
                    await self.ensure_staff_country(pid, rank)
                    fixed += 1
                except Exception:
                    log.exception("sync staff country %s", pid)
        if fixed:
            log.info("sync_all_staff_countries fixed=%s", fixed)
        return fixed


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
            try:
                await self.ensure_staff_inventory(int(pid))
            except Exception:
                log.exception("staff inventory")
            try:
                st = await self.get_staff(int(pid))
                rk = (st or {}).get("rank") or "helper"
                await self.ensure_staff_country(int(pid), str(rk))
            except Exception:
                log.exception("staff country assign")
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
            f"تایم امروز: {format_duty_duration(dsec)}",
            f"تایم کلی: {format_duty_duration(total_sec)}",
            f"تیکت امروز: {tickets} | قانون: {rules} | بیانیه: {statements}",
            f"هشدار داده‌شده امروز: {warnings}",
            f"اخطار دریافتی از مالک: {warn_n}",
        ])



    # ── Staff warning (Helper Manager+) ───────────────────────────────
    async def warn_staff(self, actor: int, target: int, reason: str) -> str:
        if not await self.check_perm(actor, "staff.warn"):
            raise PermissionError("مجوز اخطار به استاف ندارید.")
        ar = await self.get_rank(actor)
        tr = await self.get_rank(target)
        if not tr:
            raise ValueError("هدف عضو تیم نیست.")
        # cannot warn equal/higher ranks (except creator)
        if ar != "creator":
            try:
                if RANK_ORDER.index(tr) >= RANK_ORDER.index(ar):
                    raise PermissionError("نمی‌توانید به رنک هم‌سطح یا بالاتر اخطار بدهید.")
            except ValueError:
                pass
        reason = (reason or "").strip()[:800]
        if not reason:
            raise ValueError("دلیل خالی است.")
        wid = await self._next_id("ng_staff_warnings")
        await self.db.execute(
            """
            INSERT INTO ng_staff_warnings (id, staff_id, by_id, reason, created_at)
            VALUES ($1,$2,$3,$4,$5)
            """,
            (wid, int(target), int(actor), reason, iso()),
        )
        await self.log_action(actor, "staff_warn", target, reason)
        await self.publish_log(
            "admin",
            f"مالک/مدیر به ادمین {target} اخطار مدیریتی داد.\nReason: {reason}\nتوسط: {actor}",
        )
        return f"⚠️ اخطار مدیریتی برای استاف {target} ثبت شد."

    # ── Money / Income / HP ───────────────────────────────────────────
    async def admin_money(self, actor: int, target: int, mode: str, amount: float) -> str:
        if not await self.check_perm(actor, "players.money"):
            raise PermissionError("مجوز مالی ندارید.")
        amount = float(amount)
        if amount < 0:
            raise ValueError("مبلغ منفی مجاز نیست.")
        g = self.game
        code = await g.resolve_country_for_player(int(target))
        if not code:
            raise ValueError("بازیکن کشور ندارد.")
        row = await self.db.fetchrow(
            "SELECT treasury FROM ng_countries WHERE country_code=$1", (code,)
        )
        before = float((row or {}).get("treasury") or 0)
        mode = (mode or "").lower()
        if mode == "give":
            after = before + amount
        elif mode == "take":
            after = max(0.0, before - amount)
        elif mode == "set":
            after = amount
        else:
            raise ValueError("mode نامعتبر")
        await self.db.execute(
            "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
            (after, code),
        )
        try:
            await g.sync_cash_from_country(code)
        except Exception:
            pass
        await self.log_action(
            actor, f"money_{mode}", target, f"{before}->{after} code={code}"
        )
        await self.publish_log(
            "admin",
            f"ادمین {actor} پول پلیر {target} را {mode} کرد.\nقبل: {int(before):,}\nبعد: {int(after):,}",
        )
        return f"✅ پول {target}: {int(before):,} → {int(after):,}"

    async def admin_set_income(self, actor: int, target: int, amount: float) -> str:
        if not await self.check_perm(actor, "players.income"):
            raise PermissionError("مجوز درآمد ندارید.")
        amount = max(0.0, float(amount))
        g = self.game
        code = await g.resolve_country_for_player(int(target))
        if not code:
            raise ValueError("بازیکن کشور ندارد.")
        row = await self.db.fetchrow(
            "SELECT COALESCE(daily_income,0) AS d, COALESCE(income_cut,0) AS c FROM ng_countries WHERE country_code=$1",
            (code,),
        )
        before = float((row or {}).get("d") or 0)
        # set effective daily_income and clear cut; also base grant
        try:
            await self.db.execute(
                "UPDATE ng_countries SET daily_income=$1, income_cut=0 WHERE country_code=$2",
                (amount, code),
            )
        except Exception:
            await self.db.execute(
                "UPDATE ng_countries SET daily_income=$1 WHERE country_code=$2",
                (amount, code),
            )
        try:
            await self.db.execute(
                "UPDATE ng_country_control SET base_daily_income=$1 WHERE country_code=$2",
                (amount, code),
            )
        except Exception:
            pass
        await self.log_action(actor, "set_income", target, f"{before}->{amount}")
        await self.publish_log(
            "admin",
            f"ادمین {actor} درآمد روزانه پلیر {target} را از {int(before):,} به {int(amount):,} تغییر داد.",
        )
        return f"✅ درآمد روزانه {target}: {int(before):,} → {int(amount):,}"

    async def admin_set_hp(self, actor: int, target: int, hp: float) -> str:
        if not await self.check_perm(actor, "players.hp"):
            raise PermissionError("مجوز HP ندارید.")
        hp = float(hp)
        if hp < 1:
            raise ValueError("حداقل HP برابر ۱ است.")
        rank = await self.get_rank(actor)
        if rank != "creator" and hp > HP_STAFF_CAP:
            raise ValueError(f"حداکثر HP برای رنک شما {HP_STAFF_CAP} است.")
        g = self.game
        code = await g.resolve_country_for_player(int(target))
        if not code:
            raise ValueError("بازیکن کشور ندارد.")
        row = await self.db.fetchrow(
            "SELECT hp, max_hp FROM ng_countries WHERE country_code=$1", (code,)
        )
        before = float((row or {}).get("hp") or 0)
        max_hp = float((row or {}).get("max_hp") or 1000)
        if rank != "creator":
            max_hp = max(max_hp, HP_STAFF_CAP)
            if hp > max_hp:
                max_hp = hp
        else:
            max_hp = max(max_hp, hp)
        await self.db.execute(
            "UPDATE ng_countries SET hp=$1, max_hp=$2 WHERE country_code=$3",
            (hp, max_hp, code),
        )
        await self.log_action(actor, "set_hp", target, f"{before}->{hp}")
        await self.publish_log(
            "admin",
            f"ادمین {actor} HP پلیر {target} را از {int(before)} به {int(hp)} تغییر داد.",
        )
        return f"✅ HP {target}: {int(before)} → {int(hp)}"

    # ── Country Manager ───────────────────────────────────────────────
    async def set_staff_country(self, actor: int, target: int, country_code: str) -> str:
        if not await self.check_perm(actor, "staff.manage"):
            raise PermissionError("فقط Creator")
        code = (country_code or "").strip().upper()
        row = await self.db.fetchrow(
            "SELECT country_code FROM ng_countries WHERE country_code=$1", (code,)
        )
        if not row:
            raise ValueError("کشور یافت نشد.")
        await self.db.execute(
            "UPDATE ng_staff SET country_code=$1, rank='country_manager' WHERE player_id=$2",
            (code, int(target)),
        )
        await self.log_action(actor, "assign_country_manager", target, code)
        return f"✅ {target} به‌عنوان Country Manager کشور {code} ثبت شد."

    async def staff_country(self, pid: int) -> str | None:
        st = await self.get_staff(pid)
        if not st:
            return None
        return st.get("country_code")

    async def assert_country_scope(self, pid: int, target_player: int) -> None:
        rank = await self.get_rank(pid)
        if rank != "country_manager":
            return
        my = await self.staff_country(pid)
        if not my:
            raise PermissionError("کشور به شما تخصیص داده نشده.")
        g = self.game
        code = await g.resolve_country_for_player(int(target_player))
        if code != my:
            raise PermissionError("فقط بازیکنان کشور خودتان.")

    # ── Group logging ─────────────────────────────────────────────────
    async def publish_log(self, channel: str, text: str) -> None:
        """channel: admin | public. DB is source of truth; delivery is best-effort.

        Admin logs go to the Owner private chat (PV), not any group.
        Public logs go to the main game group.
        """
        g = self.game
        if not g:
            return
        bot = getattr(g, "_bot_ref", None)
        if not bot or not hasattr(bot, "send_message"):
            return
        body = (text or "")[:3500]
        try:
            if channel == "admin":
                targets: list[int] = []
                oid = int(getattr(g, "owner_id", 0) or 0)
                if oid:
                    targets.append(oid)
                # extra owners if any
                try:
                    extra = getattr(g, "_extra_owner_ids", None) or set()
                    for x in extra:
                        xi = int(x)
                        if xi and xi not in targets:
                            targets.append(xi)
                except Exception:
                    pass
                if not targets:
                    log.warning("publish_log admin: no owner_id configured")
                    return
                for tid in targets:
                    try:
                        await bot.send_message(int(tid), body)
                    except Exception:
                        log.exception("publish_log admin PV to %s", tid)
            else:
                dest = None
                try:
                    dest = await g.get_main_group()
                except Exception:
                    dest = None
                dest = (str(dest).strip() if dest else "") or "@warworld3"
                try:
                    await bot.send_message(dest, body)
                except Exception:
                    log.exception("publish_log public dest=%s", dest)
        except Exception:
            log.exception("publish_log %s", channel)

    async def log_public(self, kind: str, text: str) -> None:
        await self.log_action(0, f"public_{kind}", 0, text[:500])
        await self.publish_log("public", text)

    # ── Duty heartbeat & restore ──────────────────────────────────────
    async def adjust_duty_seconds(self, actor: int, target: int, delta_sec: int) -> str:
        """Owner adjusts staff total/today duty seconds (can be negative)."""
        if not await self.check_perm(actor, "staff.manage") and not (
            self.game and getattr(self.game, "is_primary_owner", lambda x: False)(actor)
        ):
            raise PermissionError("مجوز ندارید")
        # store adjustment on ng_staff_daily for today + a total column via notes not ideal —
        # use ng_staff_daily total bump
        day = datetime.now(TEHRAN).strftime("%Y-%m-%d")
        row = await self.db.fetchrow(
            "SELECT * FROM ng_staff_daily WHERE staff_id=$1 AND day=$2",
            (int(target), day),
        )
        if row:
            new_v = max(0, int(row.get("duty_seconds") or 0) + int(delta_sec))
            await self.db.execute(
                "UPDATE ng_staff_daily SET duty_seconds=$1 WHERE staff_id=$2 AND day=$3",
                (new_v, int(target), day),
            )
        else:
            new_v = max(0, int(delta_sec))
            nid = await self._next_id("ng_staff_daily")
            try:
                await self.db.execute(
                    """
                    INSERT INTO ng_staff_daily (id, staff_id, day, duty_seconds, tickets, rules, statements, warnings)
                    VALUES ($1,$2,$3,$4,0,0,0,0)
                    """,
                    (nid, int(target), day, new_v),
                )
            except Exception:
                await self.db.execute(
                    "INSERT INTO ng_staff_daily (staff_id, day, duty_seconds) VALUES ($1,$2,$3)",
                    (int(target), day, new_v),
                )
        await self.log_action(actor, "duty_adjust", target, f"delta={delta_sec}")
        return f"✅ تایم امروز برای {target}: {format_duty_duration(new_v)} (تغییر {delta_sec} ثانیه)"

    async def duty_heartbeat(self) -> int:
        """Refresh active duty durations into daily stats without double-counting.

        Strategy: store last_heartbeat_at on session via duration_sec snapshot of
        elapsed since start minus already committed. We only update in-memory
        display fields; final commit still on Off Duty.
        Returns number of active sessions touched.
        """
        n = 0
        try:
            rows = await self.db.fetch(
                """
                SELECT id, player_id, started_at, duration_sec
                FROM ng_duty_sessions WHERE COALESCE(active,1)=1
                """
            )
        except Exception:
            return 0
        now = now_utc()
        for r in rows or []:
            started = parse_iso(r.get("started_at"))
            if not started:
                continue
            elapsed = max(0, int((now - started).total_seconds()))
            try:
                await self.db.execute(
                    "UPDATE ng_duty_sessions SET duration_sec=$1 WHERE id=$2 AND COALESCE(active,1)=1",
                    (elapsed, int(r["id"])),
                )
                n += 1
            except Exception:
                pass
        return n

    async def restore_duty_sessions(self) -> int:
        """After restart: keep active sessions; mark staff on duty if session active."""
        n = 0
        try:
            rows = await self.db.fetch(
                "SELECT player_id, started_at FROM ng_duty_sessions WHERE COALESCE(active,1)=1"
            )
            for r in rows or []:
                pid = int(r["player_id"])
                await self.db.execute(
                    """
                    UPDATE ng_staff SET duty_status='on', duty_started_at=COALESCE(duty_started_at,$1)
                    WHERE player_id=$2 AND COALESCE(active,1)=1
                    """,
                    (r.get("started_at"), pid),
                )
                n += 1
        except Exception:
            log.exception("restore duty")
        return n

    async def format_staff_profile_full(self, pid: int) -> str:
        base = await self.format_staff_profile(pid)
        lines = [base, "", "📜 تاریخچه رنک:"]
        try:
            rows = await self.db.fetch(
                "SELECT * FROM ng_rank_history WHERE player_id=$1 ORDER BY id DESC LIMIT 8",
                (int(pid),),
            )
            if not rows:
                lines.append("—")
            for r in rows or []:
                lines.append(
                    f"• {r.get('old_rank')} → {r.get('new_rank')} توسط {r.get('by_id')} @ {r.get('created_at')}"
                )
        except Exception:
            lines.append("—")
        lines.append("")
        lines.append("⚠️ اخطارهای مدیریتی:")
        try:
            rows = await self.db.fetch(
                "SELECT * FROM ng_staff_warnings WHERE staff_id=$1 ORDER BY id DESC LIMIT 5",
                (int(pid),),
            )
            if not rows:
                lines.append("—")
            for r in rows or []:
                lines.append(f"• توسط {r.get('by_id')}: {r.get('reason')[:80]} ({r.get('created_at')})")
        except Exception:
            lines.append("—")
        lines.append("")
        lines.append("🧾 آخرین اقدامات:")
        try:
            rows = await self.db.fetch(
                "SELECT * FROM ng_admin_action_logs WHERE admin_id=$1 ORDER BY id DESC LIMIT 8",
                (int(pid),),
            )
            if not rows:
                lines.append("—")
            for r in rows or []:
                lines.append(f"• {r.get('action')} → {r.get('target_id')} | {str(r.get('detail') or '')[:60]}")
        except Exception:
            lines.append("—")
        st = await self.get_staff(pid)
        if st and st.get("country_code"):
            lines.append(f"\n🌍 کشور مدیریتی: {st.get('country_code')}")
        return "\n".join(lines)


    def main_panel_rows(self, rank: str) -> list[list[tuple[str, str]]]:
        """Inline button rows for duty panel by rank (permission-filtered)."""
        rank = (rank or "helper").lower()
        rows = [[("🔴 Off Duty", "ad:offduty")]]
        if has_perm(rank, "players.view"):
            rows.append([("👤 بازیکنان", "ad:players"), ("🔍 سرچ بازیکن", "ad:psearch")])
        if has_perm(rank, "tickets.handle"):
            rows.append([("🎫 تیکت‌ها", "ad:tickets")])
        if has_perm(rank, "rules.handle"):
            rows.append([("📜 قوانین", "ad:rules")])
        if has_perm(rank, "statements.handle"):
            rows.append([("📢 بیانیه‌ها", "ad:statements")])
        if has_perm(rank, "countries.list"):
            rows.append([("🌍 کشورها", "ad:countries")])
        if rank == "country_manager":
            rows.append([("🏛 کشور من (مدیر)", "ad:cm:home")])
        if has_perm(rank, "helpers.manage"):
            rows.append([("🛡 مدیریت استاف", "ad:helpers")])
        if has_perm(rank, "players.ban"):
            rows.append([("🚫 بن/آن‌بن", "ad:moderation")])
        if has_perm(rank, "owner.panel"):
            rows.append([("👑 پنل مالک", "ad:owner")])
        rows.append([("📊 وضعیت Duty", "ad:status")])
        return rows

    def owner_panel_rows(self) -> list[list[tuple[str, str]]]:
        return [
            [("➕ افزودن ادمین", "ad:owner:add"), ("➖ حذف ادمین", "ad:owner:remove")],
            [("📋 لیست ادمین‌ها", "ad:owner:list"), ("🔎 جستجوی ادمین", "ad:owner:search")],
            [("📨 پیام به ادمین‌ها", "ad:owner:bc"), ("🌍 Country Manager", "ad:owner:cm")],
            [("🔒 Jail", "ad:psearch"), ("👤 سرچ بازیکن", "ad:psearch")],
            [("↩️ پنل اصلی ادمین", "ad:home")],
        ]
