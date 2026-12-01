"""New Generation game core — countries, economy, war, peace, admin."""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from database.interface import Database
from modules.ng.catalog import CATALOG, CAT_FA
from modules.ng.admin_system import AdminSystem, rank_label, has_perm, parse_jail_duration, RANK_FA, RANK_ORDER
from modules.ng import equipment as eq
from modules.ng.legendary import LegendaryService, LegendaryError
from modules.ng.alliances import AllianceService, AllianceError, create_cost, DESTROY_WAIT_SEC
from modules.ng.alliance_groups import AllianceGroupPool, AllianceGroupError
from modules.ng.control import ControlService, ControlError
from modules.ng.donations import DonationService, DonationError
from modules.ng.hacker import HackerService, HackerError, HACKER_CODE, ALLOWED_OWNER_ID
from modules.ng import special_countries as special
from modules.ng.special_countries import PAHLAVI_CODE, PAHLAVI_ALLOWED_PID, PERSONALIZED

log = logging.getLogger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")
SEED_PATH = Path(__file__).resolve().parents[2] / "data" / "countries" / "seed_ng.json"
UN_CODE = "UN"

def is_un_code(code: str | None) -> bool:
    """UN, UN2, UN3, ... are all United Nations faction countries."""
    c = (code or "").strip().upper()
    if c == "UN":
        return True
    if c.startswith("UN") and len(c) > 2 and c[2:].isdigit():
        return True
    return False

RECOVERY_WINDOW_SEC = 6 * 60 * 60  # 6 hours owner recovery window
# Shop sells nuke_bomb; older workshop used item_atom_bomb — both accepted
ATOM_BOMB_CODES = ("nuke_bomb", "item_atom_bomb")
LETHAL_HP_RATIO = 0.05
LETHAL_HP_ABS = 15.0


def _is_lethal_hp(hp, max_hp) -> bool:
    try:
        hp = float(hp or 0)
        max_hp = float(max_hp or 1000) or 1000.0
    except Exception:
        return True
    if hp <= 0 or hp <= LETHAL_HP_ABS:
        return True
    if hp <= max_hp * LETHAL_HP_RATIO:
        return True
    return False



class GameError(Exception):
    pass


class Game:
    def __init__(self, db: Database, owner_id: int = 0, group_id: str | None = None):
        self.db = db
        self.owner_id = owner_id
        self._extra_owner_ids: set[int] = set()
        self.group_id = group_id  # main/public group (statements always here)
        self.log_group_id = None  # dedicated log group (all logs; statements also)
        self._cat = {c["item_code"]: c for c in CATALOG}
        self.alliances = AllianceService(self)
        self.alliance_groups = AllianceGroupPool(self)
        self.legendary = LegendaryService(self)
        self.control = ControlService(self)
        self.donations = DonationService(self)
        self.hacker = HackerService(self)

    # ---------- bootstrap ----------
    async def bootstrap(self) -> None:
        try:
            await self.alliance_groups.ensure_schema()
        except Exception:
            log.exception("alliance group schema")
        # Staff/admin system must be ready before any /admin /aduty command
        try:
            self.admin_sys = AdminSystem(self.db, self)
            await self.admin_sys.ensure_schema()
            try:
                await self.admin_sys.restore_duty_sessions()
            except Exception:
                log.exception("restore duty on boot")
            try:
                await self.admin_sys.seed_staff_countries()
                nfix = await self.admin_sys.sync_all_staff_countries()
                log.info("staff countries synced fixed=%s", nfix)
            except Exception:
                log.exception("sync staff countries on boot")
            try:
                await self.admin_sys.sweep_expired_jails()
            except Exception:
                log.exception("jail sweep on boot")
            log.info("admin_sys ready")
        except Exception:
            log.exception("admin_sys bootstrap")
            try:
                self.admin_sys = AdminSystem(self.db, self)
            except Exception:
                self.admin_sys = None
        self._attack_locks: dict[int, float] = {}

        meta = await self.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
        now = datetime.now(timezone.utc).isoformat()
        if not meta:
            await self.db.execute(
                """
                INSERT INTO world_meta (id, started_at, war_enabled, nuclear_enabled, log_flags_json, main_group_id, reset_count)
                VALUES (1,$1,1,0,$2,$3,0)
                """,
                (now, json.dumps(self._default_logs()), self.group_id),
            )
        else:
            try:
                # main_group_id historically used for log target; prefer log_group_id
                lg = meta.get("log_group_id") or meta.get("main_group_id")
                if lg is not None and str(lg).strip():
                    self.log_group_id = str(lg).strip()
            except Exception:
                pass
        for stmt in (
            "ALTER TABLE ng_countries ADD COLUMN double_hp INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE ng_countries ADD COLUMN entity_type TEXT NOT NULL DEFAULT 'country'",
            "ALTER TABLE ng_players ADD COLUMN cash REAL NOT NULL DEFAULT 0",
            "ALTER TABLE ng_players ADD COLUMN joined_day TEXT",
            "ALTER TABLE world_meta ADD COLUMN last_daily_date TEXT",
            "ALTER TABLE world_meta ADD COLUMN main_group_id TEXT",
            "ALTER TABLE world_meta ADD COLUMN log_group_id TEXT",
            "ALTER TABLE world_meta ADD COLUMN hardcore_mode INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE ng_countries ADD COLUMN income_cut DOUBLE PRECISION NOT NULL DEFAULT 0",
            """CREATE TABLE IF NOT EXISTS ng_user_pending (
                player_id BIGINT PRIMARY KEY,
                kind TEXT NOT NULL,
                data_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS ng_defense_hits (
                country_code TEXT PRIMARY KEY,
                hits INTEGER NOT NULL DEFAULT 0,
                break_at INTEGER NOT NULL DEFAULT 3
            )""",
        ):
            try:
                await self.db.execute(stmt)
            except Exception:
                pass
        try:
            await self.control.ensure_tables()
        except Exception:
            pass
        try:
            await self.db.execute("""
                CREATE TABLE IF NOT EXISTS ng_finance_ops (
                    op_key TEXT PRIMARY KEY,
                    country_code TEXT NOT NULL,
                    delta REAL NOT NULL,
                    actor_id INTEGER,
                    reason TEXT,
                    created_at TEXT
                )
            """)
        except Exception:
            pass
        try:
            # Legendary system removed from gameplay; keep table ensure best-effort only
            if getattr(self, "legendary", None) is not None:
                await self.legendary.ensure_tables()
            try:
                await self.db.execute(
                    "UPDATE ng_country_control SET base_daily_income=300000000 WHERE COALESCE(base_daily_income,0)<300000000"
                )
            except Exception:
                log.exception("force_base_daily_300m")

            try:
                n = await self.legendary.expire_all_active_effects("bootstrap")
                if n:
                    log.info("cleared %s active legendary effects on startup", n)
            except Exception:
                log.exception("expire legendary on bootstrap")
        except Exception:
            log.exception("legendary ensure")
        try:
            await self.donations.ensure_tables()
            await self.hacker.ensure_tables()
            await self.hacker.ensure_seed_country()
            await special.ensure_personalized_countries(self.db)
        except Exception:
            log.exception("donations ensure")
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_destroy_snapshots (
                    id INTEGER PRIMARY KEY,
                    player_id INTEGER NOT NULL,
                    country_code TEXT NOT NULL,
                    treasury REAL NOT NULL DEFAULT 0,
                    max_hp REAL NOT NULL DEFAULT 1000,
                    inventory_json TEXT NOT NULL DEFAULT '[]',
                    buildings_json TEXT NOT NULL DEFAULT '[]',
                    destroyed_at TEXT NOT NULL,
                    recovered INTEGER NOT NULL DEFAULT 0,
                    recovered_at TEXT
                )
                """
            )
        except Exception:
            log.exception("destroy snapshots table")
        await self._seed_catalog()
        await self._seed_countries()
        try:
            await special.ensure_personalized_countries(self.db)
        except Exception:
            log.exception("personalized countries")
        await self.ensure_owner_tables()
        await self.ensure_un_country()
        try:
            await self.ensure_staff_countries()
        except Exception:
            log.exception("ensure_staff_countries boot")
        await self.ensure_all_owner_countries()
        await self._seed_bot_settings()
        # Apply owner-requested global war cooldowns (safe; does not touch war/hardcore flags)
        try:
            await self._write_setting_raw("attack_cooldown_sec", "30")
            await self._write_setting_raw("nuke_cooldown_sec", "60")
            log.info("war cooldowns applied: attack=30s nuke=60s")
        except Exception:
            log.exception("apply war cooldowns on bootstrap")
        await self._seed_membership()

    def _default_logs(self) -> dict:
        keys = [
            "buy","sell","attack","destroy","statement","peace","aid_money","aid_army",
            "ban","unban","trade","admin",
        ]
        return {k: True for k in keys}

    async def ensure_shop_catalog(self) -> None:
        """Force-seed catalog so new items appear without full world reset."""
        try:
            await self._seed_catalog()
        except Exception:
            log.exception("ensure_shop_catalog seed")
        # Explicitly upsert NEW items from code catalog (DB may lag behind deploy)
        try:
            from modules.ng.catalog import CATALOG, NEW_ITEM_CODES
            by_code = {c["item_code"]: c for c in CATALOG}
            for code in NEW_ITEM_CODES:
                c = by_code.get(code)
                if not c:
                    continue
                exists = await self.db.fetchrow(
                    "SELECT item_code FROM ng_shop_catalog WHERE item_code=$1", (code,)
                )
                vals = (
                    c["item_code"], c["category"], c["name_fa"], c.get("description_fa") or "",
                    float(c.get("unit_price") or 0), int(c.get("max_per_order") or 5),
                    float(c.get("power_score") or 0), float(c.get("daily_income") or 0),
                    float(c.get("maintenance") or 0), int(c.get("is_building") or 0),
                )
                if not exists:
                    try:
                        await self.db.execute(
                            """
                            INSERT INTO ng_shop_catalog (
                                item_code, category, name_fa, description_fa, unit_price, max_per_order,
                                power_score, daily_income, maintenance, is_building
                            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                            """,
                            vals,
                        )
                    except Exception:
                        log.exception("insert new shop item %s", code)
                else:
                    try:
                        await self.db.execute(
                            """
                            UPDATE ng_shop_catalog SET
                                category=$2, name_fa=$3, description_fa=$4,
                                unit_price=$5, max_per_order=$6, power_score=$7,
                                daily_income=$8, maintenance=$9, is_building=$10
                            WHERE item_code=$1
                            """,
                            vals,
                        )
                    except Exception:
                        log.exception("update new shop item %s", code)
                self._cat[code] = dict(c)
        except Exception:
            log.exception("ensure_shop_catalog NEW upsert")
        # Always sync memory catalog from CATALOG (source of truth for NEW items)
        try:
            from modules.ng.catalog import CATALOG
            for c in CATALOG:
                code = c.get("item_code")
                if not code:
                    continue
                self._cat[code] = dict(c)
        except Exception:
            log.exception("sync _cat from CATALOG")
        try:
            await self._reload_catalog_prices()
        except Exception:
            pass

    async def _seed_catalog(self) -> None:
        """Insert new items; refresh metadata for existing without wiping inventory."""
        for c in CATALOG:
            exists = await self.db.fetchrow(
                "SELECT item_code FROM ng_shop_catalog WHERE item_code=$1", (c["item_code"],)
            )
            vals = (
                c["item_code"], c["category"], c["name_fa"], c["description_fa"],
                c["unit_price"], c["max_per_order"], c["power_score"],
                c["daily_income"], c["maintenance"], c["is_building"],
            )
            if not exists:
                await self.db.execute(
                    """
                    INSERT INTO ng_shop_catalog (
                        item_code, category, name_fa, description_fa, unit_price, max_per_order,
                        power_score, daily_income, maintenance, is_building
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                    """,
                    vals,
                )
            else:
                await self.db.execute(
                    """
                    UPDATE ng_shop_catalog SET
                        category=$2, name_fa=$3, description_fa=$4,
                        unit_price=$5, max_per_order=$6, power_score=$7, daily_income=$8,
                        maintenance=$9, is_building=$10
                    WHERE item_code=$1
                    """,
                    (
                        c["item_code"], c["category"], c["name_fa"], c["description_fa"],
                        c["unit_price"], c["max_per_order"], c["power_score"],
                        c["daily_income"], c["maintenance"], c["is_building"],
                    ),
                )
            self._cat[c["item_code"]] = dict(c)
        # full sync
        for c in CATALOG:
            self._cat[c["item_code"]] = dict(c)
        await self._reload_catalog_prices()

    async def _seed_countries(self) -> None:
        data = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        for c in data:
            exists = await self.db.fetchrow(
                "SELECT country_code FROM ng_countries WHERE country_code=$1", (c["code"],)
            )
            if exists:
                continue
            # free country — no treasury until claimed
            et = str(c.get("entity_type") or "country")
            npt = 0 if et == "group" else int(c.get("npt", 1))
            await self.db.execute(
                """
                INSERT INTO ng_countries (
                    country_code, name_fa, name_en, flag, capital_fa, leader_fa, leader_title_fa,
                    currency_code, currency_name_fa, npt_member, owner_player_id, treasury, hp, max_hp, is_destroyed, entity_type
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,NULL,0,1000,1000,0,$11)
                """,
                (
                    c["code"], c["name_fa"], c["name_en"], c["flag"], c["capital_fa"],
                    c["leader_fa"], c["leader_title_fa"], c["currency_code"], c["currency_name_fa"],
                    npt, et,
                ),
            )



        # Sync entity_type / force NPT off for groups without wiping ownership
        try:
            data = json.loads(SEED_PATH.read_text(encoding="utf-8"))
            for c in data:
                et = str(c.get("entity_type") or "country")
                if et == "group":
                    await self.db.execute(
                        "UPDATE ng_countries SET entity_type='group', npt_member=0 WHERE country_code=$1",
                        (c["code"],),
                    )
                else:
                    await self.db.execute(
                        "UPDATE ng_countries SET entity_type=COALESCE(NULLIF(entity_type,''),'country') WHERE country_code=$1",
                        (c["code"],),
                    )
        except Exception:
            log.exception("entity_type sync")


    async def ensure_owner_tables(self) -> None:
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_extra_owners (
                    player_id INTEGER PRIMARY KEY,
                    un_code TEXT NOT NULL UNIQUE,
                    added_by INTEGER,
                    created_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        except Exception:
            log.exception("ensure ng_extra_owners")


    def apply_settings(self, settings) -> None:
        """Apply centralized Settings (recovered defaults) onto live Game attributes."""
        self.settings = settings
        if getattr(settings, "main_group", None):
            self.group_id = settings.main_group
        self.ATTACK_COOLDOWN_SEC = int(settings.attack_cooldown_sec)
        self.CYBER_HACK_COOLDOWN_SEC = int(settings.cyber_hack_cooldown_sec)
        self.REF_INVITEE_REWARD = float(settings.ref_invitee_reward)
        self.REF_REFERRER_REWARD = float(settings.ref_referrer_reward)
        self.MAX_LOOT_ABS = float(settings.max_loot_abs)
        self.BOMB_MONEY_COST = float(settings.bomb_money_cost)
        self.WS_UPGRADE_BASE = float(settings.ws_upgrade_base)
        self.WS_URANIUM_BASE_COST = float(settings.ws_uranium_base_cost)
        self.WS_URANIUM_BASE_AMOUNT = float(settings.ws_uranium_base_amount)
        self.WS_URANIUM_BASE_MINUTES = float(settings.ws_uranium_base_minutes)
        self.WS_RESEARCH_BASE_COST = float(settings.ws_research_base_cost)
        self.WS_RESEARCH_BASE_POINTS = float(settings.ws_research_base_points)
        self.WS_RESEARCH_BASE_MINUTES = float(settings.ws_research_base_minutes)
        self.daily_income_base = float(settings.daily_income_base)
        self.un_starting_treasury = float(settings.un_starting_treasury)
        # alliances module-level tunables
        try:
            import modules.ng.alliances as al
            al.BASE_CREATE_COST = int(settings.alliance_base_create_cost)
            al.COST_PER_EXTRA_MEMBER = int(settings.alliance_cost_per_extra_member)
            al.COST_PER_100M_TREASURY = int(settings.alliance_cost_per_100m_treasury)
            al.BASE_MEMBER_SLOTS = int(settings.alliance_base_member_slots)
            al.BASE_TREASURY_CAP = float(settings.alliance_base_treasury_cap)
            al.MIN_MEMBERS = int(settings.alliance_min_members)
            al.MAX_MEMBERS = int(settings.alliance_max_members)
            al.MIN_TREASURY_CAP = float(settings.alliance_min_treasury_cap)
            al.MAX_TREASURY_CAP = float(settings.alliance_max_treasury_cap)
            al.MAX_CREATE_COST = int(settings.alliance_max_create_cost)
            al.RENAME_COST = int(settings.alliance_rename_cost)
            al.BETRAYAL_WINDOW_SEC = int(settings.alliance_betrayal_window_sec)
            al.BETRAYAL_PENALTY_SEC = int(settings.alliance_betrayal_penalty_sec)
            al.DESTROY_WAIT_SEC = int(settings.alliance_destroy_wait_sec)
        except Exception:
            log.exception("apply alliance settings")
        try:
            import modules.ng.donations as dn
            dn.MAX_REQUESTS_PER_DAY = int(settings.donation_max_requests_per_day)
            dn.COOLDOWN_HOURS = int(settings.donation_cooldown_hours)
        except Exception:
            log.exception("apply donation settings")

    def is_primary_owner(self, pid: int) -> bool:
        """Only config OWNER_ID may manage the co-owner list."""
        return bool(self.owner_id) and int(pid) == int(self.owner_id)

    async def list_extra_owner_ids(self) -> list[int]:
        try:
            rows = await self.db.fetch(
                "SELECT player_id FROM ng_extra_owners WHERE COALESCE(active,1)=1"
            )
            return [int(r["player_id"]) for r in rows]
        except Exception:
            return []

    async def all_owner_ids(self) -> list[int]:
        ids = []
        if self.owner_id:
            ids.append(int(self.owner_id))
        for x in await self.list_extra_owner_ids():
            if x not in ids:
                ids.append(x)
        return ids

    async def ensure_un_country(self) -> None:
        """Ensure UN country exists and is permanently owned by the bot owner."""
        if not self.owner_id:
            return
        row = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE country_code=$1", (UN_CODE,)
        )
        now = datetime.now(timezone.utc).isoformat()
        if not row:
            await self.db.execute(
                """
                INSERT INTO ng_countries (
                    country_code, name_fa, name_en, flag, capital_fa, leader_fa, leader_title_fa,
                    currency_code, currency_name_fa, npt_member, owner_player_id, treasury, hp, max_hp, is_destroyed, claimed_at
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,1,$10,$11,1000,1000,0,$12)
                """,
                (
                    UN_CODE, "سازمان ملل", "United Nations", "🇺🇳", "نیویورک",
                    "دبیرکل سازمان ملل", "دبیرکل", "UND", "واحد سازمان ملل",
                    self.owner_id, float(getattr(self, "un_starting_treasury", 200_000_000.0)), now,
                ),
            )
        else:
            await self.db.execute(
                """
                UPDATE ng_countries
                SET owner_player_id=$1, is_destroyed=0, name_fa='سازمان ملل', flag='🇺🇳'
                WHERE country_code=$2
                """,
                (self.owner_id, UN_CODE),
            )
        # bind owner player row
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (self.owner_id,))
        if not p:
            await self.db.execute(
                "INSERT INTO ng_players (player_id, username, display_name, country_code, joined_at, last_seen_at) VALUES ($1,$2,$3,$4,$5,$5)",
                (self.owner_id, "owner", "مالک", UN_CODE, now),
            )
        else:
            # only force UN if owner has no other country or already UN
            cur = p.get("country_code")
            if not cur or cur == UN_CODE:
                await self.db.execute(
                    "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
                    (UN_CODE, self.owner_id),
                )

    def starting_capital(self, code: str) -> float:

        data = {c["code"]: c for c in json.loads(SEED_PATH.read_text(encoding="utf-8"))}
        mult = float(data.get(code, {}).get("capital_mult", 0.8))
        base = random.uniform(50_000_000, 100_000_000)
        return round(base * mult, 2)

    # ---------- players ----------
    async def ensure_staff_countries(self) -> None:
        """Create real hidden staff countries (same shape as UN), if missing.

        Codes: HELPER, MSTAFF, ASTAFF, COSTAFF — hidden like UN (entity_type=staff_hidden).
        """
        defs = [
            ("HELPER", "هلپر", "Helper Country", "🛡"),
            ("MSTAFF", "کشور مادراتور", "Moderator Country", "🛡"),
            ("ASTAFF", "کشور ادمین", "Admin Country", "🛡"),
            ("COSTAFF", "کشور کولیدر", "Co-Leader Country", "🛡"),
        ]
        now = datetime.now(timezone.utc).isoformat()
        for code, name_fa, name_en, flag in defs:
            row = await self.db.fetchrow(
                "SELECT country_code FROM ng_countries WHERE UPPER(country_code)=$1",
                (code,),
            )
            if row:
                # keep name/flag/entity updated
                try:
                    await self.db.execute(
                        """
                        UPDATE ng_countries
                        SET name_fa=$1, name_en=$2, flag=$3, is_destroyed=0,
                            entity_type='staff_hidden'
                        WHERE UPPER(country_code)=$4
                        """,
                        (name_fa, name_en, flag, code),
                    )
                except Exception:
                    try:
                        await self.db.execute(
                            """
                            UPDATE ng_countries
                            SET name_fa=$1, flag=$2, is_destroyed=0
                            WHERE UPPER(country_code)=$3
                            """,
                            (name_fa, flag, code),
                        )
                    except Exception:
                        log.exception("update staff country %s", code)
                continue
            # Insert exactly like UN (minimal required columns)
            try:
                await self.db.execute(
                    """
                    INSERT INTO ng_countries (
                        country_code, name_fa, name_en, flag, capital_fa, leader_fa, leader_title_fa,
                        currency_code, currency_name_fa, npt_member, owner_player_id, treasury, hp, max_hp, is_destroyed, claimed_at
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,0,NULL,$10,1000,1000,0,$11)
                    """,
                    (
                        code, name_fa, name_en, flag, "HQ",
                        "Staff", "مدیر", "STF", "واحد استاف",
                        10_000_000_000.0, now,
                    ),
                )
            except Exception:
                log.exception("insert staff country primary %s", code)
                try:
                    await self.db.execute(
                        """
                        INSERT INTO ng_countries (
                            country_code, name_fa, flag, owner_player_id, treasury, hp, max_hp, is_destroyed
                        ) VALUES ($1,$2,$3,NULL,$4,1000,1000,0)
                        """,
                        (code, name_fa, flag, 10_000_000_000.0),
                    )
                except Exception:
                    log.exception("insert staff country fallback %s", code)
                    continue
            # mark hidden like UN special entity
            for stmt, args in (
                ("UPDATE ng_countries SET entity_type='staff_hidden' WHERE country_code=$1", (code,)),
                ("UPDATE ng_countries SET entity_type='staff_hidden' WHERE UPPER(country_code)=$1", (code,)),
            ):
                try:
                    await self.db.execute(stmt, args)
                    break
                except Exception:
                    continue
            log.info("created staff country %s", code)


    async def touch_player(self, pid: int, username=None, display=None) -> dict:
        try:
            await self.touch_activity(pid)
        except Exception:
            pass
        now = datetime.now(timezone.utc).isoformat()
        row = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (pid,))
        if row:
            await self.db.execute(
                "UPDATE ng_players SET username=COALESCE($1,username), display_name=COALESCE($2,display_name), last_seen_at=$3 WHERE player_id=$4",
                (username, display, now, pid),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_players (player_id, username, display_name, joined_at, last_seen_at) VALUES ($1,$2,$3,$4,$4)",
                (pid, username, display, now),
            )
        if self.is_owner(int(pid)):
            if self.is_primary_owner(int(pid)):
                await self.ensure_un_country()
            else:
                try:
                    er = await self.db.fetchrow(
                        "SELECT un_code FROM ng_extra_owners WHERE player_id=$1 AND COALESCE(active,1)=1",
                        (int(pid),),
                    )
                    if er:
                        await self.ensure_owner_faction_country(int(pid), str(er["un_code"]))
                except Exception:
                    pass
        return await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (pid,))

    async def assert_not_banned(self, pid: int) -> None:
        # Jail blocks all gameplay (separate from ban)
        try:
            if getattr(self, "admin_sys", None):
                await self.admin_sys.assert_not_jailed(int(pid))
        except PermissionError as e:
            raise GameError(str(e))
        ban = await self.get_ban_info(pid)
        if ban:
            raise GameError("BANNED")

    async def resolve_country_for_player(self, pid: int, *, include_un_for_owner: bool = False) -> Optional[str]:
        """Canonical country for a player: ownership in ng_countries wins over ng_players cache."""
        pid = int(pid)
        # Staff countries: player.country_code wins when pointed at staff_hidden
        try:
            prow = await self.db.fetchrow(
                "SELECT country_code FROM ng_players WHERE player_id=$1", (pid,)
            )
            pc = str((prow or {}).get("country_code") or "").upper()
            if pc in ("HELPER", "MSTAFF", "ASTAFF", "COSTAFF"):
                return pc
            if pc:
                crow = await self.db.fetchrow(
                    "SELECT entity_type FROM ng_countries WHERE country_code=$1", (pc,)
                )
                if crow and str(crow.get("entity_type") or "") == "staff_hidden":
                    return pc
        except Exception:
            pass
        if include_un_for_owner and self.is_owner(pid):
            if self.is_primary_owner(pid):
                await self.ensure_un_country()
                un_code = UN_CODE
            else:
                row = await self.db.fetchrow(
                    "SELECT un_code FROM ng_extra_owners WHERE player_id=$1 AND COALESCE(active,1)=1",
                    (pid,),
                )
                un_code = str(row["un_code"]) if row else None
                if un_code:
                    await self.ensure_owner_faction_country(pid, un_code)
            # Prefer non-UN owned country if any, else UN faction
            owned = await self.db.fetchrow(
                """
                SELECT country_code FROM ng_countries
                WHERE owner_player_id=$1 AND COALESCE(is_destroyed,0)=0
                ORDER BY claimed_at DESC
                """,
                (pid,),
            )
            if owned and not is_un_code(owned["country_code"]):
                return owned["country_code"]
            if un_code:
                return un_code
            if self.is_primary_owner(pid):
                return UN_CODE
        # 1) authoritative: country whose owner is this player (exclude UN faction for normal players)
        owned = await self.db.fetchrow(
            """
            SELECT country_code FROM ng_countries
            WHERE owner_player_id=$1 AND COALESCE(is_destroyed,0)=0
            ORDER BY claimed_at DESC
            """,
            (pid,),
        )
        if owned:
            code = owned["country_code"]
            if is_un_code(code) and not self.is_owner(pid):
                return None
            # heal split-brain cache
            try:
                await self.db.execute(
                    "UPDATE ng_players SET country_code=$1 WHERE player_id=$2 AND (country_code IS NULL OR country_code<>$1)",
                    (code, pid),
                )
            except Exception:
                pass
            return code
        # 2) fallback cache on player row
        p = await self.db.fetchrow("SELECT country_code FROM ng_players WHERE player_id=$1", (pid,))
        code = (p or {}).get("country_code")
        if not code or (is_un_code(code) and not self.is_owner(pid)):
            return None
        c = await self.db.fetchrow(
            "SELECT owner_player_id, is_destroyed FROM ng_countries WHERE country_code=$1",
            (code,),
        )
        if not c or int(c.get("is_destroyed") or 0):
            return None
        if c.get("owner_player_id") is not None and int(c["owner_player_id"]) != pid:
            # stale cache — clear it
            try:
                await self.db.execute(
                    "UPDATE ng_players SET country_code=NULL WHERE player_id=$1", (pid,)
                )
            except Exception:
                pass
            return None
        return code

    async def player_country(self, pid: int) -> Optional[str]:
        if self.is_owner(int(pid)):
            # bind UN faction country for any owner
            if self.is_primary_owner(int(pid)):
                await self.ensure_un_country()
                return UN_CODE
            # co-owner
            try:
                row = await self.db.fetchrow(
                    "SELECT un_code FROM ng_extra_owners WHERE player_id=$1 AND COALESCE(active,1)=1",
                    (int(pid),),
                )
                if row:
                    code = str(row["un_code"])
                    await self.ensure_owner_faction_country(int(pid), code)
                    return code
            except Exception:
                log.exception("co-owner country resolve")
        return await self.resolve_country_for_player(pid, include_un_for_owner=False)

    # ---------- claim ----------
    async def is_group(self, code: str | None) -> bool:
        if not code:
            return False
        row = await self.db.fetchrow(
            "SELECT entity_type FROM ng_countries WHERE country_code=$1", (code,)
        )
        return bool(row) and str(row.get("entity_type") or "country") == "group"

    async def is_hacker(self, code: str | None) -> bool:
        if not code:
            return False
        if (code or "").upper() == HACKER_CODE:
            return True
        row = await self.db.fetchrow(
            "SELECT entity_type FROM ng_countries WHERE country_code=$1", (code,)
        )
        return bool(row) and str(row.get("entity_type") or "") == "hacker"

    async def list_countries(self, *, for_owner: bool = False, include_un: bool = False) -> list[dict]:
        # heal inconsistent rows: owned but marked destroyed
        try:
            await self.db.execute(
                """
                UPDATE ng_countries
                SET is_destroyed=0
                WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=1
                """
            )
        except Exception:
            pass
        rows = await self.db.fetch(
            "SELECT * FROM ng_countries WHERE COALESCE(is_destroyed,0)=0 ORDER BY name_fa"
        )
        if for_owner or include_un:
            return rows
        return [r for r in rows if not is_un_code(r.get("country_code"))]


    async def cleanup_zombie_owned_countries(self) -> int:
        """Free owned countries stuck near 0 HP so they leave attack/owner lists."""
        rows = await self.db.fetch(
            """
            SELECT country_code, owner_player_id, hp, max_hp, treasury
            FROM ng_countries
            WHERE owner_player_id IS NOT NULL AND country_code <> $1
            """,
            (UN_CODE,),
        )
        n = 0
        now = datetime.now(timezone.utc)
        for r in rows:
            if not _is_lethal_hp(r.get("hp"), r.get("max_hp")):
                continue
            code = r["country_code"]
            prev = r.get("owner_player_id")
            try:
                async with self.db.transaction() as tx:
                    try:
                        if prev:
                            await self._capture_destroy_snapshot(
                                tx, int(prev), code,
                                treasury_override=float(r.get("treasury") or 0),
                                max_hp_override=float(r.get("max_hp") or 1000),
                                clear_assets=True,
                            )
                    except Exception:
                        log.exception("zombie snapshot %s", code)
                    await tx.execute(
                        """
                        UPDATE ng_countries
                        SET owner_player_id=NULL, claimed_at=NULL, is_destroyed=0,
                            hp=1000, max_hp=1000,
                            daily_income=0, daily_expense=0
                        WHERE country_code=$1
                        """,
                        (code,),
                    )
                    try:
                        await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (code,))
                    except Exception:
                        pass
                    if prev:
                        until = (now + timedelta(seconds=int(DESTROY_WAIT_SEC or 1800))).isoformat()
                        await tx.execute(
                            "UPDATE ng_players SET country_code=NULL, destroy_cooldown_until=$1 WHERE player_id=$2",
                            (until, int(prev)),
                        )
                n += 1
                log.info("freed zombie country %s prev_owner=%s", code, prev)
            except Exception:
                log.exception("cleanup zombie %s", code)
        return n

    async def list_attack_targets(self, attacker_code: str | None, page: int = 0, page_size: int = 25) -> tuple[list[dict], int]:
        """All currently owned, living countries except attacker — always live from DB."""
        try:
            await self.db.execute(
                """
                UPDATE ng_countries
                SET is_destroyed=0
                WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=1
                """
            )
        except Exception:
            pass
        try:
            await self.cleanup_zombie_owned_countries()
        except Exception:
            log.exception("cleanup zombies list_attack_targets")
        rows = await self.db.fetch(
            """
            SELECT * FROM ng_countries
            WHERE owner_player_id IS NOT NULL
              AND COALESCE(is_destroyed,0)=0
              AND COALESCE(hp, 0) > 15
              AND country_code <> $1
              AND country_code <> $2
            ORDER BY name_fa
            """,
            (attacker_code or "", UN_CODE),
        )
        total = len(rows)
        page = max(0, int(page))
        page_size = max(5, min(40, int(page_size)))
        start = page * page_size
        return rows[start:start + page_size], total

    async def claim(self, pid: int, code: str) -> dict:
        await self.assert_not_banned(pid)
        code = code.upper()
        if code == UN_CODE:
            raise GameError("کشور سازمان ملل فقط متعلق به مالک بازی است و قابل انتخاب نیست.")
        if code == HACKER_CODE or code == "ANON":
            # Only the designated player ID may claim ANON (normal country otherwise)
            allowed = False
            try:
                if int(pid) == int(ALLOWED_OWNER_ID):
                    allowed = True
            except Exception:
                pass
            try:
                row = await self.db.fetchrow(
                    "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
                    (HACKER_CODE,),
                )
                if row and row.get("owner_player_id") and int(row["owner_player_id"]) == int(pid):
                    allowed = True
            except Exception:
                pass
            if not allowed:
                raise GameError(
                    "کشور آنانیموس فقط برای بازیکن مجاز قابل انتخاب است."
                )
        if special.is_personalized_code(code):
            if not special.can_claim_personalized(code, int(pid)):
                # allow current owner re-bind
                try:
                    row = await self.db.fetchrow(
                        "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
                        (code,),
                    )
                    if row and row.get("owner_player_id") and int(row["owner_player_id"]) == int(pid):
                        pass
                    else:
                        meta = special.PERSONALIZED.get(code) or {}
                        raise GameError(
                            f"کشور «{meta.get('name_fa') or code}» فقط برای بازیکن مجاز قابل انتخاب است."
                        )
                except GameError:
                    raise
                except Exception:
                    raise GameError("این کشور شخصی‌سازی‌شده فقط برای بازیکن مجاز است.")
        p = await self.touch_player(pid)
        # live ownership beats stale ng_players.country_code cache
        live = await self.resolve_country_for_player(int(pid))
        if live:
            if (p.get("country_code") or "") != live:
                await self.db.execute(
                    "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
                    (live, int(pid)),
                )
            raise GameError("شما هم‌اکنون یک کشور دارید.")
        # clear stale cache if no live ownership
        if p.get("country_code"):
            await self.db.execute(
                "UPDATE ng_players SET country_code=NULL WHERE player_id=$1",
                (int(pid),),
            )
        cd = p.get("destroy_cooldown_until")
        if cd:
            try:
                if datetime.now(timezone.utc) < datetime.fromisoformat(cd.replace("Z", "+00:00")):
                    raise GameError("کشور شما نابود شده است. تا ۳۰ دقیقه امکان انتخاب کشور جدید ندارید.")
            except GameError:
                raise
            except Exception:
                pass
        capital = self.starting_capital(code)
        now = datetime.now(timezone.utc).isoformat()
        # persistent player cash survives world reset / re-claim / destroy
        try:
            cash = float(await self.get_player_cash(int(pid)) or 0)
        except Exception:
            cash = 0.0
        # NEVER replace saved cash with country starting capital after reset.
        # Only brand-new players (cash == 0) receive country starting capital.
        if cash > 0:
            start_money = float(cash)
        else:
            start_money = float(capital)
            try:
                await self.set_player_cash(int(pid), float(capital))
            except Exception:
                log.exception("seed player cash on claim")
        await self.assert_can_claim_country(int(pid))
        async with self.db.transaction() as tx:
            c = await tx.fetchrow(
                "SELECT * FROM ng_countries WHERE country_code=$1", (code,)
            )
            if not c or int(c.get("is_destroyed") or 0):
                raise GameError("کشور معتبر نیست.")
            if c.get("owner_player_id"):
                raise GameError("این کشور دارای بازیکن است.")
            # atomic claim — treasury from persistent cash
            await tx.execute(
                """
                UPDATE ng_countries SET owner_player_id=$1, treasury=$2, claimed_at=$3, hp=1000, max_hp=1000, is_destroyed=0, double_hp=0
                WHERE country_code=$4 AND owner_player_id IS NULL
                """,
                (pid, start_money, now, code),
            )
            check = await tx.fetchrow(
                "SELECT owner_player_id FROM ng_countries WHERE country_code=$1", (code,)
            )
            if not check or int(check["owner_player_id"]) != pid:
                raise GameError("کشور در لحظه آخر توسط بازیکن دیگری گرفته شد.")
            await tx.execute(
                """
                UPDATE ng_players
                SET country_code=$1, destroy_cooldown_until=NULL
                WHERE player_id=$2
                """,
                (code, pid),
            )
        # ANON is a normal country; no special on_claim hooks
        await self.log_activity("claim", f"انتخاب کشور {await self.country_name_only(code)}", code, pid)
        return await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))

    # ---------- economy / shop ----------
    async def effective_shop_multiplier(self, pid: int, country: dict) -> float:
        m = self.shop_price_multiplier(country)
        try:
            m *= await self.alliances.shop_mult_for_player(pid)
        except Exception:
            pass
        try:
            code = country.get("country_code") if country else None
            if code:
                m *= await self.control.satisfaction_shop_mult(code)
                oil = await self.control.global_oil_price_mult()
                # mild global pressure already in oil mult for energy items applied in cart later
                m *= min(1.15, 1.0 + (oil - 1.0) * 0.2)
        except Exception:
            pass
        try:
            disc = await self.get_shop_discount_pct()
            if disc > 0:
                m *= max(0.3, 1.0 - disc / 100.0)
        except Exception:
            pass
        return m

    def shop_price_multiplier(self, country: dict) -> float:

        pen = country.get("peace_penalty_until")
        if not pen:
            return 1.0
        try:
            if datetime.now(timezone.utc) < datetime.fromisoformat(str(pen).replace("Z", "+00:00")):
                return 1.15
        except Exception:
            pass
        return 1.0

    async def cart_add(self, pid: int, item: str, qty: float) -> str:
        await self.assert_can_shop(pid)
        meta = self._cat.get(item) or {}
        if not meta:
            raise GameError("کالا یافت نشد")
        if item == "d_nuke_shield":
            code = await self.player_country(pid)
            if not code:
                raise GameError("کشور ندارید")
            await self.assert_can_buy_nuke_shield(code, 1)
            qty = 1.0
        # Custom typed qty and buttons share the same hard cap: 250 per cart line
        CART_LINE_CAP = 1000.0
        max_one = float(meta.get("max_per_order") or 10)
        if max_one < 1:
            max_one = 1
        cart_cap = CART_LINE_CAP
        try:
            from modules.ng.store_service import to_whole_qty
            qty = float(to_whole_qty(qty))
        except Exception:
            try:
                qty = float(int(float(qty)))
            except (TypeError, ValueError):
                qty = 1.0
        if qty <= 0:
            return "⚠ مقدار باید بین ۱ تا ۲۵۰ باشد."
        qty = max(1.0, min(CART_LINE_CAP, float(int(qty))))
        row = await self.db.fetchrow(
            "SELECT quantity FROM ng_cart WHERE player_id=$1 AND item_code=$2", (pid, item)
        )
        prev = float(row["quantity"]) if row else 0.0
        nq = min(cart_cap, prev + qty)
        added = nq - prev
        if added <= 0:
            return (
                f"⚠ سقف سبد برای «{meta.get('name_fa')}» پر است "
                f"(حداکثر {int(cart_cap)} در سبد)."
            )
        if row:
            await self.db.execute(
                "UPDATE ng_cart SET quantity=$1 WHERE player_id=$2 AND item_code=$3",
                (nq, pid, item),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_cart (player_id, item_code, quantity) VALUES ($1,$2,$3)",
                (pid, item, nq),
            )
        note = ""
        if added + 1e-9 < qty:
            note = chr(10) + f"(درخواست {int(qty)} بود؛ به سقف سبد محدود شد)"
        return (
            f"✅ {meta.get('name_fa')} × {int(added)} به سبد اضافه شد."
            + chr(10)
            + f"جمع این کالا در سبد: {int(nq)}"
            + note
        )

    async def cart_view(self, pid: int, country_code: str) -> tuple[str, float, list]:
        c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (country_code,))
        mult = await self.effective_shop_multiplier(pid, c or {})
        rows = await self.db.fetch("SELECT * FROM ng_cart WHERE player_id=$1", (pid,))
        total = 0.0
        items = []
        lines = ["🛒 سبد خرید", ""]
        for r in rows:
            meta = self._cat[r["item_code"]]
            price = float(meta["unit_price"]) * mult
            lt = price * float(r["quantity"])
            total += lt
            items.append({**r, **meta, "line_total": lt, "unit_price_eff": price})
            lines.append(f"• {meta['name_fa']} × {int(float(r['quantity']))} = {int(lt):,}")
        if not rows:
            lines.append("سبد خالی است.")
        lines.append(f"\nجمع: {int(total):,}")
        try:
            disc = await self.get_shop_discount_pct()
            if disc > 0:
                lines.append(f"🏷 تخفیف سراسری فعال: {int(disc)}٪")
        except Exception:
            pass
        if mult > 1:
            lines.append("⚠ قیمت‌ها به‌خاطر نقض پیمان ۱۵٪ افزایش یافته‌اند.")
        return "\n".join(lines), total, items

    async def checkout(self, pid: int, country_code: str) -> str:
        await self.assert_can_shop(pid)
        checkout_key = None
        try:
            from modules.ng.purchase_service import begin_checkout, finalize_checkout_dedup
            checkout_key = await begin_checkout(self.db, pid)
        except ValueError as e:
            raise GameError(str(e)) from e
        except Exception:
            log.exception("checkout begin")
        _, total, items = await self.cart_view(pid, country_code)
        if not items:
            raise GameError("سبد خالی است.")
        now = datetime.now(timezone.utc).isoformat()
        async with self.db.transaction() as tx:
            c = await tx.fetchrow(
                "SELECT * FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (country_code, pid),
            )
            if not c:
                raise GameError("مالکیت کشور معتبر نیست.")
            if float(c["treasury"]) < total:
                raise GameError("موجودی خزانه برای این خرید کافی نیست.")
            # nuclear gate
            meta_w = await tx.fetchrow("SELECT nuclear_enabled FROM world_meta WHERE id=1")
            nuke_on = int((meta_w or {}).get("nuclear_enabled") or 0) == 1
            for it in items:
                if it.get("category") == "nuclear" and not nuke_on:
                    raise GameError("قابلیت هسته‌ای بازی توسط سازمان ملل بسته است.")
                if it.get("item_code") == "d_nuke_shield":
                    await self.assert_can_buy_nuke_shield(country_code, float(it.get("quantity") or it.get("qty") or 1))
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(c["treasury"]) - total, country_code),
            )
            for it in items:
                inv = await tx.fetchrow(
                    "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                    (country_code, it["item_code"]),
                )
                q = float(it["quantity"])
                if inv:
                    await tx.execute(
                        "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                        (float(inv["quantity"]) + q, country_code, it["item_code"]),
                    )
                else:
                    await tx.execute(
                        "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                        (country_code, it["item_code"], float(int(q))),
                    )
                if int(it.get("is_building") or 0):
                    for _ in range(int(q)):
                        nid = await tx.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_buildings")
                        await tx.execute(
                            "INSERT INTO ng_buildings (id, country_code, building_code, level, built_at, active) VALUES ($1,$2,$3,1,$4,1)",
                            (int(nid["id"]), country_code, it["item_code"], now),
                        )
            await tx.execute("DELETE FROM ng_cart WHERE player_id=$1", (pid,))
        # Oil bought in shop must land in oil stock (assets), not only generic inventory line
        try:
            from modules.ng.oil_resource import add_stock, RES_OIL_ITEM
            oil_qty = 0.0
            for it in items:
                if str(it.get("item_code") or "") == RES_OIL_ITEM:
                    oil_qty += float(it.get("quantity") or 0)
            if oil_qty > 0:
                await add_stock(self.db, country_code, oil_qty)
        except Exception:
            log.exception("credit oil stock after checkout")
        await self.recalc_income(country_code)
        await self.log_activity("buy", f"خرید به مبلغ {int(total):,}", country_code, pid)
        try:
            await self.sync_cash_from_country(country_code)
        except Exception:
            log.exception("sync cash after checkout")
        label = await self.country_label(country_code)
        await self.broadcast_log("buy", f"🛒 کشور {label} یک خرید جدید انجام داد.\nمبلغ: {int(total):,}")
        try:
            if checkout_key:
                from modules.ng.purchase_service import finalize_checkout_dedup
                await finalize_checkout_dedup(
                    self.db, client_key=checkout_key, pid=pid, country_code=country_code, total=total
                )
        except Exception:
            log.exception("checkout dedup finalize")
        # Anti-nuke buy: 12h life + 24h cooldown
        try:
            for it in items:
                if it.get("item_code") == "d_nuke_shield":
                    await self.register_nuke_shield_buy(country_code)
                    break
        except Exception:
            log.exception("register nuke shield buy")
        return f"✅ خرید موفق\nمبلغ: {int(total):,}\n🧾 رسید: {checkout_key or '-'}"

    async def recalc_income(self, code: str) -> None:
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1", (code,)
        )
        income = 0.0
        expense = 0.0
        # Oil barrels: small stepped income — every 20 barrels => +10,000,000 / day
        # (not per-barrel catalog income)
        OIL_INCOME_ITEMS = {"res_oil", "oil", "oil_barrel", "res_oil_barrel"}
        # Nerf: barrels alone must not mint tens of billions
        OIL_STEP = 200
        OIL_STEP_INCOME = 250_000.0
        OIL_INCOME_CAP = 25_000_000.0
        oil_barrels = 0.0
        for r in inv:
            item_code = str(r.get("item_code") or "")
            meta = self._cat.get(item_code)
            if not meta:
                continue
            q = float(r["quantity"] or 0)
            if item_code in OIL_INCOME_ITEMS:
                oil_barrels += q
                di = 0.0
            else:
                di = float(meta.get("daily_income") or 0)
            income += di * q
            expense += float(meta.get("maintenance") or 0) * q
        # Prefer dedicated oil stock if higher (kept in sync with inventory)
        try:
            from modules.ng.oil_resource import get_stock
            stock = float(await get_stock(self.db, code) or 0)
            if stock > oil_barrels:
                oil_barrels = stock
        except Exception:
            log.exception("recalc oil stock")
        steps = int(oil_barrels) // OIL_STEP
        if steps > 0:
            oil_inc = float(steps) * OIL_STEP_INCOME
            if oil_inc > OIL_INCOME_CAP:
                oil_inc = OIL_INCOME_CAP
            income += oil_inc
        # Permanent owner cuts (mass deduct daily income)
        try:
            row_cut = await self.db.fetchrow(
                "SELECT COALESCE(income_cut,0) AS income_cut FROM ng_countries WHERE country_code=$1",
                (code,),
            )
            cut = float((row_cut or {}).get("income_cut") or 0)
        except Exception:
            cut = 0.0
        if cut > 0:
            income = max(0.0, float(income) - cut)
        await self.db.execute(
            "UPDATE ng_countries SET daily_income=$1, daily_expense=$2 WHERE country_code=$3",
            (income, expense, code),
        )

    async def list_daily_payout_targets(self) -> list[dict]:
        """Live list of countries eligible for daily income.

        Rules (always re-read from DB):
        - has a real owner_player_id
        - not destroyed
        - not UN
        - owner is not banned
        - player still linked to that country (or ownership is authoritative)
        """
        # heal owned-but-destroyed
        try:
            await self.db.execute(
                """
                UPDATE ng_countries
                SET is_destroyed=0
                WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=1
                """
            )
        except Exception:
            pass

        banned = set()
        try:
            for r in await self.db.fetch(
                "SELECT player_id FROM ng_players WHERE COALESCE(is_banned,0)=1"
            ):
                banned.add(int(r["player_id"]))
        except Exception:
            pass

        rows = await self.db.fetch(
            """
            SELECT * FROM ng_countries
            WHERE owner_player_id IS NOT NULL
              AND COALESCE(is_destroyed,0)=0
              AND country_code <> $1
            ORDER BY name_fa
            """,
            (UN_CODE,),
        )
        out = []
        for c in rows:
            try:
                oid = int(c["owner_player_id"])
            except Exception:
                continue
            if oid in banned:
                continue
            # if player has no country and ownership is stale, skip
            try:
                live = await self.resolve_country_for_player(oid, include_un_for_owner=False)
                if live and live != c["country_code"]:
                    # ownership elsewhere wins — skip this row
                    continue
                if live is None:
                    # verify still listed as owner of this code
                    chk = await self.db.fetchrow(
                        "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
                        (c["country_code"],),
                    )
                    if not chk or chk.get("owner_player_id") is None:
                        continue
                    if int(chk["owner_player_id"]) != oid:
                        continue
            except Exception:
                pass
            out.append(c)
        return out

    async def daily_payout_all(self, *, force: bool = False) -> int:
        try:
            await self.produce_oil_daily_all()
        except Exception:
            log.exception("oil daily production")
        """Pay daily income to eligible owned countries.

        force=False (scheduler): once per Tehran calendar day per country.
        force=True (owner button): always pays again, even if already paid today.
        """
        today = datetime.now(TEHRAN).date().isoformat()
        countries = await self.list_daily_payout_targets()
        n = 0
        total_paid = 0.0
        details = []
        for c in countries:
            code = c["country_code"]
            if code == UN_CODE:
                continue
            if not force:
                exists = await self.db.fetchrow(
                    "SELECT 1 AS x FROM ng_daily_payouts WHERE country_code=$1 AND payout_date=$2",
                    (code, today),
                )
                if exists:
                    continue
            try:
                ctrl = await self.control.ensure_control(code)
                base = float(ctrl.get("base_daily_income") or self.BASE_DAILY_GRANT)
                if base <= 0:
                    base = float(self.BASE_DAILY_GRANT)
                law_bonus = float(await self.control.law_income_bonus(code) or 0)
                mod = float(await self.control.income_modifier(code) or 1.0)
                if mod <= 0:
                    mod = 1.0
            except Exception:
                log.exception("daily control stats for %s", code)
                base = float(self.BASE_DAILY_GRANT)
                law_bonus = 0.0
                mod = 1.0
            try:
                await self.recalc_income(code)
            except Exception:
                log.exception("recalc_income %s", code)
            c2 = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
            if not c2 or c2.get("owner_player_id") is None:
                continue
            if int(c2.get("is_destroyed") or 0) == 1:
                continue
            net_buildings = float(c2.get("daily_income") or 0) - float(c2.get("daily_expense") or 0)
            total = (base * mod) + max(0.0, law_bonus) + max(0.0, net_buildings)
            # Legendary removed from gameplay — no income multiplier

            total = max(0.0, total)
            try:
                async with self.db.transaction() as tx:
                    if not force:
                        again = await tx.fetchrow(
                            "SELECT 1 AS x FROM ng_daily_payouts WHERE country_code=$1 AND payout_date=$2",
                            (code, today),
                        )
                        if again:
                            continue
                    # re-read treasury inside tx
                    live = await tx.fetchrow(
                        "SELECT treasury, owner_player_id, is_destroyed FROM ng_countries WHERE country_code=$1",
                        (code,),
                    )
                    if not live or live.get("owner_player_id") is None:
                        continue
                    if int(live.get("is_destroyed") or 0) == 1:
                        continue
                    new_t = float(live["treasury"] or 0) + total
                    await tx.execute(
                        "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                        (new_t, code),
                    )
                    if not force:
                        await tx.execute(
                            "INSERT INTO ng_daily_payouts (country_code, payout_date, amount) VALUES ($1,$2,$3)",
                            (code, today, total),
                        )
                    else:
                        # log force pay without blocking auto day marker; upsert amount record optional
                        try:
                            await tx.execute(
                                """
                                INSERT INTO ng_daily_payouts (country_code, payout_date, amount)
                                VALUES ($1,$2,$3)
                                ON CONFLICT DO NOTHING
                                """,
                                (code, today, total),
                            )
                        except Exception:
                            # SQLite may not have ON CONFLICT without unique — ignore marker on force
                            pass
                n += 1
                total_paid += total
                label = c2.get("name_fa") or code
                details.append(f"{label}: +{int(total):,}")
                oid = c2.get("owner_player_id")
                try:
                    if oid:
                        await self.sync_cash_from_country(code)
                except Exception:
                    log.exception("sync cash after daily %s", code)
                await self.log_activity(
                    "daily",
                    f"{'پرداخت دستی مالک' if force else 'درآمد روزانه'}: {int(total):,} (پایه {int(base):,} × {mod:.2f})",
                    code,
                    int(oid) if oid else None,
                )
                try:
                    await self.control.tick_satisfaction_events(code)
                except Exception:
                    pass
            except Exception:
                log.exception("daily payout failed for %s", code)
                continue
        if n:
            try:
                msg_lines = [
                    "💰 درآمد روزانه پرداخت شد" + (" (دستی مالک)" if force else ""),
                    f"تاریخ (تهران): {today}",
                    f"تعداد کشورها: {n}",
                    f"جمع کل: {int(total_paid):,}",
                    "",
                    *details[:15],
                ]
                if n > 15:
                    msg_lines.append(f"… و {n - 15} کشور دیگر")
                await self.broadcast_log("daily", chr(10).join(msg_lines))
            except Exception:
                log.exception("daily broadcast")
        return n


    async def market_list(self, page=0, per=8):
        rows = await self.db.fetch(
            "SELECT * FROM ng_market WHERE active=1 AND quantity>0 ORDER BY unit_price"
        )
        return rows[page * per : (page + 1) * per]

    async def market_create(self, code: str, item: str, qty: float, price: float, pid: int) -> str:
        qty = float(qty)
        price = float(price)
        if qty <= 0 or price <= 0:
            raise GameError("مقدار/قیمت نامعتبر")
        async with self.db.transaction() as tx:
            inv = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (code, item),
            )
            have = float(inv["quantity"]) if inv else 0
            if have < qty:
                raise GameError("موجودی انبار کافی نیست.")
            await tx.execute(
                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                (have - qty, code, item),
            )
            nid = await tx.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_market")
            await tx.execute(
                "INSERT INTO ng_market (id, seller_country, item_code, quantity, unit_price, active, created_at) VALUES ($1,$2,$3,$4,$5,1,$6)",
                (int(nid["id"]), code, item, qty, price, datetime.now(timezone.utc).isoformat()),
            )
        await self.log_activity("sell", f"آگهی بازار {item} × {int(qty)}", code, pid)
        return "✅ آگهی ثبت شد."

    async def market_buy(self, listing_id: int, buyer: str, pid: int) -> str:
        L0 = await self.db.fetchrow("SELECT * FROM ng_market WHERE id=$1 AND active=1", (listing_id,))
        if L0:
            try:
                blocked = await self.control.is_trade_blocked(buyer, L0["seller_country"], L0["item_code"])
                if blocked:
                    raise GameError(blocked)
            except GameError:
                raise
            except Exception:
                pass
        async with self.db.transaction() as tx:
            L = await tx.fetchrow("SELECT * FROM ng_market WHERE id=$1 AND active=1", (listing_id,))
            if not L or float(L["quantity"]) <= 0:
                raise GameError("آگهی موجود نیست.")
            if L["seller_country"] == buyer:
                raise GameError("خرید از خودتان ممکن نیست.")
            qty = float(L["quantity"])
            cost = qty * float(L["unit_price"])
            b = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (buyer,))
            s = await tx.fetchrow(
                "SELECT treasury FROM ng_countries WHERE country_code=$1", (L["seller_country"],)
            )
            if float(b["treasury"]) < cost:
                raise GameError("موجودی خزانه برای این خرید کافی نیست.")
            await tx.execute(
                "UPDATE ng_market SET active=0, quantity=0 WHERE id=$1 AND active=1 AND quantity=$2",
                (listing_id, qty),
            )
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(b["treasury"]) - cost, buyer),
            )
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(s["treasury"]) + cost, L["seller_country"]),
            )
            inv = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (buyer, L["item_code"]),
            )
            if inv:
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (float(inv["quantity"]) + qty, buyer, L["item_code"]),
                )
            else:
                await tx.execute(
                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                    (buyer, L["item_code"], qty),
                )
        await self.log_activity("buy", f"خرید بازار #{listing_id}", buyer, pid)
        return f"✅ خرید بازار انجام شد. مبلغ {int(cost):,}"

    # ---------- aid ----------
    async def aid_money(self, src: str, dst: str, amount: float, pid: int) -> str:
        amount = float(amount)
        if amount <= 0:
            raise GameError("مبلغ نامعتبر")
        if src == dst:
            raise GameError("مقصد نامعتبر")
        try:
            from modules.ng import transfer_limits as tl
            await tl.assert_can_receive_money(self.db, dst, amount)
        except ValueError as e:
            raise GameError(str(e)) from e
        async with self.db.transaction() as tx:
            a = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (src,))
            b = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (dst,))
            if not a or not b:
                raise GameError("کشور یافت نشد")
            if float(a["treasury"]) < amount:
                raise GameError("موجودی کافی نیست")
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(a["treasury"]) - amount, src),
            )
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(b["treasury"]) + amount, dst),
            )
        try:
            from modules.ng import transfer_limits as tl
            await tl.add_received_money(self.db, dst, amount)
        except Exception:
            log.exception("aid receive counter")
        await self.log_activity("aid_money", f"کمک مالی {int(amount):,} به {dst}", src, pid)
        await self.broadcast_log("aid_money", f"💰 {src} به {dst} کمک مالی کرد: {int(amount):,}")
        return "✅ کمک مالی انجام شد."

    async def aid_army(self, src: str, dst: str, item: str, qty: float, pid: int) -> str:
        qty = float(qty)
        if qty <= 0:
            raise GameError("تعداد نامعتبر")
        # whole units only for transfers
        qty = float(int(qty))
        if qty <= 0:
            raise GameError("تعداد نامعتبر")
        try:
            from modules.ng import transfer_limits as tl
            await tl.assert_can_receive_equip(self.db, dst, qty)
        except ValueError as e:
            raise GameError(str(e)) from e
        async with self.db.transaction() as tx:
            inv = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (src, item),
            )
            have = float(inv["quantity"]) if inv else 0
            if have < qty:
                raise GameError("موجودی تجهیزات کافی نیست")
            await tx.execute(
                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                (have - qty, src, item),
            )
            inv2 = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (dst, item),
            )
            if inv2:
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (float(inv2["quantity"]) + qty, dst, item),
                )
            else:
                await tx.execute(
                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                    (dst, item, qty),
                )
        try:
            from modules.ng import transfer_limits as tl
            await tl.add_received_equip(self.db, dst, qty)
        except Exception:
            log.exception("aid equip counter")
        await self.log_activity("aid_army", f"کمک نظامی {item}×{int(qty)} به {dst}", src, pid)
        await self.broadcast_log("aid_army", f"📦 {src} به {dst} کمک نظامی ارسال کرد.")
        return "✅ کمک نظامی ارسال شد."

    # ---------- peace ----------
    async def peace_request(self, a: str, b: str, hours: float, pid: int) -> str:
        raise GameError("پیمان صلح حذف شده است. از سیستم اتحاد استفاده کنید.")
        # legacy disabled
        hours = max(1.0, min(20.0, float(hours)))
        if a == b:
            raise GameError("نامعتبر")
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_peace")
        await self.db.execute(
            """
            INSERT INTO ng_peace (id, country_a, country_b, status, duration_hours, requested_by, started_at)
            VALUES ($1,$2,$3,'pending',$4,$5,$6)
            """,
            (
                int(nid["id"]),
                a,
                b,
                hours,
                a,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        return f"✅ درخواست صلح {hours:g} ساعته برای {b} ارسال شد."

    async def peace_accept(self, peace_id: int, country: str, pid: int) -> str:
        async with self.db.transaction() as tx:
            p = await tx.fetchrow("SELECT * FROM ng_peace WHERE id=$1 AND status='pending'", (peace_id,))
            if not p:
                raise GameError("درخواست یافت نشد")
            if p["country_b"] != country and p["country_a"] != country:
                raise GameError("دسترسی ندارید")
            # acceptor should be the other party
            now = datetime.now(timezone.utc)
            ends = now + timedelta(hours=float(p["duration_hours"]))
            await tx.execute(
                "UPDATE ng_peace SET status='active', started_at=$1, ends_at=$2 WHERE id=$3",
                (now.isoformat(), ends.isoformat(), peace_id),
            )
        await self.broadcast_log("peace", f"🕊 پیمان صلح بین {p['country_a']} و {p['country_b']} فعال شد.")
        return "✅ پیمان صلح فعال شد."

    async def peace_break(self, peace_id: int, country: str, pid: int) -> str:
        async with self.db.transaction() as tx:
            p = await tx.fetchrow("SELECT * FROM ng_peace WHERE id=$1 AND status='active'", (peace_id,))
            if not p:
                raise GameError("پیمان فعال یافت نشد")
            if country not in (p["country_a"], p["country_b"]):
                raise GameError("دسترسی ندارید")
            await tx.execute(
                "UPDATE ng_peace SET status='broken', broken_by=$1 WHERE id=$2",
                (country, peace_id),
            )
            until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            await tx.execute(
                "UPDATE ng_countries SET peace_penalty_until=$1 WHERE country_code=$2",
                (until, country),
            )
        await self.broadcast_log("peace", f"⚠ {country} پیمان صلح را نقض کرد.")
        return "پیمان پایان یافت. مجازات یک‌ساعته اعمال شد."

    async def at_peace(self, a: str, b: str) -> bool:
        rows = await self.db.fetch(
            "SELECT * FROM ng_peace WHERE status='active'"
        )
        now = datetime.now(timezone.utc)
        for p in rows:
            pair = {p["country_a"], p["country_b"]}
            if {a, b} != pair:
                continue
            ends = p.get("ends_at")
            if ends:
                try:
                    if now < datetime.fromisoformat(str(ends).replace("Z", "+00:00")):
                        return True
                    else:
                        await self.db.execute(
                            "UPDATE ng_peace SET status='expired' WHERE id=$1", (p["id"],)
                        )
                except Exception:
                    return True
        return False

    # ---------- war ----------
    ATTACK_COOLDOWN_SEC = 30  # normal attacks default
    NUKE_COOLDOWN_SEC = 60  # nuclear attacks default

    async def attack_cooldown_sec(self) -> int:
        """Normal attack cooldown; UN bypasses separately. Owner can override via setting."""
        try:
            await self.ensure_bot_settings_table()
            row = await self.db.fetchrow(
                "SELECT value FROM ng_bot_settings WHERE key=$1", ("attack_cooldown_sec",)
            )
            if row and str(row.get("value") or "").strip().isdigit():
                return max(0, min(3600, int(row["value"])))
        except Exception:
            pass
        return int(getattr(self, "ATTACK_COOLDOWN_SEC", 30) or 30)

    async def nuke_cooldown_sec(self) -> int:
        """Nuclear attack cooldown. Default 60 seconds."""
        try:
            await self.ensure_bot_settings_table()
            row = await self.db.fetchrow(
                "SELECT value FROM ng_bot_settings WHERE key=$1", ("nuke_cooldown_sec",)
            )
            if row and str(row.get("value") or "").strip().isdigit():
                return max(0, min(3600, int(row["value"])))
        except Exception:
            pass
        return int(getattr(self, "NUKE_COOLDOWN_SEC", 60) or 60)

    async def set_attack_cooldown_sec(self, actor: int, seconds: int) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        seconds = max(0, min(3600, int(seconds)))
        await self._write_setting_raw("attack_cooldown_sec", str(seconds))
        await self.admin_log(actor, "attack_cooldown", str(seconds))
        return f"✅ کول‌داون حمله عادی: {seconds} ثانیه. سازمان ملل بدون کول‌داون است."

    async def set_nuke_cooldown_sec(self, actor: int, seconds: int) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        seconds = max(0, min(3600, int(seconds)))
        await self._write_setting_raw("nuke_cooldown_sec", str(seconds))
        await self.admin_log(actor, "nuke_cooldown", str(seconds))
        return f"✅ کول‌داون حمله اتمی: {seconds} ثانیه."

    async def apply_standard_war_cooldowns(self, actor: int) -> str:
        """Preset: normal 30s, nuclear 60s. Does not change war open/closed or hardcore."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        await self._write_setting_raw("attack_cooldown_sec", "30")
        await self._write_setting_raw("nuke_cooldown_sec", "60")
        try:
            await self.admin_log(int(actor), "war_cooldowns", "atk=30 nuke=60")
        except Exception:
            pass
        a = await self.attack_cooldown_sec()
        n = await self.nuke_cooldown_sec()
        return (
            "✅ محدودیت حمله تنظیم شد."
            + chr(10)
            + "وضعیت جنگ و هاردکور تغییر نکرد."
            + chr(10)
            + f"⚔️ حمله عادی: {a} ثانیه"
            + chr(10)
            + f"☢️ حمله اتمی: {n} ثانیه"
            + chr(10)
            + "سازمان ملل بدون کول‌داون است."
        )

    PLAYER_FAST_ATTACK_CD_SEC = 30

    async def ensure_player_flags_table(self) -> None:
        """ng_player_flags is per-player (alliance exit, shop penalty, fast attack CD).

        Existing schema (migration 018):
          player_id PK, shop_penalty_until, last_alliance_exit_at, last_exit_alliance_id
        We only ADD fast_attack_cd column — never replace the table.
        """
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_player_flags (
                    player_id INTEGER PRIMARY KEY,
                    shop_penalty_until TEXT,
                    last_alliance_exit_at TEXT,
                    last_exit_alliance_id INTEGER,
                    fast_attack_cd INTEGER NOT NULL DEFAULT 0
                )
                """
            )
        except Exception:
            log.exception("ensure_player_flags_table create")
        # Compatible upgrade for already-existing rows/tables
        for stmt in (
            "ALTER TABLE ng_player_flags ADD COLUMN shop_penalty_until TEXT",
            "ALTER TABLE ng_player_flags ADD COLUMN last_alliance_exit_at TEXT",
            "ALTER TABLE ng_player_flags ADD COLUMN last_exit_alliance_id INTEGER",
            "ALTER TABLE ng_player_flags ADD COLUMN fast_attack_cd INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE ng_player_flags ADD COLUMN hardcore_lock INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await self.db.execute(stmt)
            except Exception:
                pass

    async def has_fast_attack_cd(self, player_id: int) -> bool:
        try:
            await self.ensure_player_flags_table()
            row = await self.db.fetchrow(
                "SELECT fast_attack_cd FROM ng_player_flags WHERE player_id=$1",
                (int(player_id),),
            )
            return int((row or {}).get("fast_attack_cd") or 0) == 1
        except Exception:
            log.exception("has_fast_attack_cd")
            return False

    async def set_fast_attack_cd(self, actor: int, target_player_id: int, enabled: bool) -> str:
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        tid = int(target_player_id)
        p = await self.db.fetchrow("SELECT player_id FROM ng_players WHERE player_id=$1", (tid,))
        if not p:
            # still allow flag even if player row missing
            log.warning("set_fast_attack_cd: player %s not in ng_players — still writing flag", tid)
        await self.ensure_player_flags_table()
        flag = 1 if enabled else 0
        # Ensure column exists (PostgreSQL)
        try:
            await self.db.execute(
                "ALTER TABLE ng_player_flags ADD COLUMN IF NOT EXISTS fast_attack_cd INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            try:
                await self.db.execute(
                    "ALTER TABLE ng_player_flags ADD COLUMN fast_attack_cd INTEGER NOT NULL DEFAULT 0"
                )
            except Exception:
                pass
        try:
            exists = await self.db.fetchrow(
                "SELECT player_id FROM ng_player_flags WHERE player_id=$1", (tid,)
            )
            if exists:
                await self.db.execute(
                    "UPDATE ng_player_flags SET fast_attack_cd=$1 WHERE player_id=$2",
                    (flag, tid),
                )
            else:
                await self.db.execute(
                    "INSERT INTO ng_player_flags (player_id, fast_attack_cd) VALUES ($1,$2)",
                    (tid, flag),
                )
        except Exception as e:
            log.exception("set_fast_attack_cd write")
            raise GameError(f"ذخیره کول‌داون ۳۰ث ناموفق: {e}") from e
        # verify
        ok = await self.has_fast_attack_cd(tid)
        if bool(ok) != bool(enabled):
            # last resort rewrite
            await self.db.execute(
                "DELETE FROM ng_player_flags WHERE player_id=$1", (tid,)
            )
            await self.db.execute(
                "INSERT INTO ng_player_flags (player_id, fast_attack_cd) VALUES ($1,$2)",
                (tid, flag),
            )
            ok = await self.has_fast_attack_cd(tid)
        if bool(ok) != bool(enabled):
            raise GameError("ذخیره انجام شد اما خواندن وضعیت ناموفق بود — دوباره تلاش کنید")
        try:
            await self.admin_log(int(actor), "fast_attack_cd", f"{tid}={'on' if enabled else 'off'}")
        except Exception:
            pass
        if enabled:
            return (
                f"✅ کول‌داون ۳۰ ثانیه‌ای برای بازیکن {tid} روشن شد و ذخیره شد."
                + chr(10)
                + "حمله عادی و اتمی این بازیکن فقط ۳۰ ثانیه صبر می‌خواهد."
            )
        return (
            f"✅ کول‌داون ۳۰ ثانیه‌ای برای بازیکن {tid} خاموش شد."
            + chr(10)
            + "از این به بعد کول‌داون عادی جهان اعمال می‌شود."
        )

    # ---------- inactivity purge (3 days) + hardcore ----------
    INACTIVE_DAYS = 3

    async def ensure_activity_table(self) -> None:
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_player_activity (
                    player_id INTEGER PRIMARY KEY,
                    last_start_at TEXT,
                    last_active_at TEXT,
                    start_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
        except Exception:
            log.exception("ensure_activity_table")
        for stmt in (
            "ALTER TABLE ng_player_activity ADD COLUMN last_active_at TEXT",
            "ALTER TABLE ng_player_activity ADD COLUMN last_start_at TEXT",
            "ALTER TABLE ng_player_activity ADD COLUMN start_count INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await self.db.execute(stmt)
            except Exception:
                pass

    async def touch_activity(self, pid: int) -> None:
        """Mark player as active now (any meaningful interaction)."""
        try:
            await self.ensure_activity_table()
            pid = int(pid)
            now = datetime.now(timezone.utc).isoformat()
            row = await self.db.fetchrow(
                "SELECT player_id FROM ng_player_activity WHERE player_id=$1", (pid,)
            )
            if row:
                await self.db.execute(
                    "UPDATE ng_player_activity SET last_active_at=$1 WHERE player_id=$2",
                    (now, pid),
                )
            else:
                await self.db.execute(
                    "INSERT INTO ng_player_activity (player_id, last_active_at, last_start_at, start_count) VALUES ($1,$2,$3,0)",
                    (pid, now, now),
                )
        except Exception:
            log.exception("touch_activity")

    async def is_hardcore_mode(self) -> bool:
        """True when hardcore is ON. Prefer world_meta, fallback ng_bot_settings."""
        try:
            try:
                await self.db.execute(
                    "ALTER TABLE world_meta ADD COLUMN hardcore_mode INTEGER NOT NULL DEFAULT 0"
                )
            except Exception:
                pass
            meta = await self.db.fetchrow("SELECT hardcore_mode FROM world_meta WHERE id=1")
            if meta is not None and meta.get("hardcore_mode") is not None:
                return int(meta.get("hardcore_mode") or 0) == 1
        except Exception:
            log.exception("is_hardcore_mode world_meta")
        try:
            await self.ensure_bot_settings_table()
            row = await self.db.fetchrow(
                "SELECT value FROM ng_bot_settings WHERE key=$1", ("hardcore_mode",)
            )
            return str((row or {}).get("value") or "0").strip().lower() in ("1", "true", "on", "yes")
        except Exception:
            log.exception("is_hardcore_mode settings")
            return False

    async def set_hardcore_mode(self, actor: int, enabled: bool) -> str:
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        enabled = bool(enabled)
        flag = 1 if enabled else 0
        # 1) world_meta (authoritative)
        try:
            await self.db.execute(
                "ALTER TABLE world_meta ADD COLUMN hardcore_mode INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            pass
        try:
            await self.db.execute(
                "UPDATE world_meta SET hardcore_mode=$1 WHERE id=1",
                (flag,),
            )
        except Exception:
            log.exception("set hardcore world_meta")
            raise GameError("ذخیره هاردکور در دیتابیس ناموفق بود")
        # 2) mirror to bot settings
        try:
            await self.ensure_bot_settings_table()
            await self._write_setting_raw("hardcore_mode", "1" if enabled else "0")
        except Exception:
            log.exception("mirror hardcore to settings")
        ok = await self.is_hardcore_mode()
        if bool(ok) != enabled:
            # force rewrite
            try:
                await self.db.execute(
                    "UPDATE world_meta SET hardcore_mode=$1 WHERE id=1",
                    (flag,),
                )
            except Exception:
                pass
            ok = await self.is_hardcore_mode()
        try:
            await self.admin_log(int(actor), "hardcore_mode", "on" if ok else "off")
        except Exception:
            pass
        if ok:
            try:
                await self.log_activity(
                    "admin",
                    "☠️ حالت هاردکور توسط مالک روشن شد — نابودی = قفل دائمی تا خاموش شدن هاردکور",
                    None,
                    int(actor),
                )
            except Exception:
                pass
            return (
                "☠️ حالت هاردکور روشن شد و ذخیره شد." + chr(10)
                + "اگر بازیکنی نابود شود تا وقتی هاردکور خاموش نشود نمی‌تواند کشور جدید بگیرد." + chr(10)
                + "فقط ریکاوری یا تنظیم کشور توسط مالک استثنا است."
            )
        # OFF → unlock everyone
        try:
            await self.ensure_player_flags_table()
            await self.db.execute(
                "UPDATE ng_player_flags SET hardcore_lock=0 WHERE COALESCE(hardcore_lock,0)=1"
            )
        except Exception:
            log.exception("clear hardcore_lock bulk")
        try:
            await self.db.execute(
                "ALTER TABLE ng_players ADD COLUMN hardcore_dead INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            pass
        try:
            await self.db.execute(
                "UPDATE ng_players SET hardcore_dead=0 WHERE COALESCE(hardcore_dead,0)=1"
            )
        except Exception:
            log.exception("clear hardcore_dead")
        try:
            await self.db.execute(
                "UPDATE ng_players SET destroy_cooldown_until=NULL WHERE destroy_cooldown_until IS NOT NULL"
            )
        except Exception:
            pass
        try:
            await self.log_activity(
                "admin",
                "✅ حالت هاردکور خاموش شد — بازیکنان می‌توانند دوباره کشور بگیرند",
                None,
                int(actor),
            )
        except Exception:
            pass
        return (
            "✅ حالت هاردکور خاموش شد و ذخیره شد." + chr(10)
            + "بازیکنان نابودشده می‌توانند دوباره کشور انتخاب کنند."
        )

    async def has_hardcore_lock(self, pid: int) -> bool:
        pid = int(pid)
        try:
            await self.ensure_player_flags_table()
            row = await self.db.fetchrow(
                "SELECT hardcore_lock FROM ng_player_flags WHERE player_id=$1",
                (pid,),
            )
            if int((row or {}).get("hardcore_lock") or 0) == 1:
                return True
        except Exception:
            log.exception("has_hardcore_lock flags")
        try:
            await self.db.execute(
                "ALTER TABLE ng_players ADD COLUMN hardcore_dead INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            pass
        try:
            row = await self.db.fetchrow(
                "SELECT hardcore_dead FROM ng_players WHERE player_id=$1",
                (pid,),
            )
            if int((row or {}).get("hardcore_dead") or 0) == 1:
                return True
        except Exception:
            log.exception("has_hardcore_lock players")
        return False

    async def set_hardcore_lock(self, pid: int, locked: bool) -> None:
        await self.ensure_player_flags_table()
        pid = int(pid)
        flag = 1 if locked else 0
        exists = await self.db.fetchrow(
            "SELECT player_id FROM ng_player_flags WHERE player_id=$1", (pid,)
        )
        try:
            if exists:
                await self.db.execute(
                    "UPDATE ng_player_flags SET hardcore_lock=$1 WHERE player_id=$2",
                    (flag, pid),
                )
            else:
                await self.db.execute(
                    "INSERT INTO ng_player_flags (player_id, hardcore_lock) VALUES ($1,$2)",
                    (pid, flag),
                )
        except Exception:
            try:
                await self.db.execute(
                    "ALTER TABLE ng_player_flags ADD COLUMN hardcore_lock INTEGER NOT NULL DEFAULT 0"
                )
                if exists:
                    await self.db.execute(
                        "UPDATE ng_player_flags SET hardcore_lock=$1 WHERE player_id=$2",
                        (flag, pid),
                    )
                else:
                    await self.db.execute(
                        "INSERT INTO ng_player_flags (player_id, hardcore_lock) VALUES ($1,$2)",
                        (pid, flag),
                    )
            except Exception:
                log.exception("set hardcore_lock flags")
        try:
            await self.db.execute(
                "ALTER TABLE ng_players ADD COLUMN hardcore_dead INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            pass
        try:
            await self.db.execute(
                "UPDATE ng_players SET hardcore_dead=$1 WHERE player_id=$2",
                (flag, pid),
            )
        except Exception:
            log.exception("set hardcore_dead players")

    async def clear_hardcore_lock(self, pid: int) -> None:
        await self.set_hardcore_lock(pid, False)

    async def assert_can_claim_country(self, pid: int) -> None:
        pid = int(pid)
        if not await self.is_hardcore_mode():
            return
        locked = await self.has_hardcore_lock(pid)
        if locked:
            raise GameError(
                "☠️ حالت هاردکور فعال است." + chr(10)
                + "کشور شما نابود شده و تا وقتی مالک هاردکور را خاموش نکند نمی‌توانید کشور جدید بگیرید."
            )




    async def lowest_active_incomes(self, limit: int = 10, days: int = 3) -> list[dict]:
        """Bottom daily_income among owned countries whose owner was active recently."""
        try:
            rows = await self.db.fetch(
                """
                SELECT c.country_code, c.name_fa, c.daily_income, c.treasury,
                       c.owner_player_id, p.username, p.display_name,
                       COALESCE(pa.last_active_at, p.last_seen_at) AS act_at
                FROM ng_countries c
                JOIN ng_players p ON p.player_id = c.owner_player_id
                LEFT JOIN ng_player_activity pa ON pa.player_id = c.owner_player_id
                WHERE c.owner_player_id IS NOT NULL
                  AND COALESCE(c.is_destroyed,0)=0
                  AND COALESCE(c.country_code,'') NOT IN ('UN','un')
                ORDER BY COALESCE(c.daily_income,0) ASC
                LIMIT 80
                """
            )
        except Exception:
            log.exception("lowest_active_incomes")
            rows = []
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(days))
        out = []
        for r in rows or []:
            act = r.get("act_at")
            ok = False
            if act:
                try:
                    if isinstance(act, datetime):
                        dt = act if act.tzinfo else act.replace(tzinfo=timezone.utc)
                    else:
                        s = str(act).replace("Z", "+00:00")
                        dt = datetime.fromisoformat(s)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                    ok = dt >= cutoff
                except Exception:
                    ok = True  # if parse fails, still consider if has owner
            if not ok:
                continue
            out.append(dict(r))
            if len(out) >= int(limit):
                break
        return out

    async def admin_mass_deduct_treasury(self, actor: int, amount: float) -> str:
        """Backward-compatible name — deducts from DAILY INCOME, not treasury."""
        return await self.admin_mass_deduct_daily_income(actor, amount)

    async def admin_mass_deduct_daily_income(self, actor: int, amount: float) -> str:
        """Cut daily income for every living owned country; floor at 0 (persistent via income_cut)."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        amount = float(amount)
        if amount <= 0:
            raise GameError("مبلغ باید بزرگ‌تر از صفر باشد.")
        # Ensure column exists
        try:
            await self.db.execute(
                "ALTER TABLE ng_countries ADD COLUMN IF NOT EXISTS income_cut DOUBLE PRECISION NOT NULL DEFAULT 0"
            )
        except Exception:
            try:
                await self.db.execute(
                    "ALTER TABLE ng_countries ADD COLUMN income_cut DOUBLE PRECISION NOT NULL DEFAULT 0"
                )
            except Exception:
                pass
        rows = await self.db.fetch(
            """
            SELECT country_code, name_fa, COALESCE(daily_income,0) AS daily_income,
                   COALESCE(income_cut,0) AS income_cut, owner_player_id
            FROM ng_countries
            WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=0
            """
        )
        ok = 0
        zeroed = 0
        for r in rows or []:
            try:
                code = r["country_code"]
                di = float(r.get("daily_income") or 0)
                cut = float(r.get("income_cut") or 0)
                # Increase permanent cut by amount; effective income floors at 0
                new_cut = cut + amount
                new_di = max(0.0, di - amount)
                if new_di <= 0:
                    zeroed += 1
                await self.db.execute(
                    "UPDATE ng_countries SET income_cut=$1, daily_income=$2 WHERE country_code=$3",
                    (new_cut, new_di, code),
                )
                ok += 1
            except Exception:
                log.exception("mass income deduct %s", r.get("country_code"))
        await self.admin_log(int(actor), "mass_income_deduct", f"amount={amount} ok={ok} zeroed={zeroed}")
        return (
            f"✅ کسر همگانی از درآمد روزانه انجام شد.\n"
            f"کسر از درآمد هر کشور: {int(amount):,}\n"
            f"کشورهای پردازش‌شده: {ok}\n"
            f"درآمدشان صفر شد: {zeroed}\n"
            f"(خزانه دست نخورده؛ این کسر بعد از محاسبه مجدد ساختمان‌ها هم اعمال می‌شود)"
        )


    async def admin_set_daily_income_all(self, actor: int, amount: float) -> str:
        """Set daily income (display + base grant) for every living owned country."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        amount = float(amount)
        if amount < 0:
            raise GameError("مبلغ نمی‌تواند منفی باشد.")
        try:
            await self.db.execute(
                "ALTER TABLE ng_countries ADD COLUMN IF NOT EXISTS income_cut DOUBLE PRECISION NOT NULL DEFAULT 0"
            )
        except Exception:
            try:
                await self.db.execute(
                    "ALTER TABLE ng_countries ADD COLUMN income_cut DOUBLE PRECISION NOT NULL DEFAULT 0"
                )
            except Exception:
                pass
        rows = await self.db.fetch(
            """
            SELECT country_code FROM ng_countries
            WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=0
            """
        )
        ok = 0
        for r in rows or []:
            code = r["country_code"]
            try:
                await self.db.execute(
                    "UPDATE ng_countries SET daily_income=$1, income_cut=0 WHERE country_code=$2",
                    (amount, code),
                )
                try:
                    await self.db.execute(
                        """
                        UPDATE ng_country_control
                        SET base_daily_income=$1, updated_at=COALESCE(updated_at, updated_at)
                        WHERE country_code=$2
                        """,
                        (amount, code),
                    )
                except Exception:
                    try:
                        await self.db.execute(
                            "UPDATE ng_country_control SET base_daily_income=$1 WHERE country_code=$2",
                            (amount, code),
                        )
                    except Exception:
                        pass
                ok += 1
            except Exception:
                log.exception("set daily income %s", code)
        await self.admin_log(int(actor), "set_daily_income_all", f"amount={amount} ok={ok}")
        return (
            f"✅ درآمد روزانه همه کشورها ست شد.\n"
            f"مقدار جدید: {int(amount):,}\n"
            f"کشورهای به‌روزشده: {ok}\n"
            f"(کسرهای قبلی income_cut صفر شد؛ درآمد پایه هم هم‌تراز شد)"
        )

    async def admin_set_all_hp_full(self, actor: int) -> str:
        """Set every living (non-destroyed) country to exactly 1000/1000 HP."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        rows = await self.db.fetch(
            """
            SELECT country_code, name_fa, is_destroyed
            FROM ng_countries
            WHERE COALESCE(is_destroyed, 0) = 0
            """
        )
        ok = 0
        for r in rows or []:
            try:
                await self.db.execute(
                    """
                    UPDATE ng_countries
                    SET hp=1000, max_hp=1000, double_hp=0
                    WHERE country_code=$1
                    """,
                    (r["country_code"],),
                )
                ok += 1
            except Exception:
                log.exception("set_all_hp %s", r.get("country_code"))
        await self.admin_log(int(actor), "set_all_hp_full", f"ok={ok}")
        return (
            f"✅ سلامت همه کشورهای زنده روی ۱۰۰۰/۱۰۰۰ تنظیم شد.\n"
            f"تعداد: {ok}"
        )

    async def admin_adjust_hp_all(self, actor: int, delta: float) -> str:
        """Mass HP change for all owned countries. + raises max_hp if needed; - floors at 0."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        delta = float(delta)
        if delta == 0:
            raise GameError("مقدار صفر نامعتبر است")
        rows = await self.db.fetch(
            """
            SELECT country_code, name_fa, owner_player_id, hp, max_hp
            FROM ng_countries
            WHERE owner_player_id IS NOT NULL AND country_code<>$1
            """,
            (UN_CODE,),
        )
        if not rows:
            raise GameError("هیچ کشور بازیکنی یافت نشد")
        ok, fail = 0, 0
        for r in rows:
            try:
                code = r["country_code"]
                hp = float(r.get("hp") or 0)
                max_hp = float(r.get("max_hp") or 1000) or 1000.0
                new_hp = hp + delta
                if new_hp < 0:
                    new_hp = 0.0
                # default world cap is 1000/1000; only admin_set_hp may exceed
                new_max = min(float(max_hp or 1000), 1000.0) or 1000.0
                if new_hp > new_max:
                    new_hp = new_max
                await self.db.execute(
                    "UPDATE ng_countries SET hp=$1, max_hp=$2 WHERE country_code=$3",
                    (new_hp, new_max, code),
                )
                ok += 1
            except Exception:
                log.exception("hp_all %s", r.get("country_code"))
                fail += 1
        sign = "+" if delta > 0 else ""
        try:
            await self.broadcast_log(
                "admin",
                f"❤️ جون همگانی: {sign}{int(delta)} برای همه | موفق: {ok}",
            )
        except Exception:
            pass
        await self.admin_log(actor, "hp_all", f"delta={delta} ok={ok} fail={fail}")
        return (
            "✅ جون همگانی اعمال شد." + chr(10)
            + f"تغییر هر کشور: {sign}{int(delta)}" + chr(10)
            + f"موفق: {ok} | ناموفق: {fail}"
        )

    async def purge_inactive_players(self, days: int | None = None) -> list[dict]:
        """Free countries of players inactive for N days. Returns list of purged rows."""
        days = int(days if days is not None else self.INACTIVE_DAYS)
        await self.ensure_activity_table()
        cutoff = datetime.now(timezone.utc) - __import__("datetime").timedelta(days=days)
        cutoff_iso = cutoff.isoformat()
        owned = await self.db.fetch(
            """
            SELECT c.country_code, c.owner_player_id, c.name_fa, c.flag,
                   p.username, p.display_name
            FROM ng_countries c
            LEFT JOIN ng_players p ON p.player_id = c.owner_player_id
            WHERE c.owner_player_id IS NOT NULL
            """
        )
        purged = []
        for row in owned or []:
            try:
                pid = int(row["owner_player_id"])
            except Exception:
                continue
            if self.is_owner(pid):
                continue
            code = str(row["country_code"] or "").upper()
            if self.is_un_country(code):
                continue
            # last activity
            act = await self.db.fetchrow(
                "SELECT last_active_at, last_start_at FROM ng_player_activity WHERE player_id=$1",
                (pid,),
            )
            last_s = None
            if act:
                last_s = act.get("last_active_at") or act.get("last_start_at")
            if not last_s:
                # fall back to claimed_at
                c2 = await self.db.fetchrow(
                    "SELECT claimed_at FROM ng_countries WHERE country_code=$1", (code,)
                )
                last_s = (c2 or {}).get("claimed_at")
            if not last_s:
                # no activity data → treat as inactive (stale occupation)
                last_dt = cutoff - __import__("datetime").timedelta(days=1)
            else:
                try:
                    last_dt = datetime.fromisoformat(str(last_s).replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    last_dt = cutoff - __import__("datetime").timedelta(days=1)
            if last_dt >= cutoff:
                continue
            # free country + soft reset player country binding (keep cash & referrals)
            try:
                # sync cash from treasury before free
                try:
                    c3 = await self.db.fetchrow(
                        "SELECT treasury FROM ng_countries WHERE country_code=$1", (code,)
                    )
                    treas = float((c3 or {}).get("treasury") or 0)
                    cur_cash = await self.get_player_cash(pid)
                    await self.set_player_cash(pid, max(cur_cash, treas))
                except Exception:
                    log.exception("inactive cash sync")
                async with self.db.transaction() as tx:
                    await tx.execute(
                        """
                        UPDATE ng_countries
                        SET owner_player_id=NULL, is_destroyed=0, claimed_at=NULL
                        WHERE country_code=$1 AND owner_player_id=$2
                        """,
                        (code, pid),
                    )
                    await tx.execute(
                        "UPDATE ng_players SET country_code=NULL, destroy_cooldown_until=NULL WHERE player_id=$1",
                        (pid,),
                    )
                    # clear inventory of freed country
                    try:
                        await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (code,))
                    except Exception:
                        pass
                name = row.get("display_name") or row.get("username") or str(pid)
                cname = row.get("name_fa") or code
                flag = row.get("flag") or ""
                msg = (
                    f"🧹 بازیکن {name} حذف شد از مالکیت کشور.\n"
                    f"دلیل: بازی نکردن به مدت {days} روز\n"
                    f"چرا؟ چون داشت کشور {flag} {cname} را اشغال می‌کرد.\n"
                    f"کشور آزاد شد."
                )
                try:
                    await self.log_activity("admin", msg, code, pid)
                except Exception:
                    log.exception("inactive group log")
                purged.append({"player_id": pid, "country": code, "name": name})
                log.info("purged inactive player %s country %s", pid, code)
            except Exception:
                log.exception("purge inactive %s", pid)
        return purged


    async def effective_attack_cooldown_sec(self, code: str | None = None, player_id: int | None = None) -> int:
        """Global cooldown, or 30s if owner enabled fast CD for that player."""
        base = await self.attack_cooldown_sec()
        pid = player_id
        if pid is None and code:
            try:
                if self.is_un_country(code):
                    return 0
                row = await self.db.fetchrow(
                    "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
                    (code,),
                )
                if row and row.get("owner_player_id"):
                    pid = int(row["owner_player_id"])
            except Exception:
                pid = None
        if pid is not None:
            try:
                if await self.has_fast_attack_cd(int(pid)):
                    return int(self.PLAYER_FAST_ATTACK_CD_SEC)
            except Exception:
                log.exception("effective_attack_cooldown_sec")
        return int(base)

    BASE_DAILY_GRANT = 300_000_000  # fixed daily grant per owned country (Tehran day)
    REF_INVITEE_REWARD = 30_000_000
    REF_REFERRER_REWARD = 30_000_000
    MAX_LOOT_RATIO = 0.08  # max 8% of defender treasury
    MAX_LOOT_ABS = 2_000_000

    async def power(self, code: str, kind: str) -> float:
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (code,)
        )
        total = 0.0
        for r in inv:
            meta = self._cat.get(r["item_code"])
            if not meta:
                continue
            cat = meta["category"]
            ps = float(meta.get("power_score") or 0) * float(r["quantity"])
            if kind == "ground" and cat in ("ground", "defense"):
                total += ps
            elif kind == "ground" and cat == "missile" and r["item_code"] in ("m_cruise", "m_ballistic", "m_agm"):
                total += ps * 0.8
            elif kind == "air" and cat == "air":
                total += ps
            elif kind == "air" and cat == "missile" and r["item_code"] in ("m_aam", "m_agm"):
                total += ps * 0.7
            elif kind == "sea" and cat == "sea":
                total += ps
            elif kind == "sea" and cat == "missile" and r["item_code"] == "m_antiship":
                total += ps
            elif kind == "defense" and cat in ("defense",):
                total += ps
            elif kind == "defense" and cat == "missile" and r["item_code"] in ("m_sam_patriot", "m_sam_s400"):
                total += ps
        return total


    # ---- air defense & cyber ----
    DEFENSE_COVER_CAP = 0.65  # never 100%
    CYBER_DEF_DISABLE_RATIO = 0.30  # 30% of defense offline
    CYBER_DEF_DURATION_SEC = 120
    CYBER_HACK_COOLDOWN_SEC = 180  # per attacker country

    async def defense_power(self, code: str) -> float:
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (code,)
        )
        total = 0.0
        for r in inv:
            code_i = r["item_code"]
            meta = self._cat.get(code_i) or eq.meta(code_i)
            if not meta:
                continue
            cat = str(meta.get("category") or "")
            q = float(r["quantity"])
            if q <= 0:
                continue
            if cat == "defense" or str(code_i).startswith("m_sam") or str(code_i).startswith("d_"):
                total += eq.defense_power_for_unit(code_i, q)
        return total

    async def list_defense_systems(self, code: str) -> list[dict]:
        """Active defense units with names and quantities for combat reports."""
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (code,)
        )
        out = []
        for r in inv:
            code_i = r["item_code"]
            meta = self._cat.get(code_i) or eq.meta(code_i) or {}
            cat = str(meta.get("category") or "")
            if cat == "defense" or str(code_i).startswith("m_sam") or str(code_i).startswith("d_"):
                out.append({
                    "item_code": code_i,
                    "name": meta.get("name_fa") or code_i,
                    "qty": float(r["quantity"]),
                    "defense": float(meta.get("defense") or eq.defense_of(code_i) or 0),
                })
        out.sort(key=lambda x: -x["defense"])
        return out

    async def active_cyber_disable_ratio(self, code: str) -> float:
        """Return fraction of defense currently disabled (0..1)."""
        now = datetime.now(timezone.utc)
        rows = await self.db.fetch(
            "SELECT * FROM ng_cyber_effects WHERE target_country=$1 AND effect_type='def_disable'",
            (code,),
        )
        best = 0.0
        for r in rows:
            try:
                ends = datetime.fromisoformat(str(r["ends_at"]).replace("Z", "+00:00"))
                if ends.tzinfo is None:
                    ends = ends.replace(tzinfo=timezone.utc)
                if ends > now:
                    best = max(best, float(r.get("strength") or self.CYBER_DEF_DISABLE_RATIO))
            except Exception:
                continue
        return min(0.9, best)

    async def defense_coverage(self, code: str, attack_kind: str) -> tuple[float, dict]:
        """Return (intercept_ratio 0..cap, meta for report). Defense must matter when present."""
        systems = await self.list_defense_systems(code)
        raw = sum(float(s["defense"]) * float(s["qty"]) for s in systems)
        # meaningful curve: a few systems already intercept noticeably
        base = raw / (raw + 55.0) * 0.88 if raw > 0 else 0.0
        base = min(self.DEFENSE_COVER_CAP, max(0.0, base))
        kind_factor = {
            "air": 1.08,
            "ground": 0.85,
            "sea": 0.75,
            "nuclear": 0.72,
            "missile": 1.12,
        }.get(attack_kind, 0.8)
        disable = await self.active_cyber_disable_ratio(code)
        bonus = 0.0
        try:
            if attack_kind in ("air", "missile", "nuke", "nuclear"):
                bonus += await self.control.defense_air_bonus(code)
            if attack_kind in ("sea", "naval"):
                bonus += await self.control.defense_sea_bonus(code)
        except Exception:
            pass
        effective = base * kind_factor * (1.0 - disable) + bonus
        effective = min(self.DEFENSE_COVER_CAP, max(0.0, effective))
        return effective, {
            "defense_power": raw,
            "base_cover": base,
            "kind_factor": kind_factor,
            "cyber_disable": disable,
            "intercept": effective,
            "systems": systems,
        }

    async def _is_staff_country(self, code: str) -> bool:
        """True if country is owned by active staff with staff_setup."""
        try:
            row = await self.db.fetchrow(
                """
                SELECT c.owner_player_id, s.active, s.staff_setup
                FROM ng_countries c
                LEFT JOIN ng_staff s ON s.player_id = c.owner_player_id
                WHERE c.country_code=$1
                """,
                (code,),
            )
            if not row:
                return False
            return bool(row.get("owner_player_id")) and int(row.get("active") or 0) == 1 and int(row.get("staff_setup") or 0) == 1
        except Exception:
            return False

    async def _consume_item(self, code: str, item: str, qty: float = 1.0) -> None:
        # Staff accounts do not consume operational items
        try:
            if await self._is_staff_country(code):
                return
        except Exception:
            pass
        row = await self.db.fetchrow(
            "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
            (code, item),
        )
        if not row or float(row["quantity"]) < qty:
            meta = self._cat.get(item) or {}
            name = meta.get("name_fa") or item
            raise GameError(f"«{name}» در انبار ندارید. از فروشگاه > هک و امنیت بخرید.")
        left = float(row["quantity"]) - qty
        if left <= 0:
            await self.db.execute(
                "DELETE FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (code, item),
            )
        else:
            await self.db.execute(
                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                (left, code, item),
            )

    async def hack_defense(self, attacker: str, target: str, pid: int) -> str:
        await self.ensure_cyber_tables()
        if attacker == target:
            raise GameError("هدف نامعتبر است")
        if target == UN_CODE:
            raise GameError("هدف مجاز نیست")
        a = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
            (attacker, pid),
        )
        if not a:
            raise GameError("کشور شما یافت نشد")
        t = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (target,))
        if not t or int(t.get("is_destroyed") or 0):
            raise GameError("هدف معتبر نیست")
        # cooldown: no overlapping active effect from same source, and global cooldown
        now = datetime.now(timezone.utc)
        active = await self.db.fetch(
            "SELECT * FROM ng_cyber_effects WHERE source_country=$1 AND effect_type='def_disable'",
            (attacker,),
        )
        for r in active:
            try:
                ends = datetime.fromisoformat(str(r["ends_at"]).replace("Z", "+00:00"))
                if ends.tzinfo is None:
                    ends = ends.replace(tzinfo=timezone.utc)
                if ends > now:
                    raise GameError("هنوز یک عملیات هکر پدافند فعال دارید. صبر کنید تا تمام شود.")
                starts = datetime.fromisoformat(str(r["starts_at"]).replace("Z", "+00:00"))
                if starts.tzinfo is None:
                    starts = starts.replace(tzinfo=timezone.utc)
                if (now - starts).total_seconds() < self.CYBER_HACK_COOLDOWN_SEC:
                    left = int(self.CYBER_HACK_COOLDOWN_SEC - (now - starts).total_seconds())
                    raise GameError(f"محدودیت استفاده از هکر پدافند: {left} ثانیه.")
            except GameError:
                raise
            except Exception:
                pass
        # internet off on target → near-zero success
        chance = 1.0
        try:
            chance = await self.control.cyber_defense_bonus(target)
        except Exception:
            pass
        import random as _rnd
        if _rnd.random() > chance:
            await self._consume_item(attacker, "cyber_hack_def", 1)
            return "❌ عملیات سایبری تقریباً شکست خورد (اینترنت هدف قطع است یا پدافند سایبری قوی است). آیتم مصرف شد."
        await self._consume_item(attacker, "cyber_hack_def", 1)
        ends = now + timedelta(seconds=self.CYBER_DEF_DURATION_SEC)
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_cyber_effects")
        await self.db.execute(
            """
            INSERT INTO ng_cyber_effects
            (id, target_country, effect_type, source_country, actor_id, strength, starts_at, ends_at, created_at)
            VALUES ($1,$2,'def_disable',$3,$4,$5,$6,$7,$6)
            """,
            (
                int(nid["id"]), target, attacker, pid, self.CYBER_DEF_DISABLE_RATIO,
                now.isoformat(), ends.isoformat(),
            ),
        )
        tname = await self.country_label(target)
        msg = (
            f"🛡 عملیات هکر پدافند موفق بود.\n"
            f"هدف: {tname}\n"
            f"اثر: ۳۰٪ ظرفیت پدافند هدف به مدت ۲ دقیقه مختل شد.\n"
            f"پایان اثر: {ends.astimezone(TEHRAN).strftime('%H:%M:%S')} (تهران)\n"
            f"۱ عدد «هکر پدافند» مصرف شد."
        )
        await self.log_activity("cyber", f"هکر پدافند روی {tname}", attacker, pid)
        await self.broadcast_log("admin", f"💻 اختلال پدافند موقت روی {tname}")
        return msg

    async def hack_assets(self, attacker: str, target: str, pid: int) -> str:
        await self.ensure_cyber_tables()
        if attacker == target:
            raise GameError("هدف نامعتبر است")
        if target == UN_CODE:
            raise GameError("هدف مجاز نیست")
        a = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
            (attacker, pid),
        )
        if not a:
            raise GameError("کشور شما یافت نشد")
        t = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (target,))
        if not t or int(t.get("is_destroyed") or 0):
            raise GameError("هدف معتبر نیست")
        await self._consume_item(attacker, "cyber_hack_asset", 1)
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0 ORDER BY item_code",
            (target,),
        )
        mil = 0
        eco = []
        lines = []
        for r in inv:
            meta = self._cat.get(r["item_code"], {})
            name = meta.get("name_fa", r["item_code"])
            q = float(r["quantity"])
            cat = meta.get("category", "")
            if cat in ("ground", "air", "sea", "missile", "defense"):
                mil += q
                lines.append(f"• {name}: {int(q)}")
            elif cat in ("mine", "infra", "nuclear", "specialist") or meta.get("is_building"):
                eco.append(f"• {name}: {int(q)}")
        tname = await self.country_label(target)
        text = (
            f"💰 گزارش هکر دارایی — {tname}\n\n"
            f"خزانه: {int(float(t['treasury'])):,} {t.get('currency_name_fa') or ''}\n"
            f"سلامت: {int(float(t['hp']))}/{int(float(t['max_hp']))}\n"
            f"NPT: {'عضو' if int(t.get('npt_member') or 0) else 'غیرعضو'}\n"
            f"درآمد روزانه ثبت‌شده: {int(float(t.get('daily_income') or 0)):,}\n"
            f"هزینه روزانه ثبت‌شده: {int(float(t.get('daily_expense') or 0)):,}\n\n"
            f"تعداد کل واحدهای نظامی در انبار: {int(mil)}\n"
        )
        if lines:
            text += "تجهیزات نظامی:\n" + "\n".join(lines[:25])
            if len(lines) > 25:
                text += f"\n… و {len(lines)-25} مورد دیگر"
        if eco:
            text += "\n\nدارایی‌های اقتصادی:\n" + "\n".join(eco[:15])
        text += "\n\n۱ عدد «هکر دارایی» مصرف شد. هیچ تغییری در دارایی هدف اعمال نشد."
        await self.log_activity("cyber", f"هکر دارایی روی {tname}", attacker, pid)
        return text

    async def cyber_status_text(self, code: str) -> str:
        """Defense in inventory is always auto-active — no manual toggle."""
        dis = await self.active_cyber_disable_ratio(code)
        cov_air, meta_air = await self.defense_coverage(code, "air")
        cov_g, _ = await self.defense_coverage(code, "ground")
        cov_s, _ = await self.defense_coverage(code, "sea")
        systems = await self.list_defense_systems(code)
        lines = [
            "🛡 وضعیت پدافند",
            "",
            "✅ هر پدافندی که در انبار باشد خودکار فعال است.",
            "نیازی به روشن/فعال‌کردن دستی نیست.",
            "",
            f"قدرت پدافند: {meta_air['defense_power']:.0f}",
            f"پوشش هوایی: {cov_air*100:.0f}٪",
            f"پوشش زمینی: {cov_g*100:.0f}٪",
            f"پوشش دریایی: {cov_s*100:.0f}٪",
            f"(سقف پوشش: {self.DEFENSE_COVER_CAP*100:.0f}٪)",
            "",
            "سامانه‌های فعال از انبار:",
        ]
        if systems:
            for s in systems[:15]:
                lines.append(
                    f"• {s['name']} × {int(s['qty'])} — قدرت {int(s['defense'])} — وضعیت: فعال ✅"
                )
        else:
            lines.append("• پدافندی در انبار نیست. از فروشگاه بخرید تا خودکار فعال شود.")
        if dis > 0:
            lines.append("")
            lines.append(f"⚠ اختلال سایبری فعال: {dis*100:.0f}٪ ظرفیت موقتاً از کار افتاده")
            rows = await self.db.fetch(
                "SELECT * FROM ng_cyber_effects WHERE target_country=$1 AND effect_type='def_disable' ORDER BY ends_at DESC",
                (code,),
            )
            now = datetime.now(timezone.utc)
            for r in rows[:3]:
                try:
                    ends = datetime.fromisoformat(str(r["ends_at"]).replace("Z", "+00:00"))
                    if ends.tzinfo is None:
                        ends = ends.replace(tzinfo=timezone.utc)
                    if ends > now:
                        left = int((ends - now).total_seconds())
                        lines.append(f"زمان باقی‌مانده اختلال: {left} ثانیه")
                except Exception:
                    pass
        else:
            lines.append("")
            lines.append("اختلال سایبری فعال نیست.")
        return chr(10).join(lines)

    async def available_force(self, code: str, kind: str) -> tuple[float, list]:
        """Return (total attack power, units) using independent item damage stats."""
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (code,)
        )
        units = []
        total = 0.0
        for r in inv:
            code_i = r["item_code"]
            meta = self._cat.get(code_i) or eq.meta(code_i)
            if not meta:
                continue
            cat = meta.get("category")
            q = float(r["quantity"])
            if q <= 0:
                continue
            ctype = eq.consumption_type(code_i)
            if ctype in ("passive", "building"):
                continue
            if cat == "missile":
                if not eq.missile_matches_kind(code_i, kind):
                    continue
            elif kind == "ground" and cat not in ("ground",):
                continue
            elif kind in ("air", "sea") and cat != kind:
                continue
            elif kind == "defense" and cat not in ("defense", "missile"):
                continue
            dmg = eq.damage_of(code_i)
            if dmg <= 0 and kind != "defense":
                continue
            power = eq.attack_power_for_unit(code_i, q)
            total += power
            units.append({
                "item_code": code_i,
                "quantity": q,
                "power": dmg,
                "consumption_type": ctype,
                "name_fa": meta.get("name_fa") or code_i,
            })
        return total, units

    async def can_attack(self, code: str, kind: str | None = None) -> tuple[bool, str]:
        if self.is_un_country(code):
            return True, ""
        # Anonymous hacker: no attack cooldown / legendary block; still need equipment
        is_hack = False  # ANON is normal country
        # Legendary locks removed
        kinds = [kind] if kind else ["ground", "air", "sea"]
        any_power = 0.0
        for k in kinds:
            pwr, _ = await self.available_force(code, k)
            any_power += pwr
        if is_hack:
            return True, ""
        if any_power <= 0:
            return False, "نیروی نظامی قابل‌استفاده ندارید. ابتدا از فروشگاه هکر/عادی تجهیز بخرید."
        if await self.is_test_active_for_country(code):
            return True, ""
        ws = await self.db.fetchrow("SELECT * FROM ng_war_state WHERE country_code=$1", (code,) )
        if ws and ws.get("last_attack_at"):
            try:
                last = datetime.fromisoformat(str(ws["last_attack_at"]).replace("Z", "+00:00"))
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - last).total_seconds()
                need = await self.effective_attack_cooldown_sec(code)
                if elapsed < need:
                    return False, f"محدودیت حمله: {int(need - elapsed)} ثانیه باقی مانده."
            except Exception:
                pass
        return True, ""


    async def _sp_run(self, tx, name: str, fn) -> bool:
        """Run fn under SAVEPOINT so a failed optional SQL does not abort the whole TX (PostgreSQL)."""
        sp = "sp_" + "".join(ch if ch.isalnum() else "_" for ch in str(name))[:48]
        try:
            await tx.execute(f"SAVEPOINT {sp}")
        except Exception:
            try:
                await fn()
                return True
            except Exception:
                log.exception("sp_run(no-sp) %s", name)
                return False
        try:
            await fn()
            try:
                await tx.execute(f"RELEASE SAVEPOINT {sp}")
            except Exception:
                pass
            return True
        except Exception:
            log.exception("sp_run %s", name)
            try:
                await tx.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            except Exception:
                log.exception("rollback savepoint %s", name)
                raise
            return False

    async def _tx_log_activity(self, tx, kind, summary, country=None, player_id=None):
        async def _do():
            nid = await tx.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_activity")
            await tx.execute(
                "INSERT INTO ng_activity (id, kind, country_code, player_id, summary, created_at, meta_json) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                (
                    int(nid["id"]),
                    kind,
                    country,
                    player_id,
                    str(summary or "")[:500],
                    datetime.now(timezone.utc).isoformat(),
                    "{}",
                ),
            )
        await self._sp_run(tx, "log_act", _do)

    async def attack(self, attacker: str, defender: str, kind: str, percent: float, pid: int) -> str:
        # Anti double-tap / multi-touch: one attack per player every 2.5s
        import time as _time
        pid = int(pid)
        now = _time.monotonic()
        last = float(self._attack_locks.get(pid) or 0)
        if now - last < 2.5:
            raise GameError("⏳ لطفاً بین حمله‌ها کمی صبر کنید.")
        self._attack_locks[pid] = now
        un_atk = self.is_un_force(attacker, pid)
        hack_atk = self.is_hacker_force(attacker, pid)
        free_atk = un_atk or hack_atk
        meta = await self.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
        if not free_atk and meta and int(meta.get("war_enabled") or 0) != 1:
            raise GameError("جنگ توسط سازمان ملل بسته شده است.")
        if not free_atk and await self.at_peace(attacker, defender):
            raise GameError("پیمان صلح فعال است؛ حمله ممکن نیست.")
        if not free_atk:
            try:
                ma = await self.alliances.member_of(attacker)
                md = await self.alliances.member_of(defender)
                if ma and md and int(ma.get("alliance_id") or 0) == int(md.get("alliance_id") or 0):
                    raise GameError("⚠️ شما با این کشور هم‌پیمان هستید و نمی‌توانید به آن حمله کنید.")
            except GameError:
                raise
            except Exception:
                log.exception("alliance attack check")
        # Legendary system disabled (Phase 1): effects no longer applied
        # Data tables retained for safety; gameplay ignores legendary locks/immunity.

        if attacker == defender:
            raise GameError("نامعتبر")
        if kind not in ("ground", "air", "sea"):
            raise GameError("نوع درگیری نامعتبر است.")
        percent = max(10, min(100, float(percent)))
        test_atk = await self.is_test_active_for_country(attacker) or free_atk
        cover = 0.0
        intercepted = 0.0

        async with self.db.transaction() as tx:
            a = await tx.fetchrow(
                "SELECT * FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (attacker, pid),
            )
            d = await tx.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (defender,))
            if not a or not d or int(d.get("is_destroyed") or 0):
                raise GameError("هدف یا مالکیت معتبر نیست.")
            if d.get("owner_player_id") is None:
                raise GameError("کشور هدف بدون بازیکن است.")

            # cooldown inside transaction
            ws = await tx.fetchrow("SELECT * FROM ng_war_state WHERE country_code=$1", (attacker,))
            now = datetime.now(timezone.utc)
            if ws and ws.get("last_attack_at") and not test_atk and not free_atk:
                try:
                    last = datetime.fromisoformat(str(ws["last_attack_at"]).replace("Z", "+00:00"))
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    elapsed = (now - last).total_seconds()
                    need_cd = await self.effective_attack_cooldown_sec(attacker)
                    if elapsed < need_cd:
                        left = int(need_cd - elapsed)
                        raise GameError(f"محدودیت حمله: {left} ثانیه باقی مانده است.")
                except GameError:
                    raise
                except Exception:
                    pass

            # forces from inventory (locked by transaction) — independent stats
            inv = await tx.fetch(
                "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (attacker,)
            )
            units = []  # (code, qty, engage_qty)
            total_power = 0.0
            for r in inv:
                ic = r["item_code"]
                meta_i = self._cat.get(ic) or eq.meta(ic)
                if not meta_i:
                    continue
                cat = meta_i.get("category")
                q = float(r["quantity"])
                if q <= 0:
                    continue
                ctype = eq.consumption_type(ic)
                if ctype in ("passive", "building"):
                    continue
                if cat == "specialist":
                    units.append((ic, q, min(1.0, q), "specialist"))
                    continue
                if cat == "missile":
                    if not eq.missile_matches_kind(ic, kind):
                        continue
                elif kind == "ground" and cat != "ground":
                    continue
                elif kind in ("air", "sea") and cat != kind:
                    continue
                elif cat not in ("ground", "air", "sea", "missile"):
                    continue
                dmg = eq.damage_of(ic)
                if dmg <= 0:
                    continue
                eng = eq.engage_quantity(q, percent, item_code=ic)
                if eng <= 0:
                    continue
                if eng > q:
                    eng = q
                power = eq.attack_power_for_unit(ic, eng)
                total_power += power
                units.append((ic, q, eng, ctype))

            combat_units = [u for u in units if u[3] != "specialist"]
            if (not combat_units or total_power <= 0) and (un_atk or hack_atk):
                # سازمان ملل / آنانیموس بدون موجودی هم می‌توانند فشار پایه وارد کنند
                total_power = 5000.0 * (percent / 100.0)
                combat_units = []  # no inventory consumption
            if not combat_units and not un_atk and not hack_atk:
                raise GameError("نیروی نظامی قابل‌استفاده برای این نوع حمله ندارید.")
            if total_power <= 0 and not un_atk and not hack_atk:
                raise GameError("نیروی نظامی قابل‌استفاده برای این نوع حمله ندارید.")

            engaged_power = total_power
            # Pre-check stock before applying
            for ic, q, eng, ctype in combat_units:
                if eng > q + 1e-9:
                    raise GameError(f"موجودی {ic} کافی نیست.")

            # Specialist boost (optional one charge)
            specialist_used = []
            logistics_bonus = False
            for ic, q, eng, ctype in units:
                if ctype != "specialist":
                    continue
                if q < 1:
                    continue
                # auto-use at most one specialist charge if available
                meta_i = self._cat.get(ic) or {}
                name = meta_i.get("name_fa") or ic
                # consume 1 charge
                new_q = max(0.0, q - 1.0)
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (new_q, attacker, ic),
                )
                specialist_used.append(name)
                if ic == "sp_logistics":
                    logistics_bonus = True
                if ic == "sp_air" and kind == "air":
                    engaged_power *= 1.15
                if ic == "sp_naval" and kind == "sea":
                    engaged_power *= 1.15
                if ic == "sp_intel":
                    engaged_power *= 1.08
                break  # one specialist type per attack

            # Tentative victory for attrition rates (refined after dp)
            # First compute defender power
            dp_units = await tx.fetch(
                "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (defender,)
            )
            dp = 0.0
            for r in dp_units:
                ic = r["item_code"]
                meta_i = self._cat.get(ic) or eq.meta(ic)
                if not meta_i:
                    continue
                cat = meta_i.get("category")
                q = float(r["quantity"])
                if cat in ("defense",) or (cat == "missile" and ic.startswith("m_sam")):
                    dp += eq.defense_power_for_unit(ic, q)
                elif cat == kind:
                    dp += eq.defense_power_for_unit(ic, q) * 0.5 + eq.damage_of(ic) * q * 0.15

            ap = engaged_power
            if ap <= 0:
                raise GameError("نیروی اعزامی صفر است.")
            victory_guess = ap >= dp * 0.85

            # Consume attacker equipment according to type
            consumption_log = []
            for ic, q, eng, ctype in combat_units:
                loss = eq.consume_amount(
                    ic, eng, victory=victory_guess, specialist_bonus_logistics=logistics_bonus
                )
                if loss <= 0:
                    continue
                if loss > q:
                    loss = q
                new_q = max(0.0, q - loss)
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (new_q, attacker, ic),
                )
                nm = (self._cat.get(ic) or {}).get("name_fa") or ic
                consumption_log.append(f"{nm}: −{loss:.2f} (باقی {new_q:.2f})")

            # Defender expendable SAM may intercept and consume some
            for r in dp_units:
                ic = r["item_code"]
                if eq.consumption_type(ic) != "expendable":
                    continue
                if not str(ic).startswith("m_sam"):
                    continue
                q = float(r["quantity"])
                if q < 1:
                    continue
                use = min(q, max(1.0, q * 0.1))
                new_q = max(0.0, q - use)
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (new_q, defender, ic),
                )
                break

            raw = (ap - dp * 0.55) * 0.35 + 15
            # percent intensity must matter, but avoid instant wipe
            intensity = max(0.10, min(1.0, float(percent) / 100.0))
            raw = raw * (0.45 + 0.55 * intensity)
            damage = max(5.0, min(160.0, raw))
            cover, def_meta = await self.defense_coverage(defender, kind)
            raw_damage = float(damage)
            intercepted = raw_damage * cover
            damage = max(3.0, raw_damage - intercepted)
            # Anonymous hacker defensive edge: 50% incoming combat damage
            victory = ap >= dp * 0.85
            atk_label = await self.country_name_only(attacker)
            def_label = await self.country_name_only(defender)
            result = f"پیروزی {atk_label}" if victory else f"برتری دفاعی {def_label}"
            self._last_combat_log = {
                "consumption": consumption_log,
                "specialists": specialist_used,
                "ap": ap,
                "dp": dp,
                "raw_damage": raw_damage,
                "intercepted": intercepted,
                "final_damage": damage,
                "cover": cover,
                "percent": percent,
                "kind": kind,
                "systems": def_meta.get("systems") or [],
                "victory": victory,
            }

            max_hp_d = float(d.get("max_hp") or 1000) or 1000.0
            new_hp = max(0.0, float(d["hp"]) - damage)
            if _is_lethal_hp(new_hp, max_hp_d):
                new_hp = 0.0
            await tx.execute(
                "UPDATE ng_countries SET hp=$1 WHERE country_code=$2", (new_hp, defender)
            )

            # Peak snapshot BEFORE treasury/inventory loot (for 6h full recovery)
            if new_hp <= 0 and d.get("owner_player_id"):
                async def _snap():
                    await self._capture_destroy_snapshot(
                        tx,
                        int(d["owner_player_id"]),
                        defender,
                        treasury_override=float(d.get("treasury") or 0),
                        max_hp_override=float(d.get("max_hp") or 1000),
                        clear_assets=False,
                    )
                await self._sp_run(tx, "preloot_snap", _snap)

            # economic toll on attacker
            toll = min(float(a["treasury"]) * 0.003, 150_000)
            if not test_atk:
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (max(0.0, float(a["treasury"]) - toll), attacker),
                )
                a_treas = max(0.0, float(a["treasury"]) - toll)
            else:
                a_treas = float(a["treasury"])

            loot = 0.0
            # real loot from defender treasury proportional to HP damage dealt
            d_treas = float(d["treasury"])
            max_hp = max(float(d["max_hp"]), 1.0)
            hp_ratio = min(1.0, damage / max_hp)
            # base share of treasury from damage; victory doubles
            share = hp_ratio * (0.18 if victory else 0.07)
            share = min(getattr(self, "MAX_LOOT_RATIO", 0.25), share)
            loot = d_treas * share
            loot = min(loot, float(getattr(self, "MAX_LOOT_ABS", 50_000_000)), d_treas * 0.45)
            loot = max(0.0, loot)
            if loot >= 1:
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (d_treas - loot, defender),
                )
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (a_treas + loot, attacker),
                )
                a_treas = a_treas + loot
                await self._tx_log_activity(
                    tx, "economy",
                    f"غنیمت جنگی {int(loot):,} از {await self.country_name_only(defender)}",
                    attacker, pid,
                )

            # set cooldown
            seq = int((ws or {}).get("attack_seq") or 0) + 1
            try:
                if ws:
                    await tx.execute(
                        "UPDATE ng_war_state SET last_attack_at=$1, attack_seq=$2 WHERE country_code=$3",
                        (now.isoformat(), seq, attacker),
                    )
                else:
                    await tx.execute(
                        "INSERT INTO ng_war_state (country_code, last_attack_at, attack_seq) VALUES ($1,$2,$3)",
                        (attacker, now.isoformat(), seq),
                    )
            except Exception:
                # concurrent insert: fall back to update
                await tx.execute(
                    "UPDATE ng_war_state SET last_attack_at=$1, attack_seq=$2 WHERE country_code=$3",
                    (now.isoformat(), seq, attacker),
                )

            destroyed = _is_lethal_hp(new_hp, max_hp_d)
            if destroyed:
                new_hp = 0.0
                try:
                    inv_d = await tx.fetch(
                        "SELECT * FROM ng_inventory WHERE country_code=$1", (defender,)
                    )
                    d_row = await tx.fetchrow(
                        "SELECT treasury, owner_player_id FROM ng_countries WHERE country_code=$1",
                        (defender,),
                    )
                    half_money = float((d_row or {}).get("treasury") or 0) * 0.5
                    a_now = await tx.fetchrow(
                        "SELECT treasury FROM ng_countries WHERE country_code=$1", (attacker,)
                    )
                    a_treas_now = float((a_now or {}).get("treasury") or 0)
                    for r in inv_d:
                        half = float(r["quantity"]) * 0.5
                        if half <= 0:
                            continue
                        try:
                            await tx.execute(
                                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                                (float(r["quantity"]) - half, defender, r["item_code"]),
                            )
                            inv2 = await tx.fetchrow(
                                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                                (attacker, r["item_code"]),
                            )
                            if inv2:
                                await tx.execute(
                                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                                    (float(inv2["quantity"]) + half, attacker, r["item_code"]),
                                )
                            else:
                                await tx.execute(
                                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                                    (attacker, r["item_code"], half),
                                )
                        except Exception:
                            log.exception("loot item on destroy")
                    await self._apply_defeat_in_tx(
                        tx,
                        attacker=attacker,
                        defender=defender,
                        now=now,
                        half_money=half_money,
                        a_treas=a_treas_now,
                    )
                except Exception:
                    log.exception("destroy block")
                    try:
                        await self._apply_defeat_in_tx(
                            tx, attacker=attacker, defender=defender, now=now, half_money=0, a_treas=0
                        )
                    except Exception:
                        log.exception("destroy fallback")


        atk_name = await self.country_label(attacker)
        def_name = await self.country_label(defender)
        clog = getattr(self, "_last_combat_log", {}) or {}
        cons_lines = list(clog.get("consumption") or [])
        sp_lines = list(clog.get("specialists") or [])
        kind_fa = {"ground": "زمینی", "air": "هوایی", "sea": "دریایی"}.get(
            str(clog.get("kind") or kind), str(clog.get("kind") or kind)
        )
        pct = int(float(clog.get("percent") or percent or 0))
        try:
            raw_d = float(clog.get("raw_damage") if clog.get("raw_damage") is not None else (float(damage) + float(intercepted)))
        except Exception:
            raw_d = float(damage or 0)
        try:
            inter = float(clog.get("intercepted") if clog.get("intercepted") is not None else intercepted)
        except Exception:
            inter = 0.0
        try:
            final_d = float(clog.get("final_damage") if clog.get("final_damage") is not None else damage)
        except Exception:
            final_d = float(damage or 0)
        try:
            cover_p = float(clog.get("cover") if clog.get("cover") is not None else cover) * 100.0
        except Exception:
            cover_p = 0.0
        systems = list(clog.get("systems") or [])
        # sort by qty desc, keep short list so log is not truncated by chat limits
        try:
            systems = sorted(systems, key=lambda s: -float(s.get("qty") or 0))
        except Exception:
            pass
        sys_lines = []
        for s in systems[:6]:
            nm = s.get("name") or s.get("code") or "پدافند"
            sys_lines.append(
                f"• {nm}: {int(float(s.get('qty') or 0))} واحد (قدرت {int(float(s.get('defense') or 0))})"
            )
        if not sys_lines:
            sys_lines = ["• پدافندی در انبار مدافع نیست"]
        try:
            max_hp_show = int(float((d or {}).get("max_hp") or 1000))
        except Exception:
            max_hp_show = 1000
        try:
            hp_show = int(max(0, float(new_hp)))
        except Exception:
            hp_show = 0
        try:
            loot_show = int(float(loot or 0))
        except Exception:
            loot_show = 0

        # New standard log format (always include HP + loot + consumption footer)
        head = [
            "⚔️ گزارش درگیری",
            "",
            f"مهاجم: {atk_name}",
            f"مدافع: {def_name}",
            f"نوع حمله: {kind_fa}",
            f"شدت حمله: {pct}٪",
            f"نتیجه: {result}",
            "",
            f"💥 خسارت اولیه: {int(raw_d)}",
            f"🛡 رهگیری پدافند: {int(inter)} ({cover_p:.0f}٪ پوشش)",
            f"✅ خسارت نهایی واردشده: {int(final_d)}",
            f"❌ خسارت گرفته‌نشده (رهگیری‌شده): {int(inter)}",
            "",
            "پدافندهای مدافع:",
            *sys_lines,
            "",
            f"❤️ سلامت نهایی مدافع: {hp_show}/{max_hp_show}",
            f"💰 غنیمت نقدی: {loot_show:,}",
        ]
        if cons_lines:
            head += ["", "📦 مصرف تجهیزات مهاجم:"] + [str(x) for x in cons_lines[:10]]
        else:
            head += ["", "📦 مصرف تجهیزات مهاجم:", "• بدون مصرف ثبت‌شده"]
        if sp_lines:
            head.append("متخصص: " + "، ".join(str(x) for x in sp_lines[:6]))
        report = chr(10).join(head)
        # hard cap for Bale message size — keep header + footer if needed
        if len(report) > 3500:
            short_sys = sys_lines[:3]
            head = [
                "⚔️ گزارش درگیری",
                "",
                f"مهاجم: {atk_name}",
                f"مدافع: {def_name}",
                f"نوع حمله: {kind_fa}",
                f"شدت حمله: {pct}٪",
                f"نتیجه: {result}",
                "",
                f"💥 خسارت اولیه: {int(raw_d)}",
                f"🛡 رهگیری پدافند: {int(inter)} ({cover_p:.0f}٪ پوشش)",
                f"✅ خسارت نهایی واردشده: {int(final_d)}",
                f"❌ خسارت گرفته‌نشده (رهگیری‌شده): {int(inter)}",
                "",
                "پدافندهای مدافع:",
                *short_sys,
                "",
                f"❤️ سلامت نهایی مدافع: {hp_show}/{max_hp_show}",
                f"💰 غنیمت نقدی: {loot_show:,}",
            ]
            if cons_lines:
                head += ["", "📦 مصرف تجهیزات مهاجم:"] + [str(x) for x in cons_lines[:8]]
            report = chr(10).join(head)[:3500]
        try:
            await self.broadcast_log("attack", report)
        except Exception:
            log.exception("broadcast attack report")
        if new_hp <= 0:
            try:
                await self.alliances.on_country_destroyed(defender)
            except Exception:
                log.exception("alliance on destroy")
            try:
                await self.broadcast_log("destroy", f"💥 کشور {def_name} نابود شد.")
            except Exception:
                log.exception("broadcast destroy")
        try:
            wear = await self.apply_defense_wear(defender)
            if wear:
                report = report + chr(10) + chr(10) + "⚠️ " + wear
        except Exception:
            log.exception("defense wear")
        return report



    # ---------- statements ----------
    async def submit_statement(self, code: str, pid: int, body: str) -> str:
        try:
            from modules.ng.text_validate import validate_statement
            body = validate_statement(body)
        except ValueError as e:
            raise GameError(str(e)) from e
        body = body.strip()
        if len(body) < 50:
            raise GameError("متن بیانیه باید حداقل ۵۰ کاراکتر باشد.")
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_statements")
        now = datetime.now(timezone.utc).isoformat()
        sid = int(nid["id"])
        if is_un_code(code) and self.is_owner(pid):
            await self.db.execute(
                "INSERT INTO ng_statements (id, country_code, player_id, body, status, created_at, reviewed_at) VALUES ($1,$2,$3,$4,'approved',$5,$5)",
                (sid, code, pid, body[:2000], now),
            )
            text = "🇺🇳 بیانیه رسمی سازمان ملل" + chr(10) + chr(10) + body[:2000]
            # only one group delivery path (pin queue) — avoid double post
            await self.log_activity("group_pin_statement", text, UN_CODE, pid)
            return "✅ بیانیه سازمان ملل منتشر شد و برای پین در گروه اصلی صف شد."
        await self.db.execute(
            "INSERT INTO ng_statements (id, country_code, player_id, body, status, created_at) VALUES ($1,$2,$3,$4,'pending',$5)",
            (sid, code, pid, body[:2000], now),
        )
        c = await self.db.fetchrow("SELECT name_fa FROM ng_countries WHERE country_code=$1", (code,))
        name = (c or {}).get("name_fa") or code
        owner_body = (
            "📢 بیانیه جدید" + chr(10) + chr(10) + "متن:" + chr(10) + body[:1500] + chr(10) + chr(10)
            + "شناسه فرستنده:" + chr(10) + str(pid) + chr(10) + chr(10) + "کشور:" + chr(10) + str(name)
        )
        if await self.get_owner_away():
            return await self.review_statement(sid, True, self.owner_id)
        await self._owner_inbox("statement", sid, f"بیانیه — {name}", owner_body)
        return "✅ بیانیه برای بررسی مالک ارسال شد."

    async def review_statement(self, sid: int, approve: bool, actor: int) -> str:
        allowed = self.owner_id and int(actor) == int(self.owner_id)
        if not allowed:
            try:
                if getattr(self, "admin_sys", None) and await self.admin_sys.check_perm(int(actor), "statements.handle"):
                    allowed = True
            except Exception:
                allowed = False
        if not allowed:
            raise GameError("مجوز بررسی بیانیه ندارید")
        s = await self.db.fetchrow("SELECT * FROM ng_statements WHERE id=$1", (sid,))
        if not s or s["status"] != "pending":
            raise GameError("یافت نشد")
        status = "approved" if approve else "rejected"
        await self.db.execute(
            "UPDATE ng_statements SET status=$1, reviewed_at=$2 WHERE id=$3",
            (status, datetime.now(timezone.utc).isoformat(), sid),
        )
        if approve:
            c = await self.db.fetchrow(
                "SELECT * FROM ng_countries WHERE country_code=$1", (s["country_code"],)
            )
            is_un = is_un_code(s.get("country_code")) or is_un_code((c or {}).get("country_code"))
            if is_un:
                text = "🇺🇳 بیانیه رسمی سازمان ملل" + chr(10) + chr(10) + str(s["body"])
                # one path only: group_log_loop sends and pins
                await self.log_activity("group_pin_statement", text, UN_CODE, actor)
                return "✅ بیانیه سازمان ملل منتشر و برای پین صف شد."
            name = (c or {}).get("name_fa") or s["country_code"]
            leader = (c or {}).get("leader_fa") or "رهبر"
            text = (
                "📜 بیانیه رسمی کشور " + str(name) + chr(10)
                + "با رهبری " + str(leader) + chr(10) + chr(10)
                + "او در پی سخنرانی خود گفت:" + chr(10) + str(s["body"])
            )
            await self.broadcast_log("statement", text)
            return text
        return "بیانیه رد شد."

    # ---------- admin ----------
    def is_hidden_country(self, code: str | None, row: dict | None = None) -> bool:
        if not code:
            return False
        if row and str(row.get("entity_type") or "") == "staff_hidden":
            return True
        return str(code).upper() in ("HELPER", "MSTAFF", "ASTAFF", "COSTAFF")

    async def staff_can(self, pid: int, perm: str) -> bool:
        """Owner always True; else admin_sys permission."""
        try:
            if self.is_owner(int(pid)):
                return True
        except Exception:
            pass
        try:
            adm = getattr(self, "admin_sys", None)
            if adm is None:
                from modules.ng.admin_system import AdminSystem
                self.admin_sys = AdminSystem(self.db, self)
                adm = self.admin_sys
                try:
                    await adm.ensure_schema()
                except Exception:
                    pass
            return bool(await adm.check_perm(int(pid), perm))
        except Exception:
            log.exception("staff_can %s %s", pid, perm)
            return False

    def is_owner(self, pid: int) -> bool:
        """Primary or any active co-owner (server-side)."""
        try:
            pid = int(pid)
        except Exception:
            return False
        if self.owner_id and pid == int(self.owner_id):
            return True
        # cache-less DB check is async — use sync flag filled by refresh; fallback query not available
        # use in-memory set refreshed on ensure/add/remove
        return pid in getattr(self, "_extra_owner_ids", set())



    async def get_player_cash(self, pid: int) -> float:
        try:
            await self.db.execute("ALTER TABLE ng_players ADD COLUMN cash REAL NOT NULL DEFAULT 0")
        except Exception:
            pass
        p = await self.db.fetchrow("SELECT cash FROM ng_players WHERE player_id=$1", (int(pid),))
        if not p:
            return 0.0
        try:
            return float(p.get("cash") or 0)
        except Exception:
            return 0.0

    async def set_player_cash(self, pid: int, amount: float) -> None:
        amount = max(0.0, float(amount))
        try:
            await self.db.execute("ALTER TABLE ng_players ADD COLUMN cash REAL NOT NULL DEFAULT 0")
        except Exception:
            pass
        # ensure player row exists
        exists = await self.db.fetchrow("SELECT player_id FROM ng_players WHERE player_id=$1", (int(pid),))
        if not exists:
            await self.db.execute(
                "INSERT INTO ng_players (player_id, cash) VALUES ($1,$2)",
                (int(pid), amount),
            )
        else:
            await self.db.execute(
                "UPDATE ng_players SET cash=$1 WHERE player_id=$2",
                (amount, int(pid)),
            )

    async def sync_cash_from_country(self, code: str) -> None:
        """Mirror country treasury into owner persistent cash."""
        c = await self.db.fetchrow(
            "SELECT owner_player_id, treasury FROM ng_countries WHERE country_code=$1", (code,)
        )
        if not c or not c.get("owner_player_id"):
            return
        try:
            await self.set_player_cash(int(c["owner_player_id"]), float(c.get("treasury") or 0))
        except Exception:
            log.exception("sync_cash_from_country %s", code)



    async def refresh_extra_owners_cache(self) -> None:
        try:
            await self.ensure_owner_tables()
            ids = await self.list_extra_owner_ids()
            self._extra_owner_ids = set(int(x) for x in ids)
        except Exception:
            self._extra_owner_ids = set()
            log.exception("refresh_extra_owners_cache")

    async def ensure_all_owner_countries(self) -> None:
        """Create/bind UN, UN2, UN3... for primary and co-owners."""
        await self.ensure_owner_tables()
        await self.refresh_extra_owners_cache()
        await self.ensure_un_country()
        rows = await self.db.fetch(
            "SELECT * FROM ng_extra_owners WHERE COALESCE(active,1)=1 ORDER BY un_code"
        )
        for r in rows:
            try:
                await self.ensure_owner_faction_country(
                    int(r["player_id"]), str(r["un_code"]), slot_name=str(r["un_code"])
                )
            except Exception:
                log.exception("ensure co-owner country %s", r)

    async def ensure_owner_faction_country(self, pid: int, code: str, *, slot_name: str | None = None) -> None:
        """Ensure a UN-faction country exists and is owned by pid."""
        code = (code or "UN").upper()
        now = datetime.now(timezone.utc).isoformat()
        if code == "UN":
            name_fa = "سازمان ملل"
            name_en = "United Nations"
            leader = "دبیرکل سازمان ملل"
        else:
            # UN2 -> سازمان ملل ۲
            suffix = code[2:] if code.startswith("UN") else code
            name_fa = f"سازمان ملل {suffix}"
            name_en = f"United Nations {suffix}"
            leader = f"دبیرکل سازمان ملل {suffix}"
        row = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        if not row:
            await self.db.execute(
                """
                INSERT INTO ng_countries (
                    country_code, name_fa, name_en, flag, capital_fa, leader_fa, leader_title_fa,
                    currency_code, currency_name_fa, npt_member, owner_player_id, treasury, hp, max_hp, is_destroyed, claimed_at, entity_type
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,1,$10,$11,1000,1000,0,$12,'country')
                """,
                (
                    code, name_fa, name_en, "🇺🇳", "نیویورک",
                    leader, "دبیرکل", "UND", "واحد سازمان ملل",
                    int(pid), 200_000_000.0, now,
                ),
            )
        else:
            await self.db.execute(
                """
                UPDATE ng_countries
                SET owner_player_id=$1, is_destroyed=0, name_fa=$2, flag='🇺🇳', leader_fa=$3
                WHERE country_code=$4
                """,
                (int(pid), name_fa, leader, code),
            )
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(pid),))
        if not p:
            await self.db.execute(
                "INSERT INTO ng_players (player_id, username, display_name, country_code, joined_at, last_seen_at) VALUES ($1,$2,$3,$4,$5,$5)",
                (int(pid), "owner", name_fa, code, now),
            )
        else:
            cur = p.get("country_code")
            if not cur or is_un_code(cur):
                await self.db.execute(
                    "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
                    (code, int(pid)),
                )

    async def next_un_code(self) -> str:
        used = {UN_CODE}
        try:
            rows = await self.db.fetch("SELECT un_code FROM ng_extra_owners")
            for r in rows:
                used.add(str(r["un_code"]).upper())
        except Exception:
            pass
        try:
            rows = await self.db.fetch(
                "SELECT country_code FROM ng_countries WHERE country_code LIKE 'UN%'"
            )
            for r in rows:
                used.add(str(r["country_code"]).upper())
        except Exception:
            pass
        n = 2
        while f"UN{n}" in used:
            n += 1
        return f"UN{n}"

    async def add_co_owner(self, actor: int, target_id: int) -> str:
        if not self.is_primary_owner(actor):
            raise GameError("فقط مالک اصلی می‌تواند مالک جدید اضافه کند.")
        target_id = int(target_id)
        if target_id == int(self.owner_id):
            raise GameError("مالک اصلی را نمی‌توان دوباره به‌عنوان مالک دوم اضافه کرد.")
        await self.ensure_owner_tables()
        await self.refresh_extra_owners_cache()
        if target_id in self._extra_owner_ids:
            raise GameError("این کاربر هم‌اکنون مالک دوم است.")
        # already primary elsewhere?
        code = await self.next_un_code()
        now = datetime.now(timezone.utc).isoformat()
        await self.db.execute(
            """
            INSERT INTO ng_extra_owners (player_id, un_code, added_by, created_at, active)
            VALUES ($1,$2,$3,$4,1)
            """,
            (target_id, code, int(actor), now),
        )
        await self.ensure_owner_faction_country(target_id, code)
        await self.refresh_extra_owners_cache()
        await self.admin_log(actor, "add_co_owner", f"{target_id} -> {code}")
        name = f"سازمان ملل {code[2:]}"
        return (
            f"✅ کاربر {target_id} به‌عنوان مالک اضافه شد.\n"
            f"کشور اختصاصی: {name} ({code})\n"
            "تمام دسترسی‌های پنل مالک (به‌جز مدیریت مالکان) برای او فعال است."
        )

    async def remove_co_owner(self, actor: int, target_id: int) -> str:
        if not self.is_primary_owner(actor):
            raise GameError("فقط مالک اصلی می‌تواند مالک دوم را حذف کند.")
        target_id = int(target_id)
        if target_id == int(self.owner_id):
            raise GameError("مالک اصلی قابل حذف نیست.")
        row = await self.db.fetchrow(
            "SELECT * FROM ng_extra_owners WHERE player_id=$1 AND COALESCE(active,1)=1",
            (target_id,),
        )
        if not row:
            raise GameError("این کاربر مالک دوم فعال نیست.")
        code = str(row["un_code"])
        await self.db.execute(
            "DELETE FROM ng_extra_owners WHERE player_id=$1", (target_id,)
        )
        # free UN country ownership but keep record for history
        try:
            await self.db.execute(
                "UPDATE ng_countries SET owner_player_id=NULL WHERE country_code=$1",
                (code,),
            )
        except Exception:
            pass
        try:
            await self.db.execute(
                "UPDATE ng_players SET country_code=NULL WHERE player_id=$1 AND country_code=$2",
                (target_id, code),
            )
        except Exception:
            pass
        await self.refresh_extra_owners_cache()
        await self.admin_log(actor, "remove_co_owner", f"{target_id} {code}")
        return f"✅ مالک دوم {target_id} ({code}) حذف شد. دسترسی پنل و کشور سازمان ملل او برداشته شد."

    async def owners_panel_text(self) -> str:
        lines = ["🛡 مدیریت مالکان", ""]
        lines.append(f"👑 مالک اصلی: {self.owner_id} — سازمان ملل (UN)")
        rows = await self.db.fetch(
            "SELECT * FROM ng_extra_owners WHERE COALESCE(active,1)=1 ORDER BY un_code"
        )
        if not rows:
            lines.append("مالک دومی ثبت نشده است.")
        else:
            lines.append("مالکان اضافی:")
            for r in rows:
                lines.append(
                    f"• {r['player_id']} — {r['un_code']} (سازمان ملل {str(r['un_code'])[2:]})"
                )
        lines.append("")
        lines.append("فقط مالک اصلی می‌تواند اضافه/حذف کند.")
        return "\n".join(lines)

    def is_un_country(self, code: str | None) -> bool:
        return is_un_code(code)

    def is_un_force(self, code: str | None, pid: int | None = None) -> bool:
        """سازمان ملل / سازمان ملل ۲... همیشه مجاز به عملیات نظامی/اتمی است."""
        if not self.is_un_country(code):
            return False
        if pid is None:
            return True
        return self.is_owner(int(pid))

    def is_hacker_force(self, code: str | None, pid: int | None = None) -> bool:
        """Deprecated: ANON is a normal country — no special combat privileges."""
        return False


    async def ensure_cyber_tables(self) -> None:
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_cyber_effects (
                    id INTEGER PRIMARY KEY,
                    target_country TEXT NOT NULL,
                    effect_type TEXT NOT NULL,
                    source_country TEXT,
                    actor_id INTEGER,
                    strength REAL DEFAULT 0.3,
                    starts_at TEXT,
                    ends_at TEXT,
                    created_at TEXT
                )
                """
            )
        except Exception:
            pass


    async def ensure_ban_ticket_schema(self) -> None:
        """Add ban metadata columns and ticket tables (idempotent)."""
        alters = [
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS ban_code TEXT",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS ban_days INTEGER",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS ban_permanent INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS unban_package INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS banned_by INTEGER",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS banned_at TEXT",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS banned_until TEXT",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS ban_reason TEXT",
            "ALTER TABLE ng_players ADD COLUMN IF NOT EXISTS is_banned INTEGER NOT NULL DEFAULT 0",
        ]
        # SQLite may not support IF NOT EXISTS on ADD COLUMN — try both styles
        for sql in alters:
            try:
                await self.db.execute(sql)
            except Exception:
                # fallback without IF NOT EXISTS
                try:
                    await self.db.execute(sql.replace(" IF NOT EXISTS", ""))
                except Exception:
                    pass
        for ddl in (
            """
            CREATE TABLE IF NOT EXISTS ng_ban_codes (
                ban_code TEXT PRIMARY KEY,
                player_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_tickets (
                id INTEGER PRIMARY KEY,
                player_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                subject TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT,
                closed_by INTEGER,
                last_user_msg_at TEXT,
                last_admin_msg_at TEXT,
                unread_admin INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ng_ticket_messages (
                id INTEGER PRIMARY KEY,
                ticket_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
        ):
            try:
                await self.db.execute(ddl)
            except Exception:
                log.exception("ensure_ban_ticket_schema ddl")

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _to_jalali(self, dt: datetime | None = None) -> str:
        """Gregorian -> Jalali date string YYYY/MM/DD (simple algorithm, no deps)."""
        if dt is None:
            dt = datetime.now(timezone.utc)
        try:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo("Asia/Tehran"))
        except Exception:
            pass
        gy, gm, gd = dt.year, dt.month, dt.day
        g_d_n = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
        if gy > 1600:
            jy = 979
            gy -= 1600
        else:
            jy = 0
            gy -= 621
        gy2 = gy + 1 if gm > 2 else gy
        days = (365 * gy) + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 - 80 + gd + g_d_n[gm - 1]
        jy += 33 * (days // 12053)
        days %= 12053
        jy += 4 * (days // 1461)
        days %= 1461
        if days > 365:
            jy += (days - 1) // 365
            days = (days - 1) % 365
        if days < 186:
            jm = 1 + days // 31
            jd = 1 + (days % 31)
        else:
            jm = 7 + (days - 186) // 30
            jd = 1 + ((days - 186) % 30)
        return f"{jy:04d}/{jm:02d}/{jd:02d}"

    def _format_ban_datetime(self, iso: str | None = None) -> tuple[str, str]:
        """Return (jalali_date, gregorian_str with time Tehran)."""
        try:
            if iso:
                dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
            else:
                dt = datetime.now(timezone.utc)
            from zoneinfo import ZoneInfo
            tehran = dt.astimezone(ZoneInfo("Asia/Tehran"))
            jal = self._to_jalali(tehran)
            g = tehran.strftime("%Y/%m/%d %H:%M")
            return jal, g
        except Exception:
            return "—", "—"


    async def find_ban_by_code(self, code: str) -> dict | None:
        """Lookup ban details by ban code (active or historical)."""
        await self.ensure_ban_ticket_schema()
        try:
            self.admin_sys = AdminSystem(self.db, self)
            await self.admin_sys.ensure_schema()
            try:
                await self.admin_sys.sweep_expired_jails()
            except Exception:
                log.exception("jail sweep")
        except Exception:
            log.exception("admin_sys init")
            self.admin_sys = AdminSystem(self.db, self)
        code = str(code or "").strip().lstrip("#")
        if not code:
            return None
        row = await self.db.fetchrow(
            "SELECT * FROM ng_players WHERE ban_code=$1 ORDER BY player_id DESC LIMIT 1",
            (code,),
        )
        if row:
            return dict(row)
        # code registry may still point to player even after unban cleared fields
        reg = await self.db.fetchrow(
            "SELECT player_id FROM ng_ban_codes WHERE ban_code=$1",
            (code,),
        )
        if reg:
            p = await self.db.fetchrow(
                "SELECT * FROM ng_players WHERE player_id=$1",
                (int(reg["player_id"]),),
            )
            if p:
                d = dict(p)
                d["ban_code"] = code
                return d
        return None

    def format_ban_search_card(self, ban: dict) -> str:
        if not ban:
            return "موردی یافت نشد."
        permanent = int(ban.get("ban_permanent") or 0) == 1
        active = int(ban.get("is_banned") or 0) == 1
        duration = "دائم" if permanent else f"{ban.get('ban_days') or '—'} روز"
        jal, greg = self._format_ban_datetime(ban.get("banned_at"))
        by = ban.get("banned_by")
        by_s = f"@{by}" if by else "—"
        pkg = "بله" if int(ban.get("unban_package") or 0) else "خیر"
        un = ban.get("username") or "—"
        dn = ban.get("display_name") or "—"
        status = "فعال 🚫" if active else "غیرفعال / آن‌بن شده"
        lines = [
            "🔍 نتیجه جستجوی بن",
            f"وضعیت: {status}",
            f"کد بن: #{ban.get('ban_code') or '—'}",
            f"کاربر: {dn} (@{un})" if un != "—" else f"کاربر: {dn}",
            f"آیدی عددی: {ban.get('player_id')}",
            f"مدت: {duration}",
            f"دلیل: {ban.get('ban_reason') or '—'}",
            f"توسط: {by_s}",
            f"پکیج آن‌بن: {pkg}",
            f"تاریخ (شمسی): {jal}",
            f"تاریخ (میلادی): {greg}",
        ]
        if ban.get("banned_until") and not permanent:
            lines.append(f"تا: {self.format_tehran_time(ban.get('banned_until'))}")
        return chr(10).join(lines)

    async def is_ban_code_taken(self, code: str) -> bool:
        code = str(code or "").strip()
        if not code:
            return True
        try:
            await self.ensure_ban_ticket_schema()
            row = await self.db.fetchrow(
                "SELECT ban_code FROM ng_ban_codes WHERE ban_code=$1", (code,)
            )
            if row:
                return True
            row2 = await self.db.fetchrow(
                "SELECT player_id FROM ng_players WHERE ban_code=$1 AND COALESCE(is_banned,0)=1",
                (code,),
            )
            return bool(row2)
        except Exception:
            log.exception("is_ban_code_taken")
            return False

    async def get_ban_info(self, pid: int) -> dict | None:
        """Active ban info or None. Auto-expires temporary bans."""
        await self.ensure_ban_ticket_schema()
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(pid),))
        if not p or int(p.get("is_banned") or 0) != 1:
            return None
        until = p.get("banned_until")
        if until and not int(p.get("ban_permanent") or 0):
            try:
                if datetime.now(timezone.utc) >= datetime.fromisoformat(str(until).replace("Z", "+00:00")):
                    await self.db.execute(
                        """UPDATE ng_players SET is_banned=0, ban_reason=NULL, banned_until=NULL,
                           ban_code=NULL, ban_days=NULL, ban_permanent=0, unban_package=0,
                           banned_by=NULL, banned_at=NULL WHERE player_id=$1""",
                        (int(pid),),
                    )
                    return None
            except Exception:
                log.exception("auto expire ban")
        return dict(p)

    async def resolve_player_id(self, raw: str) -> int | None:
        """Resolve @username, display name, or numeric id to player_id."""
        s = (raw or "").strip()
        if not s:
            return None
        s = s.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        # Numeric ID
        try:
            digits = s.replace(",", "").replace(" ", "").lstrip("@")
            if digits.isdigit():
                pid = int(digits)
                row = await self.db.fetchrow(
                    "SELECT player_id FROM ng_players WHERE player_id=$1", (pid,)
                )
                if row:
                    return int(row["player_id"])
                # allow raw id even if not in table yet
                return pid
        except Exception:
            pass
        un = s.lstrip("@").lower().strip()
        if not un:
            return None
        # Exact username
        row = await self.db.fetchrow(
            "SELECT player_id FROM ng_players WHERE lower(COALESCE(username,''))=$1",
            (un,),
        )
        if row:
            return int(row["player_id"])
        # Exact display_name
        row = await self.db.fetchrow(
            "SELECT player_id FROM ng_players WHERE lower(COALESCE(display_name,''))=$1",
            (un,),
        )
        if row:
            return int(row["player_id"])
        # Partial username / display
        row = await self.db.fetchrow(
            """
            SELECT player_id FROM ng_players
            WHERE lower(COALESCE(username,'')) LIKE $1
               OR lower(COALESCE(display_name,'')) LIKE $1
            ORDER BY last_seen_at DESC NULLS LAST
            LIMIT 1
            """,
            (f"%{un}%",),
        )
        if row:
            return int(row["player_id"])
        return None

    async def ban(

        self,
        actor: int,
        target: int,
        reason: str = "",
        *,
        ban_code: str | None = None,
        days: int | None = None,
        permanent: bool = False,
        unban_package: bool = False,
    ) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        if getattr(self, "admin_sys", None):
            try:
                await self.admin_sys.seed_staff_countries()
            except Exception:
                pass
        target = int(target)
        actor = int(actor)
        reason = (reason or "").strip() or "نقض قوانین"
        ban_code = str(ban_code or "").strip()
        if not ban_code:
            # legacy path: auto code
            ban_code = str(int(datetime.now(timezone.utc).timestamp()) % 1000000)
        if await self.is_ban_code_taken(ban_code):
            # allow reuse only if same target already has it
            existing = await self.db.fetchrow(
                "SELECT player_id FROM ng_players WHERE ban_code=$1 AND player_id=$2",
                (ban_code, target),
            )
            if not existing:
                raise GameError("کد بن تکراری است")
        banned_at = self._now_iso()
        banned_until = None
        ban_days = None
        ban_permanent = 1 if permanent or (days is None and not permanent and days is None and False) else 0
        if permanent:
            ban_permanent = 1
            ban_days = None
            banned_until = None
        else:
            ban_permanent = 0
            if days is None:
                raise GameError("مدت بن مشخص نشده است. تعداد روز یا دائم را وارد کنید.")
            ban_days = int(days)
            if ban_days <= 0:
                raise GameError("مدت بن نامعتبر است")
            banned_until = (datetime.now(timezone.utc) + __import__("datetime").timedelta(days=ban_days)).isoformat()

        await self.db.execute(
            """UPDATE ng_players SET
                is_banned=1,
                ban_reason=$1,
                ban_code=$2,
                ban_days=$3,
                ban_permanent=$4,
                unban_package=$5,
                banned_by=$6,
                banned_at=$7,
                banned_until=$8
               WHERE player_id=$9""",
            (
                reason,
                ban_code,
                ban_days,
                ban_permanent,
                1 if unban_package else 0,
                actor,
                banned_at,
                banned_until,
                target,
            ),
        )
        try:
            await self.db.execute(
                "INSERT INTO ng_ban_codes (ban_code, player_id, created_at) VALUES ($1,$2,$3)",
                (ban_code, target, banned_at),
            )
        except Exception:
            # already exists — update owner
            try:
                await self.db.execute(
                    "UPDATE ng_ban_codes SET player_id=$1, created_at=$2 WHERE ban_code=$3",
                    (target, banned_at, ban_code),
                )
            except Exception:
                pass

        await self.admin_log(actor, "ban", f"ban {target} code={ban_code} days={ban_days} perm={ban_permanent}")
        dur = "دائم" if ban_permanent else f"{ban_days} روز"
        pub = f"🚫 پلیر {target} توسط ادمین {actor} به مدت {dur} بن شد.\nReason: {reason}"
        try:
            await self.broadcast_log("ban", pub)
        except Exception:
            log.exception("ban broadcast")
        try:
            if getattr(self, "admin_sys", None):
                await self.admin_sys.log_action(actor, "ban", target, f"{dur}; {reason}")
                await self.admin_sys.publish_log("admin", pub)
                await self.admin_sys.log_public("ban", pub)
        except Exception:
            log.exception("ban admin_sys log")
        return self.format_ban_admin_receipt(await self.get_ban_info(target) or {})

    def format_ban_admin_receipt(self, ban: dict) -> str:
        if not ban:
            return "مسدود شد."
        permanent = int(ban.get("ban_permanent") or 0) == 1
        duration = "دائم" if permanent else f"{ban.get('ban_days') or '—'} روز"
        jal, greg = self._format_ban_datetime(ban.get("banned_at"))
        by = ban.get("banned_by")
        by_s = f"@{by}" if by else "—"
        pkg = "بله" if int(ban.get("unban_package") or 0) else "خیر"
        lines = [
            f"کاربر برای مدت {duration} مسدود شد از ربات",
            f"کد بن او : #{ban.get('ban_code') or '—'}",
            f"دلیل : {ban.get('ban_reason') or '—'}",
            f"توسط {by_s}",
            "ساعت / روز / ماه / سال:",
            f"شمسی: {jal}",
            f"میلادی: {greg}",
            f"قابلیت استفاده پکیج آن بن : {pkg}",
        ]
        return '\n'.join(lines)

    def format_ban_user_notice(self, ban: dict, display_name: str | None = None) -> str:
        name = (display_name or "").strip() or "کاربر"
        permanent = int(ban.get("ban_permanent") or 0) == 1
        duration = "دائم" if permanent else f"{ban.get('ban_days') or '—'} روز"
        jal, greg = self._format_ban_datetime(ban.get("banned_at"))
        by = ban.get("banned_by")
        by_s = f"@{by}" if by else "سازمان ملل"
        pkg = "بله" if int(ban.get("unban_package") or 0) else "خیر"
        lines = [
            f"سلام {name} عزیز متاسفانه شما به دلیل نقض قوانین ربات جنگ جهانی از ربات و گروه @warworld3 بن شده اید..",
            "",
            f"توسط : {by_s}",
            f"دلیل : {ban.get('ban_reason') or '—'}",
            f"مدت : {duration}",
            f"تاریخ (شمسی): {jal}",
            f"تاریخ (میلادی): {greg}",
            f"آیا شما قابلیت استفاده از پکیج آن بن را دارید؟ {pkg}",
            f"کد بن : #{ban.get('ban_code') or '—'}",
            "",
            "در هنگامی که بن هستید شما فقط قابلیت استفاده از دکمه «تیکت» را دارید",
            "",
            "به هیچ وجه برای رفع مسدودیت به پیوی ادمین نرید و از بخش تیکت در ارتباط باشید🗣",
        ]
        return '\n'.join(lines)

    async def unban(self, actor: int, target: int) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.ensure_ban_ticket_schema()
        await self.db.execute(
            """UPDATE ng_players SET is_banned=0, ban_reason=NULL, banned_until=NULL,
               ban_code=NULL, ban_days=NULL, ban_permanent=0, unban_package=0,
               banned_by=NULL, banned_at=NULL WHERE player_id=$1""",
            (int(target),),
        )
        await self.admin_log(actor, "unban", f"unban {target}")
        pub = f"🔓 پلیر {target} توسط ادمین {actor} از بن خارج شد."
        try:
            await self.broadcast_log("unban", pub)
        except Exception:
            log.exception("unban broadcast")
        try:
            if getattr(self, "admin_sys", None):
                await self.admin_sys.log_action(actor, "unban", target, "")
                await self.admin_sys.publish_log("admin", pub)
                await self.admin_sys.log_public("unban", pub)
        except Exception:
            log.exception("unban admin_sys log")
        return "رفع مسدودیت انجام شد."

    async def _next_ticket_msg_id(self) -> int:
        row = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS n FROM ng_ticket_messages")
        return int((row or {}).get("n") or 1)

    async def create_ticket(self, pid: int, body: str) -> tuple[int, str]:
        await self.ensure_ban_ticket_schema()
        body = (body or "").strip()
        if len(body) < 3:
            raise GameError("متن تیکت خیلی کوتاه است.")
        if len(body) > 3000:
            raise GameError("متن تیکت خیلی بلند است.")
        open_row = await self.db.fetchrow(
            "SELECT id FROM ng_tickets WHERE player_id=$1 AND status='open' ORDER BY id DESC LIMIT 1",
            (int(pid),),
        )
        now = self._now_iso()
        mid = await self._next_ticket_msg_id()
        if open_row:
            tid = int(open_row["id"])
            await self.db.execute(
                """INSERT INTO ng_ticket_messages (id, ticket_id, sender_id, is_admin, body, created_at)
                   VALUES ($1,$2,$3,0,$4,$5)""",
                (mid, tid, int(pid), body, now),
            )
            await self.db.execute(
                "UPDATE ng_tickets SET updated_at=$1, last_user_msg_at=$1, unread_admin=1 WHERE id=$2",
                (now, tid),
            )
            return tid, "پیام به تیکت باز قبلی اضافه شد."
        row = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS n FROM ng_tickets")
        tid = int((row or {}).get("n") or 1)
        subj = body[:80]
        await self.db.execute(
            """INSERT INTO ng_tickets (id, player_id, status, subject, created_at, updated_at, last_user_msg_at, unread_admin)
               VALUES ($1,$2,'open',$3,$4,$4,$4,1)""",
            (tid, int(pid), subj, now),
        )
        await self.db.execute(
            """INSERT INTO ng_ticket_messages (id, ticket_id, sender_id, is_admin, body, created_at)
               VALUES ($1,$2,$3,0,$4,$5)""",
            (mid, tid, int(pid), body, now),
        )
        return tid, "تیکت جدید ثبت شد."

    async def list_tickets_for_user(self, pid: int) -> list[dict]:
        await self.ensure_ban_ticket_schema()
        return await self.db.fetch(
            "SELECT * FROM ng_tickets WHERE player_id=$1 ORDER BY updated_at DESC LIMIT 20",
            (int(pid),),
        )

    async def list_open_tickets(self) -> list[dict]:
        await self.ensure_ban_ticket_schema()
        return await self.db.fetch(
            "SELECT * FROM ng_tickets WHERE status='open' ORDER BY updated_at DESC LIMIT 50"
        )

    async def list_unanswered_tickets(self) -> list[dict]:
        """Open tickets with no admin reply yet or unread_admin=1."""
        await self.ensure_ban_ticket_schema()
        return await self.db.fetch(
            """SELECT * FROM ng_tickets
               WHERE status='open' AND (last_admin_msg_at IS NULL OR COALESCE(unread_admin,0)=1)
               ORDER BY updated_at DESC LIMIT 50"""
        )

    async def get_ticket(self, ticket_id: int) -> dict | None:
        await self.ensure_ban_ticket_schema()
        return await self.db.fetchrow("SELECT * FROM ng_tickets WHERE id=$1", (int(ticket_id),))

    async def ticket_messages(self, ticket_id: int, limit: int = 15) -> list[dict]:
        await self.ensure_ban_ticket_schema()
        rows = await self.db.fetch(
            """SELECT * FROM ng_ticket_messages WHERE ticket_id=$1
               ORDER BY id DESC LIMIT $2""",
            (int(ticket_id), int(limit)),
        )
        return list(reversed(rows or []))

    async def reply_ticket(self, ticket_id: int, sender_id: int, body: str, *, is_admin: bool) -> str:
        await self.ensure_ban_ticket_schema()
        t = await self.get_ticket(ticket_id)
        if not t:
            raise GameError("تیکت یافت نشد")
        if t.get("status") != "open":
            raise GameError("این تیکت بسته است")
        body = (body or "").strip()
        if len(body) < 1:
            raise GameError("پیام خالی است")
        if len(body) > 3000:
            raise GameError("پیام خیلی بلند است")
        if not is_admin and int(t["player_id"]) != int(sender_id):
            raise GameError("دسترسی ندارید")
        if is_admin and not await self.staff_can(sender_id, "tickets.handle"):
            raise GameError("مجاز نیستید")
        now = self._now_iso()
        mid = await self._next_ticket_msg_id()
        await self.db.execute(
            """INSERT INTO ng_ticket_messages (id, ticket_id, sender_id, is_admin, body, created_at)
               VALUES ($1,$2,$3,$4,$5,$6)""",
            (mid, int(ticket_id), int(sender_id), 1 if is_admin else 0, body, now),
        )
        if is_admin:
            await self.db.execute(
                "UPDATE ng_tickets SET updated_at=$1, last_admin_msg_at=$1, unread_admin=0 WHERE id=$2",
                (now, int(ticket_id)),
            )
            # Notify player about admin reply
            try:
                bot = getattr(self, "_bot_ref", None)
                uid = int(t["player_id"])
                if bot and hasattr(bot, "send_message") and uid and uid != int(sender_id):
                    note = (
                        f"📩 ادمین در مورد تیکت #{int(ticket_id)} به شما گفت:\n\n"
                        f"{body}\n\n"
                        f"برای مشاهده کامل‌تر برو به بخش تیکت و «تیکت‌های من»."
                    )
                    await bot.send_message(uid, note[:3500])
            except Exception:
                log.exception("notify player ticket reply")
        else:
            await self.db.execute(
                "UPDATE ng_tickets SET updated_at=$1, last_user_msg_at=$1, unread_admin=1 WHERE id=$2",
                (now, int(ticket_id)),
            )
        return "✅ پیام ثبت شد."

    async def close_ticket(self, ticket_id: int, actor: int) -> str:
        if not await self.staff_can(actor, "tickets.handle"):
            raise GameError("مجاز نیستید")
        await self.ensure_ban_ticket_schema()
        t = await self.get_ticket(ticket_id)
        if not t:
            raise GameError("تیکت یافت نشد")
        if (t.get("status") or "") == "closed":
            return "این تیکت از قبل بسته بود."
        now = self._now_iso()
        result = await self.db.execute(
            "UPDATE ng_tickets SET status='closed', closed_at=$1, closed_by=$2, updated_at=$1 WHERE id=$3 AND status='open'",
            (now, int(actor), int(ticket_id)),
        )
        # re-check
        t2 = await self.get_ticket(ticket_id)
        if t2 and (t2.get("status") or "") == "closed":
            try:
                bot = getattr(self, "_bot_ref", None)
                uid = int(t.get("player_id") or 0)
                if bot and hasattr(bot, "send_message") and uid:
                    await bot.send_message(
                        uid,
                        (
                            f"🔒 تیکت #{int(ticket_id)} توسط پشتیبانی بسته شد.\n"
                            f"برای مشاهده کامل‌تر برو به بخش تیکت و «تیکت‌های من».\n"
                            f"برای رفتن به منو اصلی حتما /start بزنید"
                        ),
                    )
            except Exception:
                log.exception("notify player ticket close")
            return "تیکت بسته شد."
        raise GameError("بستن تیکت در دیتابیس اعمال نشد.")

    def format_ticket_thread(self, ticket: dict, messages: list[dict]) -> str:
        lines = [
            f"🎫 تیکت #{ticket.get('id')} — وضعیت: {ticket.get('status')}",
            f"کاربر: {ticket.get('player_id')}",
            f"موضوع: {ticket.get('subject') or '—'}",
            "────────────",
        ]
        for m in messages:
            who = "ادمین" if int(m.get("is_admin") or 0) else "کاربر"
            lines.append(f"[{who}] {m.get('body')}")
        return chr(10).join(lines)[:3500]


    async def ensure_bot_settings_table(self) -> None:
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                )
                """
            )
        except Exception:
            log.exception("ensure_bot_settings_table")

    async def is_shop_locked_by_owner(self) -> bool:
        try:
            await self.ensure_bot_settings_table()
            row = await self.db.fetchrow(
                "SELECT value FROM ng_bot_settings WHERE key=$1", ("shop_locked",)
            )
            return str((row or {}).get("value") or "0").strip().lower() in ("1", "true", "on", "yes")
        except Exception:
            log.exception("is_shop_locked_by_owner")
            return False

    async def is_war_open(self) -> bool:
        try:
            meta = await self.db.fetchrow("SELECT war_enabled FROM world_meta WHERE id=1")
            return bool(meta and int(meta.get("war_enabled") or 0) == 1)
        except Exception:
            return False

    async def assert_can_shop(self, pid: int | None = None) -> None:
        """Block shop purchases when owner locked the shop or war is open."""
        if await self.is_shop_locked_by_owner():
            raise GameError("فروشگاه غیرفعال شده توسط مالک")
        if await self.is_war_open():
            raise GameError("تا وقتی جنگ باز است خرید از فروشگاه ممکن نیست")

    async def set_shop_locked(self, actor: int, locked: bool) -> str:
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        await self.ensure_bot_settings_table()
        await self._write_setting_raw("shop_locked", "1" if locked else "0")
        # verify write
        ok = await self.is_shop_locked_by_owner()
        if bool(locked) != bool(ok):
            # force rewrite
            await self.db.execute(
                "DELETE FROM ng_bot_settings WHERE key=$1", ("shop_locked",)
            )
            await self.db.execute(
                "INSERT INTO ng_bot_settings (key, value) VALUES ($1,$2)",
                ("shop_locked", "1" if locked else "0"),
            )
            ok = await self.is_shop_locked_by_owner()
        await self.admin_log(int(actor), "shop_locked", "on" if locked else "off")
        if ok:
            return (
                "🔒 خرید از فروشگاه قطع شد." + chr(10)
                + "وضعیت ذخیره‌شده: قفل فعال" + chr(10)
                + "بازیکنان پیام می‌بینند: فروشگاه غیرفعال شده توسط مالک"
            )
        return (
            "✅ خرید از فروشگاه دوباره فعال شد." + chr(10)
            + "وضعیت ذخیره‌شده: قفل خاموش"
        )

    async def set_war(self, actor: int, enabled: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.db.execute(
            "UPDATE world_meta SET war_enabled=$1 WHERE id=1", (1 if enabled else 0,)
        )
        return "جنگ باز شد." if enabled else "جنگ بسته شد."

    async def set_nuclear(self, actor: int, enabled: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.db.execute(
            "UPDATE world_meta SET nuclear_enabled=$1 WHERE id=1", (1 if enabled else 0,)
        )
        return "قابلیت هسته‌ای بازی فعال شد." if enabled else "قابلیت هسته‌ای بازی غیرفعال شد."


    @staticmethod
    def parse_money_amount(text: str) -> float:
        if text is None:
            raise GameError("مبلغ نامعتبر است")
        s = str(text).strip().replace(",", "").replace("،", "").replace(" ", "")
        trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        s = s.translate(trans)
        if not s or s in {".", "+", "-"}:
            raise GameError("مبلغ نامعتبر است")
        try:
            return float(s)
        except ValueError as e:
            raise GameError("مبلغ را به عدد بنویسید. مثال: 5000000") from e

    async def adjust_treasury(
        self,
        country_code: str,
        delta: float,
        *,
        actor: int,
        reason: str,
        allow_negative: bool = False,
        op_key: str | None = None,
    ) -> dict:
        """Single source of truth for country treasury changes."""
        code = (country_code or "").strip().upper()
        delta = float(delta)
        if delta == 0:
            raise GameError("مبلغ صفر نامعتبر است")
        if not code:
            raise GameError("کشور نامعتبر است")
        async with self.db.transaction() as tx:
            if op_key:
                try:
                    exists = await tx.fetchrow(
                        "SELECT 1 AS x FROM ng_finance_ops WHERE op_key=$1", (op_key,)
                    )
                    if exists:
                        raise GameError("این عملیات قبلاً ثبت شده است.")
                except GameError:
                    raise
                except Exception:
                    pass
            c = await tx.fetchrow(
                "SELECT country_code, treasury, name_fa, currency_name_fa, owner_player_id FROM ng_countries WHERE country_code=$1",
                (code,),
            )
            if not c:
                # case-insensitive fallback
                c = await tx.fetchrow(
                    "SELECT country_code, treasury, name_fa, currency_name_fa, owner_player_id FROM ng_countries WHERE UPPER(country_code)=$1",
                    (code,),
                )
            if not c:
                raise GameError(f"کشور «{code}» در دیتابیس یافت نشد")
            real_code = str(c.get("country_code") or code)
            before = float(c["treasury"] or 0)
            after = before + delta
            if after < -0.0001 and not allow_negative:
                raise GameError(
                    f"موجودی کافی نیست. موجودی فعلی: {int(before):,} — درخواست: {int(delta):+,}"
                )
            after = max(0.0, after) if not allow_negative else after
            # Prefer RETURNING so we never false-fail verification across backends
            updated = None
            try:
                updated = await tx.fetchrow(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2 RETURNING treasury, country_code, name_fa, currency_name_fa, owner_player_id",
                    (after, real_code),
                )
            except Exception:
                log.exception("adjust_treasury RETURNING failed; fallback UPDATE")
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (after, real_code),
                )
                updated = await tx.fetchrow(
                    "SELECT treasury, country_code, name_fa, currency_name_fa, owner_player_id FROM ng_countries WHERE country_code=$1",
                    (real_code,),
                )
            if not updated:
                raise GameError("خطا در ذخیره موجودی؛ کشور به‌روزرسانی نشد.")
            try:
                stored = float(updated.get("treasury") or 0)
            except Exception:
                stored = after
            # tolerate integer/float/numeric casting differences
            if abs(stored - after) > 1.0:
                # force write once more without failing the whole op on float noise
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (after, real_code),
                )
                stored = after
            after = stored
            code = real_code
            if op_key:
                try:
                    await tx.execute(
                        "INSERT INTO ng_finance_ops (op_key, country_code, delta, actor_id, reason, created_at) VALUES ($1,$2,$3,$4,$5,$6)",
                        (op_key, code, delta, actor, reason, datetime.now(timezone.utc).isoformat()),
                    )
                except Exception:
                    pass
        try:
            await self.ledger_write(
                reason or "adjust", abs(delta), actor,
                to_c=code if delta > 0 else None,
                from_c=code if delta < 0 else None,
                reason=reason,
            )
        except Exception:
            log.exception("ledger adjust_treasury")
        try:
            await self.admin_log(actor, "treasury", f"{code} {delta:+.0f} {before:.0f}->{after:.0f} {reason}")
        except Exception:
            pass
        try:
            await self.sync_cash_from_country(code)
        except Exception:
            log.exception("sync cash after adjust_treasury %s", code)
        return {
            "code": code,
            "before": before,
            "after": after,
            "delta": delta,
            "name_fa": c.get("name_fa") or code,
            "currency": c.get("currency_name_fa") or "",
            "owner_player_id": c.get("owner_player_id"),
        }

    async def admin_money(self, actor: int, code: str, amount: float) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        res = await self.adjust_treasury(code, float(amount), actor=actor, reason="admin_money")
        return "\n".join([
            "✅ پول با موفقیت در دیتابیس ثبت شد.",
            f"کشور: {res['name_fa']} ({res['code']})",
            f"بازیکن مالک کشور: {res['owner_player_id'] or '—'}",
            f"قبل: {int(res['before']):,} {res['currency']}",
            f"تغییر: {int(res['delta']):+,} {res['currency']}",
            f"موجودی جدید: {int(res['after']):,} {res['currency']}",
        ])

    async def admin_give_all_players(self, actor: int, amount: float) -> str:
        """Owner grants or deducts the same amount for every owned player country (not UN).

        Positive amount → add to all.
        Negative amount (e.g. -10000) → deduct from all (capped at each country's balance).
        """
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        amount = float(amount)
        if amount == 0:
            raise GameError("مبلغ صفر نامعتبر است")
        abs_amt = abs(amount)
        if abs_amt > 5_000_000_000:
            raise GameError("سقف هر عملیات همگانی ۵ میلیارد است")
        rows = await self.db.fetch(
            "SELECT country_code, name_fa, owner_player_id, treasury FROM ng_countries "
            "WHERE owner_player_id IS NOT NULL AND country_code<>$1 AND COALESCE(is_destroyed,0)=0",
            (UN_CODE,),
        )
        if not rows:
            raise GameError("هیچ کشور بازیکنی یافت نشد")
        ok, fail, skipped = 0, 0, 0
        total_moved = 0.0
        is_take = amount < 0
        for r in rows:
            try:
                code = r["country_code"]
                if is_take:
                    bal = float(r.get("treasury") or 0)
                    deduct = min(bal, abs_amt)
                    if deduct <= 0:
                        skipped += 1
                        continue
                    delta = -deduct
                else:
                    delta = abs_amt
                await self.adjust_treasury(
                    code,
                    delta,
                    actor=actor,
                    reason=("take_all:" if is_take else "give_all:") + str(actor),
                )
                total_moved += abs(delta)
                ok += 1
                # keep persistent cash aligned
                try:
                    await self.sync_cash_from_country(code)
                except Exception:
                    pass
            except Exception:
                log.exception("give_all %s", r.get("country_code"))
                fail += 1
        title = "💸 کسر همگانی توسط سازمان ملل" if is_take else "💵 واریز همگانی توسط سازمان ملل"
        verb = "کسر" if is_take else "واریز"
        try:
            await self.broadcast_log(
                "admin",
                chr(10).join([
                    title,
                    f"مبلغ هر کشور: {int(amount):+,}",
                    f"موفق: {ok} | ناموفق: {fail}" + (f" | بدون موجودی: {skipped}" if skipped else ""),
                ]),
            )
        except Exception:
            pass
        await self.admin_log(
            actor,
            "take_all" if is_take else "give_all",
            f"amount={amount} ok={ok} fail={fail} skipped={skipped}",
        )
        lines = [
            f"✅ {verb} همگانی انجام شد.",
            f"مبلغ درخواستی هر کشور: {int(amount):+,}",
            f"موفق: {ok}",
            f"ناموفق: {fail}",
        ]
        if skipped:
            lines.append(f"بدون موجودی (رد شد): {skipped}")
        lines.append(f"جمع کل جابه‌جا شده: {int(total_moved):,}")
        return chr(10).join(lines)

    async def admin_give_to_player(self, actor: int, target_pid: int, amount: float) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        amount = float(amount)
        if amount <= 0:
            raise GameError("برای افزودن، مبلغ باید مثبت باشد")
        target_pid = int(target_pid)
        code = await self.resolve_country_for_player(target_pid)
        if not code:
            raise GameError(
                f"بازیکن {target_pid} کشور معتبری ندارد یا مالکیت کشور هم‌خوان نیست."
            )
        res = await self.adjust_treasury(
            code, amount, actor=actor, reason=f"give_to_player:{target_pid}"
        )
        try:
            await self.log_activity(
                "admin_grant",
                f"سازمان ملل {int(amount):,} به خزانه کشور شما افزود. موجودی: {int(res['after']):,}",
                code,
                target_pid,
            )
        except Exception:
            pass
        return "\n".join([
            f"✅ واریز موفق به بازیکن {target_pid}",
            f"کشور: {res['name_fa']} ({res['code']})",
            f"قبل: {int(res['before']):,}",
            f"واریز: +{int(amount):,}",
            f"موجودی جدید (از دیتابیس): {int(res['after']):,}",
        ])

    async def admin_take_from_player(self, actor: int, target_pid: int, amount: float) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        amount = float(amount)
        if amount <= 0:
            raise GameError("مبلغ باید مثبت باشد")
        target_pid = int(target_pid)
        code = await self.resolve_country_for_player(target_pid)
        if not code:
            raise GameError(f"بازیکن {target_pid} کشور معتبری ندارد.")
        res = await self.adjust_treasury(
            code, -amount, actor=actor, reason=f"take_from_player:{target_pid}"
        )
        return "\n".join([
            f"✅ برداشت موفق از بازیکن {target_pid}",
            f"کشور: {res['name_fa']} ({res['code']})",
            f"قبل: {int(res['before']):,}",
            f"برداشت: -{int(amount):,}",
            f"موجودی جدید: {int(res['after']):,}",
        ])


    async def full_reset(self, actor: int, confirm_phrase: str) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        if confirm_phrase.strip() != "ریست کامل جهان":
            raise GameError("عبارت تأیید نادرست است.")

        # Snapshot persistent cash: max(player.cash, live treasury) — never wipe money
        cash_map: dict[int, float] = {}
        try:
            for row in await self.db.fetch(
                "SELECT player_id, cash FROM ng_players"
            ) or []:
                try:
                    cash_map[int(row["player_id"])] = float(row.get("cash") or 0)
                except Exception:
                    pass
        except Exception:
            log.exception("full_reset load cash")
        try:
            for row in await self.db.fetch(
                "SELECT owner_player_id, treasury FROM ng_countries WHERE owner_player_id IS NOT NULL"
            ) or []:
                try:
                    pid = int(row["owner_player_id"])
                    treas = float(row.get("treasury") or 0)
                    cash_map[pid] = max(float(cash_map.get(pid) or 0), treas)
                except Exception:
                    pass
        except Exception:
            log.exception("full_reset treasury snapshot")

        # Persist snapshot into ng_players before wipe (best effort)
        for pid, amt in list(cash_map.items()):
            try:
                await self.set_player_cash(int(pid), float(amt))
            except Exception:
                log.exception("pre-reset set_player_cash %s", pid)

        saved_players = await self.db.fetch(
            "SELECT player_id, username, display_name, cash, is_banned, ban_reason FROM ng_players"
        )
        try:
            saved_refs = await self.db.fetch("SELECT * FROM ng_referrals")
        except Exception:
            saved_refs = []

        # Dissolve all alliances + free reserved groups BEFORE table wipe
        freed_groups = 0
        try:
            pool = getattr(self, "alliance_groups", None)
            if pool is not None:
                freed_groups = int(await pool.free_all_on_world_reset(getattr(self, "bot", None)) or 0)
        except Exception:
            log.exception("full_reset free alliance groups")
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            await self.db.execute(
                "UPDATE ng_alliances SET status='dissolved', treasury=0, dissolved_at=$1 WHERE status='active'",
                (now_iso,),
            )
        except Exception:
            log.exception("full_reset dissolve alliances")
        try:
            await self.db.execute("DELETE FROM ng_alliance_members")
        except Exception:
            pass
        try:
            await self.db.execute("DELETE FROM ng_alliance_tx")
        except Exception:
            pass

        tables = [
            "ng_cart","ng_market","ng_peace","ng_statements","ng_daily_payouts",
            "ng_activity","ng_admin_log","ng_buildings","ng_inventory","ng_players",
            "ng_workshop","ng_workshop_jobs","ng_npt_requests","ng_owner_inbox","ng_war_state",
            "ng_test_mode","ng_finance_ledger","ng_player_activity","ng_cyber_effects",
            "ng_referrals","ng_alliances","ng_alliance_members","ng_alliance_tx","ng_alliance_exits",
            "ng_player_flags","ng_country_control","ng_laws","ng_sanctions","ng_law_daily","ng_defense_hits",
            "ng_legendary_effects",
        ]
        async with self.db.transaction() as tx:
            for t in tables:
                try:
                    await tx.execute(f"DELETE FROM {t}")
                except Exception:
                    pass
            await tx.execute(
                "UPDATE ng_countries SET owner_player_id=NULL, treasury=0, daily_income=0, daily_expense=0, hp=1000, max_hp=1000, double_hp=0, is_destroyed=0, peace_penalty_until=NULL, claimed_at=NULL WHERE country_code<>$1",
                (UN_CODE,),
            )
            await tx.execute(
                "UPDATE ng_countries SET owner_player_id=$1, is_destroyed=0, treasury=200000000, hp=1000, max_hp=1000, double_hp=0 WHERE country_code=$2",
                (self.owner_id, UN_CODE),
            )
            now = datetime.now(timezone.utc).isoformat()
            await tx.execute(
                "UPDATE world_meta SET started_at=$1, reset_count=reset_count+1, war_enabled=1, nuclear_enabled=0 WHERE id=1",
                (now,),
            )
            for p in saved_players or []:
                try:
                    pid = int(p["player_id"])
                    # Prefer cash_map snapshot over possibly-stale row
                    cash = float(cash_map.get(pid, p.get("cash") or 0) or 0)
                    await tx.execute(
                        """
                        INSERT INTO ng_players (player_id, username, display_name, country_code, is_banned, ban_reason, cash, joined_at)
                        VALUES ($1,$2,$3,NULL,$4,$5,$6,$7)
                        """,
                        (
                            pid,
                            p.get("username"),
                            p.get("display_name"),
                            int(p.get("is_banned") or 0),
                            p.get("ban_reason"),
                            cash,
                            now,
                        ),
                    )
                except Exception:
                    log.exception("full_reset restore player")
            for r in saved_refs or []:
                try:
                    await tx.execute(
                        "INSERT INTO ng_referrals (referrer_id, invitee_id, code, created_at, rewarded) VALUES ($1,$2,$3,$4,$5)",
                        (
                            r.get("referrer_id"),
                            r.get("invitee_id"),
                            r.get("code"),
                            r.get("created_at"),
                            r.get("rewarded"),
                        ),
                    )
                except Exception:
                    pass

        # Re-apply cash after transaction (belt and suspenders)
        for pid, amt in cash_map.items():
            try:
                await self.set_player_cash(int(pid), float(amt))
            except Exception:
                log.exception("post-reset set_player_cash %s", pid)

        # Ensure pool groups free again (table not wiped)
        try:
            pool = getattr(self, "alliance_groups", None)
            if pool is not None:
                await pool.db.execute(
                    """
                    UPDATE ng_alliance_pool_groups
                    SET status='free', alliance_id=NULL, invite_link=NULL, assigned_at=NULL, last_error=NULL
                    """
                )
        except Exception:
            log.exception("post-reset force free groups")

        await self.admin_log(actor, "full_reset", f"world wiped keep cash+refs free_groups={freed_groups}")
        kept = sum(1 for v in cash_map.values() if float(v or 0) > 0)
        return (
            "✅ جهان ریست شد."
            + "\n"
            + f"• پول بازیکنان حفظ شد ({kept} نفر با موجودی > ۰)"
            + "\n"
            + "• با انتخاب کشور جدید، همان پول قبلی به خزانه می‌رود (نه سرمایه اولیه کشور)"
            + "\n"
            + "• همه اتحادها منحل شدند"
            + "\n"
            + f"• گروه‌های رزرو اتحاد آزاد شدند ({freed_groups})"
            + "\n"
            + "• دعوت‌ها حفظ شدند"
        )


    async def admin_log(self, actor: int, action: str, detail: str) -> None:
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_admin_log")
        await self.db.execute(
            "INSERT INTO ng_admin_log (id, actor_id, action, detail, created_at) VALUES ($1,$2,$3,$4,$5)",
            (int(nid["id"]), actor, action, detail, datetime.now(timezone.utc).isoformat()),
        )

    async def log_activity(self, kind: str, summary: str, country=None, player_id=None, meta=None):
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_activity")
        await self.db.execute(
            "INSERT INTO ng_activity (id, kind, country_code, player_id, summary, created_at, meta_json) VALUES ($1,$2,$3,$4,$5,$6,$7)",
            (
                int(nid["id"]), kind, country, player_id, summary[:500],
                datetime.now(timezone.utc).isoformat(),
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )

    async def notify_all_players(self, text: str) -> int:
        """DM every known player. Returns successful send count."""
        bot = getattr(self, "_bot_ref", None) or getattr(self, "bot", None)
        if not bot or not hasattr(bot, "send_message"):
            return 0
        body = str(text or "")[:3500]
        if not body:
            return 0
        n = 0
        try:
            rows = await self.db.fetch("SELECT player_id FROM ng_players")
        except Exception:
            log.exception("notify_all_players fetch")
            return 0
        for r in rows or []:
            try:
                await bot.send_message(int(r["player_id"]), body)
                n += 1
            except Exception:
                continue
        return n

    async def broadcast_log(self, kind: str, text: str) -> None:
        """Queue log; actual Bale send is done by bot layer if group configured."""
        meta = await self.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
        flags = self._default_logs()
        if meta and meta.get("log_flags_json"):
            try:
                flags.update(json.loads(meta["log_flags_json"]))
            except Exception:
                pass
        if not flags.get(kind, True):
            return
        # store as activity for group publisher
        await self.log_activity("group_" + kind, text)


    async def country_label(self, code: str | None) -> str:
        """Human-readable country name for UI (never raw codes like IR)."""
        if not code:
            return "نامشخص"
        if code == UN_CODE:
            return "🇺🇳 سازمان ملل"
        row = await self.db.fetchrow(
            "SELECT flag, name_fa FROM ng_countries WHERE country_code=$1", (code,)
        )
        if row:
            return f"{row.get('flag') or ''} {row['name_fa']}".strip()
        return str(code)

    async def country_name_only(self, code: str | None) -> str:
        if not code:
            return "نامشخص"
        row = await self.db.fetchrow(
            "SELECT name_fa FROM ng_countries WHERE country_code=$1", (code,)
        )
        return (row or {}).get("name_fa") or str(code)

    async def country_card(self, code: str) -> str:
        try:
            await self.expire_nuke_shields(code)
        except Exception:
            pass
        c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        if not c:
            return "کشور یافت نشد."
        npt = "عضو پیمان منع گسترش سلاح‌های هسته‌ای" if int(c["npt_member"]) else "غیرعضو پیمان منع گسترش"
        dbl = int(c.get("double_hp") or 0) == 1
        hp_line = f"❤️ سلامت: {int(float(c['hp']))}/{int(float(c['max_hp']))}"
        if dbl:
            hp_line += " ×۲"
        dbl_line = "جان ۲ برابر: فعال ✅" if dbl else "جان ۲ برابر: غیرفعال"
        parts = [
            f"{c.get('flag') or ''} {c['name_fa']}",
            f"👑 رهبر: {c['leader_fa']} ({c['leader_title_fa']})",
            f"🏙 پایتخت: {c['capital_fa']}",
            f"💵 پول: {c['currency_name_fa']}",
            f"💰 خزانه: {int(float(c['treasury'])):,}",
            # oil lines filled below after parts built
            f"📈 درآمد روزانه: {int(float(c['daily_income'])):,}",
            f"📉 هزینه روزانه: {int(float(c['daily_expense'])):,}",
            hp_line,
            f"🧬 {dbl_line}",
            f"☢ {npt}",
            f"بازیکن: {'دارد' if c.get('owner_player_id') else 'آزاد'}",
        ]
        try:
            from modules.ng.oil_resource import get_stock, daily_production_from_inventory
            stock = await get_stock(self.db, code)
            inv = await self.db.fetch(
                "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1",
                (code,),
            )
            daily_oil = daily_production_from_inventory(inv or [])
            parts.insert(-1, f"🛢 نفت ذخیره‌شده: {int(stock):,} بشکه")
            parts.insert(-1, f"🏭 تولید نفت روزانه: {int(daily_oil):,} بشکه")
        except Exception:
            log.exception("country_card oil")
        try:
            oid = c.get("owner_player_id")
            if oid:
                parts.append("")
                parts.append(await self.legendary.profile_items_text(int(oid)))
        except Exception:
            log.exception("country_card legendary")
        return "\n".join(parts)


    async def add_inventory(self, country_code: str, item_code: str, qty: float, tx=None) -> None:
        """Add stock; specialists grant 2 charges per purchased unit."""
        db = tx or self.db
        meta = self._cat.get(item_code) or eq.meta(item_code) or {}
        add = float(qty)
        if meta.get("consumption_type") == "specialist" or meta.get("category") == "specialist":
            add = float(qty) * eq.SPECIALIST_CHARGES_PER_UNIT
        inv = await db.fetchrow(
            "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
            (country_code, item_code),
        )
        if inv:
            await db.execute(
                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                (float(inv["quantity"]) + add, country_code, item_code),
            )
        else:
            await db.execute(
                "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                (country_code, item_code, add),
            )



    async def aid_oil(self, src: str, dst: str, barrels: float, pid: int) -> str:
        """Transfer oil barrels from src country to dst (aid)."""
        from modules.ng.oil_resource import get_stock, add_stock
        if src == dst:
            raise GameError("مبدا و مقصد یکسان است.")
        barrels = float(int(float(barrels)))
        if barrels <= 0:
            raise GameError("مقدار نفت نامعتبر است.")
        c = await self.db.fetchrow(
            "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
            (src,),
        )
        if not c or int(c.get("owner_player_id") or 0) != int(pid):
            raise GameError("مالکیت کشور مبدأ معتبر نیست.")
        d = await self.db.fetchrow(
            "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
            (dst,),
        )
        if not d or d.get("owner_player_id") is None:
            raise GameError("کشور مقصد معتبر نیست.")
        stock = await get_stock(self.db, src)
        if stock + 1e-9 < barrels:
            raise GameError(f"نفت کافی نیست. موجودی: {int(stock):,} بشکه")
        await add_stock(self.db, src, -barrels)
        await add_stock(self.db, dst, barrels)
        await self.log_activity(
            "aid_oil",
            f"کمک نفت {int(barrels):,} بشکه به {dst}",
            src,
            pid,
        )
        return (
            f"✅ کمک نفتی انجام شد\n"
            f"🛢 {int(barrels):,} بشکه\n"
            f"از {src} → {dst}"
        )

    async def trade_oil(

        self, seller_code: str, buyer_code: str, barrels: float, unit_price: float, seller_pid: int
    ) -> str:
        buyer = await self.db.fetchrow(
            "SELECT owner_player_id FROM ng_countries WHERE country_code=$1", (buyer_code,)
        )
        if not buyer or buyer.get("owner_player_id") is None:
            raise GameError("کشور خریدار معتبر نیست.")
        try:
            from modules.ng.oil_trade import execute_oil_trade
            import uuid
            msg = await execute_oil_trade(
                self.db,
                seller_code=seller_code,
                buyer_code=buyer_code,
                barrels=barrels,
                unit_price=unit_price,
                seller_pid=seller_pid,
                buyer_pid=int(buyer["owner_player_id"]),
                client_key=f"oil_{seller_pid}_{buyer_code}_{int(barrels)}_{uuid.uuid4().hex[:10]}",
            )
        except ValueError as e:
            raise GameError(str(e)) from e
        await self.log_activity(
            "oil_trade",
            f"فروش نفت {int(float(barrels))} به {buyer_code} @{int(float(unit_price))}",
            seller_code,
            seller_pid,
        )
        try:
            await self.sync_cash_from_country(seller_code)
            await self.sync_cash_from_country(buyer_code)
        except Exception:
            log.exception("sync after oil trade")
        return msg

    async def oil_panel_text(self, code: str) -> str:
        from modules.ng.oil_resource import get_stock, BASE_OIL_UNIT_PRICE
        stock = await get_stock(self.db, code)
        try:
            mult = await self.control.global_oil_price_mult()
        except Exception:
            mult = 1.0
        price = int(BASE_OIL_UNIT_PRICE * float(mult))
        return (
            f"🛢 پنل نفت — {code}\n\n"
            f"موجودی: {int(stock):,} بشکه\n"
            f"قیمت مرجع بازار: {price:,}\n"
            f"ضریب بازار: ×{float(mult):.2f}\n\n"
            "پالایشگاه نفت و میدان نفتی فقط بشکه می‌دهند (هر شب تهران).\nنفت خریداری‌شده در دارایی ذخیره می‌شود."
        )

    async def produce_oil_daily_all(self) -> int:
        """Idempotent daily oil production for all owned countries."""
        from modules.ng.oil_resource import produce_daily_for_country, ensure_tables
        await ensure_tables(self.db)
        countries = await self.db.fetch(
            "SELECT country_code FROM ng_countries WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=0"
        )
        n = 0
        for c in countries:
            code = c["country_code"]
            inv = await self.db.fetch(
                "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1 AND quantity>0",
                (code,),
            )
            produced = await produce_daily_for_country(self.db, code, inv)
            if produced > 0:
                n += 1
        return n

    async def inventory_text(self, code: str) -> str:
        from modules.ng.inventory_service import build_inventory_text
        oil = None
        try:
            from modules.ng.oil_resource import get_stock
            oil = await get_stock(self.db, code)
        except Exception:
            oil = None

        def _lookup(ic: str):
            meta = self._cat.get(ic)
            if meta:
                return meta
            try:
                return eq.meta(ic)
            except Exception:
                return None

        return await build_inventory_text(
            self.db, code, cat_lookup=_lookup, oil_stock=oil, cat_fa=CAT_FA if "CAT_FA" in globals() else None,
        )



    async def cart_set(self, pid: int, item: str, qty: float) -> str:
        meta = self._cat.get(item)
        if not meta:
            raise GameError("کالا یافت نشد")
        qty = float(qty)
        if qty <= 0:
            await self.db.execute(
                "DELETE FROM ng_cart WHERE player_id=$1 AND item_code=$2", (pid, item)
            )
            return f"🗑 {meta['name_fa']} از سبد حذف شد."
        qty = min(float(meta["max_per_order"]), qty)
        row = await self.db.fetchrow(
            "SELECT quantity FROM ng_cart WHERE player_id=$1 AND item_code=$2", (pid, item)
        )
        if row:
            await self.db.execute(
                "UPDATE ng_cart SET quantity=$1 WHERE player_id=$2 AND item_code=$3",
                (qty, pid, item),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_cart (player_id, item_code, quantity) VALUES ($1,$2,$3)",
                (pid, item, qty),
            )
        return f"✅ تعداد {meta['name_fa']} = {int(qty)}"

    async def market_cancel(self, listing_id: int, country: str) -> str:
        async with self.db.transaction() as tx:
            L = await tx.fetchrow(
                "SELECT * FROM ng_market WHERE id=$1 AND active=1 AND seller_country=$2",
                (listing_id, country),
            )
            if not L:
                raise GameError("آگهی یافت نشد")
            qty = float(L["quantity"])
            await tx.execute("UPDATE ng_market SET active=0 WHERE id=$1", (listing_id,))
            inv = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (country, L["item_code"]),
            )
            if inv:
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (float(inv["quantity"]) + qty, country, L["item_code"]),
                )
            else:
                await tx.execute(
                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                    (country, L["item_code"], qty),
                )
        return "✅ آگهی لغو و کالا به انبار برگشت."

    async def find_player(self, query: str) -> Optional[dict]:
        q = (query or "").strip().lstrip("@")
        if not q:
            return None
        if q.isdigit():
            return await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(q),))
        return await self.db.fetchrow(
            "SELECT * FROM ng_players WHERE lower(username)=lower($1)", (q,)
        )

    async def list_players(self, limit: int = 30) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ng_players ORDER BY last_seen_at DESC"
        )[:limit]

    async def ban_user(self, actor: int, query: str, reason: str = "") -> str:
        p = await self.find_player(query)
        if not p:
            raise GameError("بازیکن یافت نشد")
        return await self.ban(actor, int(p["player_id"]), reason)

    async def unban_user(self, actor: int, query: str) -> str:
        p = await self.find_player(query)
        if not p:
            raise GameError("بازیکن یافت نشد")
        return await self.unban(actor, int(p["player_id"]))

    async def admin_give_item(self, actor: int, code: str, item: str, qty: float) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        if item not in self._cat:
            raise GameError("کالا نامعتبر")
        qty = float(qty)
        inv = await self.db.fetchrow(
            "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
            (code, item),
        )
        if inv:
            await self.db.execute(
                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                (float(inv["quantity"]) + qty, code, item),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                (code, item, qty),
            )
        await self.recalc_income(code)
        await self.admin_log(actor, "give_item", f"{code} {item} {qty}")
        return "✅ تجهیزات اضافه شد."


    def _normalize_eq_name(self, s: str) -> str:
        s = str(s or "").strip().lower()
        s = s.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        for a, b in (
            ("\u200c", ""), ("‌", ""), ("ي", "ی"), ("ك", "ک"), ("ـ", ""),
            ("-", " "), ("_", " "), (".", " "), ("،", " "), (",", " "),
        ):
            s = s.replace(a, b)
        while "  " in s:
            s = s.replace("  ", " ")
        return s.strip()

    def resolve_equipment_name(self, raw_name: str) -> tuple[str | None, str]:
        """Map free-text Persian/English name to item_code. Returns (code|None, note)."""
        n = self._normalize_eq_name(raw_name)
        if not n:
            return None, "خالی"
        # explicit aliases (user-friendly)
        aliases = {
            "بی2": "a_b2", "بی 2": "a_b2", "b2": "a_b2", "b-2": "a_b2", "بمب افکن b2": "a_b2", "بمبافکن b2": "a_b2",
            "بی52": "a_b52", "بی 52": "a_b52", "b52": "a_b52", "b-52": "a_b52",
            "اف22": "a_f22", "اف 22": "a_f22", "f22": "a_f22", "f-22": "a_f22",
            "اف35": "a_f35", "اف 35": "a_f35", "f35": "a_f35", "f-35": "a_f35",
            "اف16": "a_f16", "اف 16": "a_f16", "f16": "a_f16", "f-16": "a_f16",
            "اف15": "a_f15", "f15": "a_f15", "f-15": "a_f15",
            "ناو جرالد فورد": "s_carrier", "جرالد فورد": "s_carrier", "ناو هواپیمابر": "s_carrier", "gerald ford": "s_carrier",
            "ناوچه رزمی": "s_frigate", "ناوچه": "s_frigate",
            "گشت دریایی": "s_patrol", "گشت ساحلی": "s_patrol", "گشتساحلی": "s_patrol",
            "پیاده نظام آلمان": "g_inf_de", "پیاده نظام المان": "g_inf_de", "پیادهنظام آلمان": "g_inf_de",
            "پیاده نظام امریکا": "g_inf_us", "پیاده نظام آمریکا": "g_inf_us", "پیادهنظام آمریکا": "g_inf_us",
            "پیاده نظام ایران": "g_inf_ir", "پیاده نظام روسیه": "g_inf_ru", "پیاده نظام سبک": "g_inf",
            "تانک خفن رندوم": "RANDOM_TANK", "تانک رندوم": "RANDOM_TANK", "تانک تصادفی": "RANDOM_TANK",
            "تانک آبرامز": "g_tank_abrams", "تانک تی90": "g_tank_t90", "تانک تی-90": "g_tank_t90",
            "بمب اتم": "nuke_bomb", "بمب اتمی": "nuke_bomb", "اتوم بمب": "nuke_bomb",
            "پالایشگاه نفت بزرگ": "b_refinery_l", "پالایشگاه بزرگ": "b_refinery_l",
            "پالایشگاه نفت": "b_refinery_m", "پالایشگاه عادی": "b_refinery_m", "پالایشگاه متوسط": "b_refinery_m",
            "پالایشگاه کوچک": "b_refinery_s",
            "معدن الماس": "res_rare", "الماس": "res_rare",
            "معدن طلا": "res_gold", "طلا": "res_gold",
            "مجتمع کشاورزی": "b_port_trade",  # closest productive infra if farm missing
            "نفت": "res_oil", "اورانیوم": "res_uranium",
        }
        if n in aliases:
            code = aliases[n]
            if code == "RANDOM_TANK":
                tanks = [c["item_code"] for c in self._cat.values() if "tank" in c["item_code"] or c["item_code"] == "g_armor"]
                if not tanks:
                    tanks = ["g_armor"]
                import random as _r
                return _r.choice(tanks), "تانک تصادفی"
            return code, self._cat.get(code, {}).get("name_fa", code)
        # contains match on aliases keys
        for key, code in sorted(aliases.items(), key=lambda x: -len(x[0])):
            if key in n or n in key:
                if code == "RANDOM_TANK":
                    tanks = [c["item_code"] for c in self._cat.values() if "tank" in c["item_code"] or c["item_code"] == "g_armor"]
                    import random as _r
                    return _r.choice(tanks or ["g_armor"]), "تانک تصادفی"
                return code, self._cat.get(code, {}).get("name_fa", code)
        # catalog name_fa / name_en / item_code fuzzy
        best = None
        best_score = 0
        for code, meta in self._cat.items():
            names = [
                self._normalize_eq_name(meta.get("name_fa") or ""),
                self._normalize_eq_name(meta.get("name_en") or ""),
                self._normalize_eq_name(code),
                self._normalize_eq_name((meta.get("name_en") or "").replace("-", " ")),
            ]
            for nm in names:
                if not nm:
                    continue
                if n == nm:
                    return code, meta.get("name_fa") or code
                if n in nm or nm in n:
                    score = len(nm)
                    if score > best_score:
                        best_score = score
                        best = code
        if best:
            return best, self._cat[best].get("name_fa") or best
        return None, "شناخته نشد"

    def parse_equipment_grant_text(self, text: str) -> tuple[list[tuple[str, float, str]], list[str]]:
        """Parse multiline grant text -> ([(item_code, qty, label)], unknown_lines)."""
        import re
        lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
        ok, bad = [], []
        for ln in lines:
            raw = ln.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
            m = re.match(r"^\s*(\d+(?:[.,]\d+)?)\s*(?:تا|x|×)?\s*(.+)$", raw, re.I)
            if m:
                qty = float(m.group(1).replace(",", "."))
                name = m.group(2).strip()
            else:
                qty = 1.0
                name = raw
            # strip leading "تا "
            name = re.sub(r"^(تا\s+)", "", name.strip())
            code, label = self.resolve_equipment_name(name)
            if not code or code not in self._cat:
                bad.append(ln)
                continue
            if qty <= 0 or qty > 100000:
                bad.append(ln + " (تعداد نامعتبر)")
                continue
            ok.append((code, qty, label))
        return ok, bad

    async def admin_grant_equipment_text(self, actor: int, target_player_id: int, text: str) -> str:
        """Owner grants many items to a player's country from free-form Persian text."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        target_player_id = int(target_player_id)
        code = await self.resolve_country_for_player(target_player_id)
        if not code:
            # fallback ng_players.country_code
            p = await self.db.fetchrow("SELECT country_code FROM ng_players WHERE player_id=$1", (target_player_id,))
            code = (p or {}).get("country_code")
        if not code:
            raise GameError("این بازیکن کشور فعال ندارد. اول کشور داشته باشد یا ریکاوری شود.")
        parsed, bad = self.parse_equipment_grant_text(text)
        if not parsed and bad:
            raise GameError("هیچ قلم معتبری پیدا نشد:\n- " + "\n- ".join(bad[:12]))
        added = []
        async with self.db.transaction() as tx:
            for item, qty, label in parsed:
                meta = self._cat.get(item) or {}
                inv = await tx.fetchrow(
                    "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                    (code, item),
                )
                if inv:
                    await tx.execute(
                        "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                        (float(inv["quantity"]) + float(qty), code, item),
                    )
                else:
                    await tx.execute(
                        "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                        (code, item, float(qty)),
                    )
                if int(meta.get("is_building") or 0):
                    now = datetime.now(timezone.utc).isoformat()
                    for _ in range(int(qty)):
                        nid = await tx.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_buildings")
                        await tx.execute(
                            "INSERT INTO ng_buildings (id, country_code, building_code, level, built_at, active) VALUES ($1,$2,$3,1,$4,1)",
                            (int(nid["id"]), code, item, now),
                        )
                added.append(f"• {label}: +{int(qty) if float(qty).is_integer() else qty}")
        try:
            await self.recalc_income(code)
        except Exception:
            log.exception("recalc after grant")
        await self.admin_log(int(actor), "grant_eq_text", f"player={target_player_id} country={code} n={len(parsed)}")
        cname = await self.country_label(code)
        msg = f"✅ تجهیزات به {cname} اضافه شد:\n" + "\n".join(added)
        if bad:
            msg += "\n\n⚠️ این خطوط شناخته نشدند:\n- " + "\n- ".join(bad[:12])
        return msg

    async def admin_take_item(self, actor: int, code: str, item: str, qty: float) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        qty = float(qty)
        inv = await self.db.fetchrow(
            "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
            (code, item),
        )
        have = float(inv["quantity"]) if inv else 0
        if have < qty:
            raise GameError("موجودی کافی نیست")
        await self.db.execute(
            "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
            (have - qty, code, item),
        )
        await self.recalc_income(code)
        await self.admin_log(actor, "take_item", f"{code} {item} {qty}")
        return "✅ تجهیزات برداشت شد."



    async def set_user_pending(self, pid: int, kind: str, data: dict | None = None) -> None:
        pid = int(pid)
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(data or {}, ensure_ascii=False)
        try:
            row = await self.db.fetchrow(
                "SELECT player_id FROM ng_user_pending WHERE player_id=$1", (pid,)
            )
            if row:
                await self.db.execute(
                    "UPDATE ng_user_pending SET kind=$1, data_json=$2, created_at=$3 WHERE player_id=$4",
                    (kind, payload, now, pid),
                )
            else:
                await self.db.execute(
                    "INSERT INTO ng_user_pending (player_id, kind, data_json, created_at) VALUES ($1,$2,$3,$4)",
                    (pid, kind, payload, now),
                )
        except Exception:
            log.exception("set_user_pending")
            # best-effort create table then retry once
            try:
                await self.db.execute(
                    """CREATE TABLE IF NOT EXISTS ng_user_pending (
                        player_id BIGINT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        data_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    )"""
                )
                await self.db.execute(
                    "INSERT INTO ng_user_pending (player_id, kind, data_json, created_at) VALUES ($1,$2,$3,$4)",
                    (pid, kind, payload, now),
                )
            except Exception:
                log.exception("set_user_pending retry")

    async def get_user_pending(self, pid: int) -> dict | None:
        pid = int(pid)
        try:
            row = await self.db.fetchrow(
                "SELECT kind, data_json, created_at FROM ng_user_pending WHERE player_id=$1",
                (pid,),
            )
            if not row:
                return None
            data = {}
            try:
                data = json.loads(row.get("data_json") or "{}")
            except Exception:
                data = {}
            out = {"kind": row.get("kind"), **(data if isinstance(data, dict) else {})}
            # expire after 30 minutes
            try:
                ts = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - ts).total_seconds() > 1800:
                    await self.clear_user_pending(pid)
                    return None
            except Exception:
                pass
            return out
        except Exception:
            log.exception("get_user_pending")
            return None

    async def clear_user_pending(self, pid: int) -> None:
        pid = int(pid)
        try:
            await self.db.execute("DELETE FROM ng_user_pending WHERE player_id=$1", (pid,))
        except Exception:
            log.exception("clear_user_pending")

    async def get_main_group(self) -> str:
        """Primary game group (config MAIN_GROUP). Statements always post here."""
        return str(self.group_id or "").strip()

    async def get_log_group(self) -> str:
        """Dedicated ADMIN log group only. Never falls back to main/public group.

        Returns empty string if unset — callers must use @wwadmin default.
        """
        if self.log_group_id and str(self.log_group_id).strip():
            lg = str(self.log_group_id).strip()
            main = str(self.group_id or "").strip()
            # refuse if misconfigured to main group
            if lg and lg != main and "warworld3" not in lg.lower().replace("@", ""):
                return lg
            return ""
        try:
            meta = await self.db.fetchrow(
                "SELECT log_group_id FROM world_meta WHERE id=1"
            )
            if meta and meta.get("log_group_id") is not None and str(meta.get("log_group_id")).strip():
                lg = str(meta.get("log_group_id")).strip()
                main = str(self.group_id or "").strip()
                if lg and lg != main and "warworld3" not in lg.lower().replace("@", ""):
                    self.log_group_id = lg
                    return lg
        except Exception:
            log.exception("get_log_group")
        return ""

    def format_log_group(self, ref: str | None = None) -> str:
        gref = (ref if ref is not None else (self.log_group_id or "")).strip()
        if not gref:
            return "تنظیم نشده (فقط گروه اصلی)"
        if gref.startswith("@"):
            return gref
        return "ID: " + gref

    def is_statement_log_kind(self, kind: str | None) -> bool:
        k = str(kind or "").lower()
        if not k:
            return False
        if k in ("group_pin_statement", "group_statement", "statement", "group_pin"):
            return True
        if "statement" in k:
            return True
        return False

    async def log_chat_targets(self, kind: str | None = None) -> list[str]:
        """Where a queued group log should be delivered.

        - Normal logs → only the dedicated log group (fallback: main).
        - Statements → BOTH main group and log group (deduped).
        """
        main = (await self.get_main_group()).strip()
        logg = (await self.get_log_group()).strip()
        out: list[str] = []

        def add(x: str) -> None:
            x = (x or "").strip()
            if x and x not in out:
                out.append(x)

        if self.is_statement_log_kind(kind):
            add(main)
            add(logg)
            return out
        # non-statement: preferred log group only
        if logg:
            add(logg)
        elif main:
            add(main)
        return out

    async def set_log_group(self, actor: int, raw: str) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک مجاز می‌تواند گروه لاگ را تغییر دهد.")
        ref = (raw or "").strip().replace(" ", "")
        for ch in ("\u200e", "\u200f", "\u200c", "\ufeff"):
            ref = ref.replace(ch, "")
        low = ref.lower()
        if "t.me/" in low or "ble.ir/" in low:
            part = ref.rstrip("/").split("/")[-1]
            if part.startswith("+"):
                raise GameError("لینک دعوت خصوصی پشتیبانی نمی‌شود. @یوزرنیم یا آیدی عددی بفرستید.")
            ref = part if part.startswith("@") else ("@" + part)
        if not ref:
            raise GameError("آیدی عددی یا @یوزرنیم گروه را بفرستید.")
        if ref.lstrip("-").isdigit():
            ref = str(int(ref))
        elif ref.startswith("@"):
            if len(ref) < 5:
                raise GameError("یوزرنیم گروه کوتاه است.")
            ref = "@" + ref.lstrip("@")
        else:
            if ref.replace("_", "").isalnum() and len(ref) >= 4:
                ref = "@" + ref
            else:
                raise GameError("فرمت نامعتبر. مثال: @warworld3 یا -1001234567890")
        try:
            await self.db.execute(
                "UPDATE world_meta SET log_group_id=$1 WHERE id=1",
                (ref,),
            )
        except Exception:
            # fallback older schema: store in main_group_id without touching runtime main group
            await self.db.execute(
                "UPDATE world_meta SET main_group_id=$1 WHERE id=1",
                (ref,),
            )
        old = str(self.log_group_id or "")
        self.log_group_id = ref
        try:
            await self.admin_log(actor, "set_log_group", f"{old} -> {ref}")
        except Exception:
            pass
        main = await self.get_main_group()
        return (
            "✅ گروه لاگ تنظیم شد.\n\n"
            f"گروه لاگ (همه لاگ‌ها): {self.format_log_group(ref)}\n"
            f"گروه اصلی (بیانیه‌ها هم اینجا می‌روند): {main or '—'}\n\n"
            "📌 لاگ‌های عادی فقط به گروه لاگ می‌روند.\n"
            "📢 بیانیه‌ها همزمان در گروه اصلی و گروه لاگ ارسال می‌شوند.\n"
            "⚠️ ربات باید در هر دو گروه عضو و ادمین باشد."
        )

    async def set_log_flag(self, actor: int, kind: str, enabled: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        meta = await self.db.fetchrow("SELECT log_flags_json FROM world_meta WHERE id=1")
        flags = self._default_logs()
        if meta and meta.get("log_flags_json"):
            try:
                flags.update(json.loads(meta["log_flags_json"]))
            except Exception:
                pass
        if kind not in flags:
            raise GameError("نوع لاگ نامعتبر")
        flags[kind] = bool(enabled)
        await self.db.execute(
            "UPDATE world_meta SET log_flags_json=$1 WHERE id=1",
            (json.dumps(flags, ensure_ascii=False),),
        )
        return f"لاگ «{kind}» {'روشن' if enabled else 'خاموش'} شد."

    async def get_log_flags(self) -> dict:
        meta = await self.db.fetchrow("SELECT log_flags_json FROM world_meta WHERE id=1")
        flags = self._default_logs()
        if meta and meta.get("log_flags_json"):
            try:
                flags.update(json.loads(meta["log_flags_json"]))
            except Exception:
                pass
        return flags

    async def pending_peace_for(self, country: str) -> list[dict]:
        return await self.db.fetch(
            """
            SELECT * FROM ng_peace
            WHERE status='pending' AND (country_a=$1 OR country_b=$1)
            ORDER BY id DESC
            """,
            (country,),
        )

    async def active_peace_for(self, country: str) -> list[dict]:
        rows = await self.db.fetch(
            "SELECT * FROM ng_peace WHERE status='active' AND (country_a=$1 OR country_b=$1)",
            (country,),
        )
        # expire if needed
        out = []
        for p in rows:
            if await self.at_peace(p["country_a"], p["country_b"]):
                out.append(p)
        return out

    async def peace_reject(self, peace_id: int, country: str) -> str:
        p = await self.db.fetchrow("SELECT * FROM ng_peace WHERE id=$1 AND status='pending'", (peace_id,))
        if not p:
            raise GameError("درخواست یافت نشد")
        if country not in (p["country_a"], p["country_b"]):
            raise GameError("دسترسی ندارید")
        await self.db.execute(
            "UPDATE ng_peace SET status='rejected' WHERE id=$1", (peace_id,)
        )
        return "درخواست صلح رد شد."

    async def discard_pending_group_logs(self) -> int:
        """Drop queued group_* logs without sending (used on bot startup)."""
        try:
            rows = await self.db.fetch(
                "SELECT id FROM ng_activity WHERE kind LIKE 'group_%'"
            )
        except Exception:
            log.exception("discard_pending_group_logs fetch")
            return 0
        n = 0
        for r in rows:
            try:
                await self.db.execute("DELETE FROM ng_activity WHERE id=$1", (r["id"],))
                n += 1
            except Exception:
                log.exception("discard group log id=%s", r.get("id"))
        return n

    async def pop_group_logs(self, limit: int = 20, *, since_iso: str | None = None) -> list[dict]:
        """Pop only fresh group_* logs. Never re-send backlog older than since_iso."""
        limit = max(1, min(50, int(limit)))
        try:
            if since_iso:
                rows = await self.db.fetch(
                    """
                    SELECT * FROM ng_activity
                    WHERE kind LIKE 'group_%' AND created_at >= $1
                    ORDER BY id ASC
                    """,
                    (since_iso,),
                )
            else:
                rows = await self.db.fetch(
                    "SELECT * FROM ng_activity WHERE kind LIKE 'group_%' ORDER BY id ASC"
                )
        except Exception:
            log.exception("pop_group_logs")
            return []
        rows = list(rows or [])[:limit]
        out = []
        for r in rows:
            try:
                await self.db.execute("DELETE FROM ng_activity WHERE id=$1", (r["id"],))
                out.append(r)
            except Exception:
                log.exception("pop_group_logs delete id=%s", r.get("id"))
        return out


    async def _reload_catalog_prices(self) -> None:
        """Sync in-memory catalog prices from DB (owner overrides)."""
        try:
            rows = await self.db.fetch("SELECT item_code, unit_price, name_fa, category, description_fa, max_per_order, power_score, daily_income, maintenance, is_building FROM ng_shop_catalog")
        except Exception:
            return
        for r in rows:
            code = r["item_code"]
            base = dict(self._cat.get(code) or {})
            base.update({
                "item_code": code,
                "unit_price": float(r["unit_price"]),
                "name_fa": r.get("name_fa") or base.get("name_fa") or code,
                "category": r.get("category") or base.get("category") or "misc",
                "description_fa": r.get("description_fa") or base.get("description_fa") or "",
                "max_per_order": float(r.get("max_per_order") or base.get("max_per_order") or 10),
                "power_score": float(r.get("power_score") or base.get("power_score") or 0),
                "daily_income": float(r.get("daily_income") or base.get("daily_income") or 0),
                "maintenance": float(r.get("maintenance") or base.get("maintenance") or 0),
                "is_building": int(r.get("is_building") or base.get("is_building") or 0),
            })
            self._cat[code] = base

    def shop_item_label(self, item_code: str, name_fa: str) -> str:
        try:
            from modules.ng.catalog import NEW_ITEM_CODES
            if item_code in NEW_ITEM_CODES:
                return f"🆕 {name_fa} (جدید)"
        except Exception:
            pass
        return name_fa

    async def get_shop_discount_pct(self) -> float:
        """Global shop discount %. Catalog base prices are never mutated."""
        try:
            row = await self.db.fetchrow(
                "SELECT value FROM ng_bot_settings WHERE key=$1", ("shop_discount_pct",)
            )
            val = (row["value"] if row else "0") or "0"
            return max(0.0, min(70.0, float(val)))
        except Exception:
            return 0.0

    async def _write_setting_raw(self, key: str, value: str) -> None:
        """Persist setting without min-length checks used for message texts."""
        await self.ensure_bot_settings_table()
        value = str(value)
        row = await self.db.fetchrow("SELECT key FROM ng_bot_settings WHERE key=$1", (key,))
        if row:
            await self.db.execute(
                "UPDATE ng_bot_settings SET value=$1 WHERE key=$2", (value, key)
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_bot_settings (key, value) VALUES ($1,$2)", (key, value)
            )

    async def set_shop_discount(self, actor: int, pct: float) -> str:
        """Single global runtime discount 0 or 1..70. Catalog base prices never mutated."""
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        pct = float(pct)
        if pct < 0 or pct > 70:
            raise GameError("درصد تخفیف باید بین ۰ تا ۷۰ باشد.")
        pct = int(round(pct))
        if pct != 0 and pct < 1:
            raise GameError("حداقل تخفیف ۱٪ است (یا ۰ برای خاموش).")
        await self._write_setting_raw("shop_discount_pct", str(int(pct)))
        if pct <= 0:
            await self.admin_log(actor, "shop_discount", "off")
            return (
                "✅ تخفیف سراسری فروشگاه خاموش شد."
                + "\n"
                + "همه کالاها دوباره با قیمت پایه (بدون تخفیف) محاسبه می‌شوند."
            )
        await self.admin_log(actor, "shop_discount", f"{int(pct)}%")
        notice = (
            f"🏷 مدیریت {int(pct)}٪ تخفیف روی تمام آیتم‌های فروشگاه گذاشت.\n"
            f"می‌توانید در فروشگاه ببینید."
        )
        try:
            await self.broadcast_log("shop", notice)
        except Exception:
            log.exception("discount group log")
        dm_n = 0
        try:
            dm_n = await self.notify_all_players(notice)
        except Exception:
            log.exception("discount dm")
        return (
            f"✅ تخفیف سراسری {int(pct)}٪ فعال شد.\n"
            f"قیمت خرید برای همه بازیکنان کاهش یافت.\n"
            f"پیام برای {dm_n} بازیکن در پیوی ارسال شد."
        )


    async def ensure_nuke_shield_meta(self) -> None:
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_nuke_shield_meta (
                    country_code TEXT PRIMARY KEY,
                    expires_at TEXT,
                    last_buy_at TEXT
                )
                """
            )
        except Exception:
            log.exception("ensure nuke shield meta")

    async def expire_nuke_shields(self, country_code: str | None = None) -> int:
        """Remove expired anti-nuke units (12h lifetime). Returns removed qty total."""
        await self.ensure_nuke_shield_meta()
        now = datetime.now(timezone.utc)
        removed = 0
        try:
            if country_code:
                rows = await self.db.fetch(
                    "SELECT country_code, expires_at FROM ng_nuke_shield_meta WHERE country_code=$1",
                    (country_code,),
                )
            else:
                rows = await self.db.fetch("SELECT country_code, expires_at FROM ng_nuke_shield_meta")
        except Exception:
            return 0
        for r in rows or []:
            exp = r.get("expires_at")
            if not exp:
                continue
            try:
                exp_dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
            except Exception:
                continue
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt > now:
                continue
            code = r["country_code"]
            try:
                inv = await self.db.fetchrow(
                    "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='d_nuke_shield'",
                    (code,),
                )
                q = float((inv or {}).get("quantity") or 0)
                if q > 0:
                    removed += int(q)
                await self.db.execute(
                    "DELETE FROM ng_inventory WHERE country_code=$1 AND item_code='d_nuke_shield'",
                    (code,),
                )
                await self.db.execute(
                    "DELETE FROM ng_nuke_shield_meta WHERE country_code=$1", (code,),
                )
                try:
                    await self.db.execute(
                        "DELETE FROM ng_nuke_shield_wear WHERE country_code=$1", (code,),
                    )
                except Exception:
                    pass
            except Exception:
                log.exception("expire shield %s", code)
        return removed

    async def register_nuke_shield_buy(self, country_code: str) -> None:
        """After successful buy of 1 shield: set 12h expiry and 24h buy cooldown."""
        await self.ensure_nuke_shield_meta()
        now = datetime.now(timezone.utc)
        exp = (now + timedelta(hours=12)).isoformat()
        last = now.isoformat()
        row = await self.db.fetchrow(
            "SELECT country_code FROM ng_nuke_shield_meta WHERE country_code=$1",
            (country_code,),
        )
        if row:
            await self.db.execute(
                "UPDATE ng_nuke_shield_meta SET expires_at=$1, last_buy_at=$2 WHERE country_code=$3",
                (exp, last, country_code),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_nuke_shield_meta (country_code, expires_at, last_buy_at) VALUES ($1,$2,$3)",
                (country_code, exp, last),
            )

    async def assert_can_buy_nuke_shield(self, country_code: str, qty: float) -> None:
        await self.ensure_nuke_shield_meta()
        await self.expire_nuke_shields(country_code)
        if float(qty) > 1:
            raise GameError("حداکثر ۱ ضد اتم در هر خرید.")
        row = await self.db.fetchrow(
            "SELECT last_buy_at FROM ng_nuke_shield_meta WHERE country_code=$1",
            (country_code,),
        )
        last = (row or {}).get("last_buy_at")
        if last:
            try:
                last_dt = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - last_dt < timedelta(hours=24):
                    raise GameError("در هر ۲۴ ساعت فقط ۱ ضد اتم می‌توانید بخرید.")
            except GameError:
                raise
            except Exception:
                pass

    async def wipe_all_nuke_shields(self, actor: int) -> str:
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        await self.ensure_nuke_shield_meta()
        n = 0
        try:
            rows = await self.db.fetch(
                "SELECT country_code, quantity FROM ng_inventory WHERE item_code='d_nuke_shield' AND quantity>0"
            )
            for r in rows or []:
                n += int(float(r.get("quantity") or 0))
            await self.db.execute("DELETE FROM ng_inventory WHERE item_code='d_nuke_shield'")
            await self.db.execute("DELETE FROM ng_nuke_shield_meta")
            try:
                await self.db.execute("DELETE FROM ng_nuke_shield_wear")
            except Exception:
                pass
        except Exception:
            log.exception("wipe shields")
            raise GameError("حذف ضداتمی‌ها ناموفق بود")
        await self.admin_log(int(actor), "wipe_nuke_shields", str(n))
        return f"✅ تمام ضداتمی‌ها حذف شد. تعداد واحد پاک‌شده: {n}"

    async def set_item_unit_price(self, actor: int, item_code: str, price: float) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        item_code = (item_code or "").strip()
        price = float(price)
        if price < 0:
            raise GameError("قیمت نمی‌تواند منفی باشد.")
        if price > 10_000_000_000:
            raise GameError("قیمت بیش از حد بزرگ است.")
        row = await self.db.fetchrow(
            "SELECT * FROM ng_shop_catalog WHERE item_code=$1", (item_code,)
        )
        if not row:
            raise GameError("آیتم در فروشگاه یافت نشد.")
        await self.db.execute(
            "UPDATE ng_shop_catalog SET unit_price=$1 WHERE item_code=$2",
            (price, item_code),
        )
        if item_code in self._cat:
            self._cat[item_code] = {**self._cat[item_code], "unit_price": price}
        else:
            await self._reload_catalog_prices()
        await self.admin_log(actor, "shop_price", f"{item_code}={int(price)}")
        name = row.get("name_fa") or item_code
        return f"✅ قیمت «{name}» ثبت شد: {int(price):,}"

    async def list_catalog_by_category(self, category: str | None = None) -> list[dict]:
        try:
            await self.ensure_shop_catalog()
        except Exception:
            log.exception("list_catalog ensure")
        await self._reload_catalog_prices()
        if category:
            rows = await self.db.fetch(
                "SELECT * FROM ng_shop_catalog WHERE category=$1 ORDER BY name_fa",
                (category,),
            )
        else:
            rows = await self.db.fetch(
                "SELECT * FROM ng_shop_catalog ORDER BY category, name_fa"
            )
        disc = await self.get_shop_discount_pct()
        out = []
        seen = set()
        for r in rows or []:
            code = str(r.get("item_code") or "")
            seen.add(code)
            base = float(r["unit_price"])
            eff = base * (1.0 - disc / 100.0) if disc else base
            out.append({**dict(r), "unit_price": base, "price_eff": eff, "discount_pct": disc})
        # Fallback: merge any CATALOG items missing from DB (so NEW items always show)
        try:
            from modules.ng.catalog import CATALOG, NEW_ITEM_CODES
            for c in CATALOG:
                if category and str(c.get("category") or "") != str(category):
                    continue
                code = c.get("item_code")
                if not code or code in seen:
                    continue
                base = float(c.get("unit_price") or 0)
                eff = base * (1.0 - disc / 100.0) if disc else base
                out.append({
                    **dict(c),
                    "unit_price": base,
                    "price_eff": eff,
                    "discount_pct": disc,
                })
                seen.add(code)
            out.sort(key=lambda x: (0 if x.get("item_code") in NEW_ITEM_CODES else 1, x.get("name_fa") or ""))
        except Exception:
            log.exception("list_catalog merge")
        return out

    async def world_status_text(self, *, for_owner: bool = False) -> str:
        """Always live stats from DB — never hardcoded totals."""
        # heal owned-but-destroyed flags only (non-destructive)
        try:
            await self.db.execute(
                """
                UPDATE ng_countries
                SET is_destroyed=0
                WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=1
                """
            )
        except Exception:
            pass

        meta = await self.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
        rows = await self.db.fetch("SELECT * FROM ng_countries")

        banned_ids = set()
        try:
            for b in await self.db.fetch(
                "SELECT player_id FROM ng_players WHERE COALESCE(is_banned,0)=1"
            ):
                banned_ids.add(int(b["player_id"]))
        except Exception:
            pass

        countries_all = []
        groups_all = []
        un_row = None
        for r in rows:
            code = r.get("country_code")
            if code == UN_CODE:
                un_row = r
                continue
            et = str(r.get("entity_type") or "country")
            if et == "group":
                groups_all.append(r)
            else:
                countries_all.append(r)

        def _alive(r):
            return int(r.get("is_destroyed") or 0) == 0

        def _valid_owner(r):
            if not _alive(r):
                return False
            oid = r.get("owner_player_id")
            if oid is None:
                return False
            try:
                oid = int(oid)
            except Exception:
                return False
            if oid in banned_ids:
                return False
            return True

        def _free(r):
            if not _alive(r):
                return False
            oid = r.get("owner_player_id")
            if oid is None:
                return True
            try:
                return int(oid) in banned_ids
            except Exception:
                return False

        total_countries = sum(1 for c in countries_all if _alive(c))
        owned_countries = sum(1 for c in countries_all if _valid_owner(c))
        free_countries = sum(1 for c in countries_all if _free(c))

        total_groups = sum(1 for c in groups_all if _alive(c))
        owned_groups = sum(1 for c in groups_all if _valid_owner(c))
        free_groups = sum(1 for c in groups_all if _free(c))

        # active players = distinct valid owners of alive non-UN entities
        owner_set = set()
        for c in countries_all + groups_all:
            if _valid_owner(c):
                owner_set.add(int(c["owner_player_id"]))
        active_players = len(owner_set)

        war = "فعال ⚔️" if meta and int(meta.get("war_enabled") or 0) else "غیرفعال 🕊"
        nuke = "فعال" if meta and int(meta.get("nuclear_enabled") or 0) else "غیرفعال"
        started = (meta or {}).get("started_at") or "—"
        try:
            dt = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            started_fa = dt.astimezone(TEHRAN).strftime("%Y/%m/%d %H:%M")
        except Exception:
            started_fa = str(started)[:19]

        un_line = ""
        if for_owner:
            if un_row and un_row.get("owner_player_id"):
                un_line = "🇺🇳 سازمان ملل: فعال (تحت مالک)"
            else:
                un_line = "🇺🇳 سازمان ملل: بدون مالک"

        lines = [
            "🌍 گزارش وضعیت جهان",
            "",
            "━━━━━━━━━━━━━━",
            "🗺 اطلاعات جهان",
            f"👥 کشورهای زنده: {total_countries}",
            f"🟢 کشورهای دارای رهبر: {owned_countries}",
            f"⚪ کشورهای آزاد: {free_countries}",
            f"🏴 گروهک‌های زنده: {total_groups}",
            f"🟢 گروهک دارای رهبر: {owned_groups}",
            f"⚪ گروهک آزاد: {free_groups}",
            f"👤 بازیکنان با کشور/گروهک فعال: {active_players}",
            f"⚔️ وضعیت جنگ: {war}",
            f"☢ سیستم هسته‌ای: {nuke}",
        ]
        if un_line:
            lines.append(un_line)
        lines += [
            "",
            "━━━━━━━━━━━━━━",
            "📊 وضعیت کلی",
            f"🔄 تعداد بازنشانی‌ها: {int((meta or {}).get('reset_count') or 0)}",
            f"🕒 آغاز جهان (تهران): {started_fa}",
        ]
        return chr(10).join(lines)

    async def economy_card(self, code: str) -> str:
        c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        if not c:
            return "کشور یافت نشد"
        try:
            ctrl = await self.control.ensure_control(code)
            base = float(ctrl["base_daily_income"])
            mod = await self.control.income_modifier(code)
            law_b = await self.control.law_income_bonus(code)
            sat = float(ctrl["satisfaction"])
        except Exception:
            base, mod, law_b, sat = float(getattr(self, "daily_income_base", 70_000_000.0)), 1.0, 0.0, 70.0
        net = float(c["daily_income"]) - float(c["daily_expense"])
        est = (base + law_b + net) * mod
        title = await self.country_label(code)
        lines = [
            f"🏛 وضعیت اقتصادی {title}",
            "",
            "━━━━━━━━━━━━━━",
            "💰 خزانه کل:",
            f"{int(float(c['treasury'])):,} {c.get('currency_name_fa') or ''}",
            "",
            f"📈 درآمد ساختمان‌ها: {int(float(c['daily_income'])):,}",
            f"📉 هزینه نگهداری: {int(float(c['daily_expense'])):,}",
            f"🏛 درآمد پایه: {int(base):,}",
            f"📜 پاداش قوانین: {int(law_b):,}",
            f"⚙️ ضریب شرایط: {mod:.2f}",
            f"⚖️ برآورد خالص روزانه: {int(est):,}",
            "",
            # oil filled next
            f"❤️ سلامت: {int(float(c['hp']))}/{int(float(c['max_hp']))}",
            f"😊 رضایت مردم: {sat:.0f}/100",
        ]
        try:
            from modules.ng.oil_resource import get_stock, daily_production_from_inventory
            stock = await get_stock(self.db, code)
            inv = await self.db.fetch(
                "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1",
                (code,),
            )
            daily_oil = daily_production_from_inventory(inv or [])
            lines.insert(-3, f"🛢 نفت ذخیره‌شده: {int(stock):,} بشکه")
            lines.insert(-3, f"🏭 تولید نفت روزانه: {int(daily_oil):,} بشکه (پالایشگاه/میدان نفتی)")
            lines.insert(-3, "")
        except Exception:
            log.exception("economy_card oil")
        return "\n".join(lines)


    DEFAULT_START = (
        "🕹 به جنگ جهانی خوش آمدید\n"
        "نسل جدید — مدیریت کشور، اقتصاد، دیپلماسی و جنگ\n"
        "از دکمه‌های پایین برای شروع استفاده کنید."
    )
    DEFAULT_ABOUT = (
        "📖 درباره جنگ جهانی\n\n"
        "یک بازی چندنفره کشور‌داری با اقتصاد درون‌بازی، تجارت، صلح و جنگ انتزاعی.\n"
        "تمام عملیات با دکمه انجام می‌شود.\n"
        "سازمان ملل توسط مالک بازی مدیریت می‌شود."
    )

    # Workshop balance (server-side)
    WS_MAX_LEVEL = 10
    WS_UPGRADE_BASE = 2_000_000
    WS_URANIUM_BASE_COST = 500_000
    WS_URANIUM_BASE_AMOUNT = 10
    WS_URANIUM_BASE_MINUTES = 30
    WS_RESEARCH_BASE_COST = 800_000
    WS_RESEARCH_BASE_POINTS = 1
    WS_RESEARCH_BASE_MINUTES = 45

    async def _seed_bot_settings(self) -> None:
        defaults = {
            "start_message": self.DEFAULT_START,
            "about_message": self.DEFAULT_ABOUT,
            "attack_cooldown_sec": "30",
            "nuke_cooldown_sec": "60",
        }
        for k, v in defaults.items():
            row = await self.db.fetchrow("SELECT key FROM ng_bot_settings WHERE key=$1", (k,))
            if not row:
                await self.db.execute(
                    "INSERT INTO ng_bot_settings (key, value) VALUES ($1,$2)", (k, v)
                )


    async def get_setting(self, key: str, default: str = "") -> str:
        row = await self.db.fetchrow("SELECT value FROM ng_bot_settings WHERE key=$1", (key,))
        return (row["value"] if row else default) or default

    async def set_setting(self, actor: int, key: str, value: str) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        value = (value or "").strip()
        short_ok = {
            "shop_discount_pct", "war_enabled", "nuclear_enabled",
            "log_level", "daily_paid_date",
        }
        if key not in short_ok:
            if len(value) < 3:
                raise GameError("متن خیلی کوتاه است.")
            if len(value) > 3500:
                raise GameError("متن خیلی بلند است.")
        elif len(value) > 3500:
            raise GameError("متن خیلی بلند است.")
        row = await self.db.fetchrow("SELECT key FROM ng_bot_settings WHERE key=$1", (key,))
        if row:
            await self.db.execute(
                "UPDATE ng_bot_settings SET value=$1 WHERE key=$2", (value, key)
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_bot_settings (key, value) VALUES ($1,$2)", (key, value)
            )
        await self.admin_log(actor, "set_setting", key)
        await self.log_activity("admin", f"تغییر تنظیم {key}", player_id=actor)
        return "✅ متن ذخیره شد."

    async def reset_setting(self, actor: int, key: str) -> str:
        if key == "start_message":
            return await self.set_setting(actor, key, self.DEFAULT_START)
        if key == "about_message":
            return await self.set_setting(actor, key, self.DEFAULT_ABOUT)
        raise GameError("کلید نامعتبر")

    async def ensure_workshop(self, code: str) -> dict:
        row = await self.db.fetchrow("SELECT * FROM ng_workshop WHERE country_code=$1", (code,))
        if not row:
            await self.db.execute(
                "INSERT INTO ng_workshop (country_code, level, tech_level) VALUES ($1,1,0)",
                (code,),
            )
            row = await self.db.fetchrow("SELECT * FROM ng_workshop WHERE country_code=$1", (code,))
        return row

    def _workshop_upgrade_cost(self, level: int) -> float:
        # steep curve: base * level^2.2
        return float(self.WS_UPGRADE_BASE) * (float(level) ** 2.2)

    async def workshop_status(self, code: str) -> str:
        await self.complete_due_jobs(code)
        ws = await self.ensure_workshop(code)
        c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        jobs = await self.db.fetch(
            "SELECT * FROM ng_workshop_jobs WHERE country_code=$1 AND status='running' ORDER BY id",
            (code,),
        )
        level = int(ws["level"])
        tech = int(ws["tech_level"])
        next_cost = self._workshop_upgrade_cost(level)
        lines = [
            "🏭 کارگاه ملی",
            f"سطح کارگاه: {level}/{self.WS_MAX_LEVEL}",
            f"سطح فناوری صلح‌آمیز: {tech}",
            f"هزینه ارتقا بعدی: {int(next_cost):,}",
            f"NPT: {'عضو' if int(c['npt_member']) else 'غیرعضو'}",
            "",
        ]
        if jobs:
            lines.append("⏳ عملیات در حال انجام:")
            for j in jobs:
                lines.append(
                    f"• {j['job_type']} تا {j['finishes_at']} | مقدار {int(float(j['amount']))}"
                )
        else:
            lines.append("عملیات فعالی ندارید.")
        inv_u = await self.db.fetchrow(
            "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='res_uranium'",
            (code,),
        )
        lines.append(f"\n📦 اورانیوم انبار: {int(float((inv_u or {}).get('quantity') or 0))} واحد")
        return "\n".join(lines)

    async def workshop_upgrade(self, code: str, pid: int) -> str:
        async with self.db.transaction() as tx:
            ws = await tx.fetchrow("SELECT * FROM ng_workshop WHERE country_code=$1", (code,))
            if not ws:
                await tx.execute(
                    "INSERT INTO ng_workshop (country_code, level, tech_level) VALUES ($1,1,0)",
                    (code,),
                )
                level = 1
            else:
                level = int(ws["level"])
            if level >= self.WS_MAX_LEVEL:
                raise GameError("کارگاه به حداکثر سطح رسیده است.")
            cost = self._workshop_upgrade_cost(level)
            c = await tx.fetchrow(
                "SELECT treasury FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (code, pid),
            )
            if not c:
                raise GameError("مالکیت معتبر نیست.")
            if float(c["treasury"]) < cost:
                raise GameError("موجودی خزانه برای ارتقا کافی نیست.")
            now = datetime.now(timezone.utc).isoformat()
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(c["treasury"]) - cost, code),
            )
            await tx.execute(
                "UPDATE ng_workshop SET level=$1, upgraded_at=$2 WHERE country_code=$3",
                (level + 1, now, code),
            )
        await self.log_activity("workshop", f"ارتقای کارگاه به سطح {level+1}", code, pid)
        await self.admin_log(pid, "workshop_upgrade", f"{code}->{level+1}")
        return f"✅ کارگاه به سطح {level+1} ارتقا یافت.\nهزینه: {int(cost):,}"

    async def _has_item(self, tx_or_db, code: str, item: str, min_q: float = 1) -> bool:
        inv = await tx_or_db.fetchrow(
            "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
            (code, item),
        )
        return bool(inv and float(inv["quantity"]) >= min_q)

    async def _has_any_refinery(self, tx, code: str) -> bool:
        """Accept any shop refinery variant + legacy codes."""
        codes = (
            "b_refinery",
            "b_refinery_s",
            "b_refinery_m",
            "b_refinery_l",
            "b_oil_field",
        )
        for ic in codes:
            inv = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (code, ic),
            )
            if inv and float(inv.get("quantity") or 0) >= 1:
                return True
            b = await tx.fetchrow(
                "SELECT id FROM ng_buildings WHERE country_code=$1 AND building_code=$2 AND COALESCE(active,1)=1",
                (code, ic),
            )
            if b:
                return True
        invs = await tx.fetch(
            "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1 AND quantity>0",
            (code,),
        )
        for r in invs:
            if "refinery" in str(r["item_code"]).lower() and float(r.get("quantity") or 0) >= 1:
                return True
        return False

    async def start_uranium_job(self, code: str, pid: int) -> str:
        """Peaceful uranium feedstock production — requires refinery."""
        await self.complete_due_jobs(code)
        async with self.db.transaction() as tx:
            # only one uranium job at a time
            running = await tx.fetchrow(
                "SELECT id FROM ng_workshop_jobs WHERE country_code=$1 AND job_type='uranium' AND status='running'",
                (code,),
            )
            if running:
                raise GameError("یک عملیات تولید اورانیوم در حال اجرا است.")
            if not await self._has_any_refinery(tx, code):
                raise GameError(
                    "برای تولید اورانیوم به پالایشگاه نیاز دارید "
                    "(کوچک / متوسط / بزرگ از فروشگاه زیرساخت)."
                )
            ws = await tx.fetchrow("SELECT * FROM ng_workshop WHERE country_code=$1", (code,))
            if not ws:
                await tx.execute(
                    "INSERT INTO ng_workshop (country_code, level, tech_level) VALUES ($1,1,0)", (code,)
                )
                level = 1
            else:
                level = int(ws["level"])
            cost = self.WS_URANIUM_BASE_COST / (1 + 0.08 * (level - 1))
            amount = self.WS_URANIUM_BASE_AMOUNT * (1 + 0.15 * (level - 1))
            minutes = max(5, self.WS_URANIUM_BASE_MINUTES / (1 + 0.1 * (level - 1)))
            c = await tx.fetchrow(
                "SELECT treasury FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (code, pid),
            )
            if not c or float(c["treasury"]) < cost:
                raise GameError("موجودی خزانه برای شروع تولید کافی نیست.")
            now = datetime.now(timezone.utc)
            instant = await self.is_test_mode(pid)
            fin = now if instant else now + timedelta(minutes=minutes)
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(c["treasury"]) - cost, code),
            )
            nid = await tx.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_workshop_jobs")
            await tx.execute(
                """
                INSERT INTO ng_workshop_jobs (id, country_code, job_type, started_at, finishes_at, cost, amount, status)
                VALUES ($1,$2,'uranium',$3,$4,$5,$6,'running')
                """,
                (int(nid["id"]), code, now.isoformat(), fin.isoformat(), cost, amount),
            )
        await self.complete_due_jobs(code)
        await self.log_activity("workshop", f"شروع تولید اورانیوم ×{amount:.0f}", code, pid)
        if instant:
            return f"✅ (تست) تولید اورانیوم فوری انجام شد — {amount:.0f} واحد"
        return (
            f"✅ تولید اورانیوم شروع شد\n"
            f"هزینه: {int(cost):,}\nمقدار: {amount:.0f} واحد\nمدت تقریبی: {minutes:.0f} دقیقه"
        )

    async def start_research_job(self, code: str, pid: int) -> str:
        await self.complete_due_jobs(code)
        async with self.db.transaction() as tx:
            running = await tx.fetchrow(
                "SELECT id FROM ng_workshop_jobs WHERE country_code=$1 AND job_type='research' AND status='running'",
                (code,),
            )
            if running:
                raise GameError("یک پروژه تحقیقاتی در حال اجرا است.")
            inv = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='sp_scientist'",
                (code,),
            )
            if not inv or float(inv["quantity"]) < 1:
                raise GameError("برای توسعه فناوری به متخصص هسته‌ای (دانشمند) نیاز دارید.")
            ws = await tx.fetchrow("SELECT * FROM ng_workshop WHERE country_code=$1", (code,))
            if not ws:
                await tx.execute(
                    "INSERT INTO ng_workshop (country_code, level, tech_level) VALUES ($1,1,0)", (code,)
                )
                level, tech = 1, 0
            else:
                level, tech = int(ws["level"]), int(ws["tech_level"])
            c = await tx.fetchrow(
                "SELECT treasury, npt_member FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (code, pid),
            )
            if not c:
                raise GameError("مالکیت معتبر نیست.")
            # NPT members can research peaceful tech but slower/cheaper energy path
            npt = int(c["npt_member"] or 0) == 1
            cost = self.WS_RESEARCH_BASE_COST * (1 + 0.2 * tech) / (1 + 0.05 * (level - 1))
            if npt:
                cost *= 0.9
            points = self.WS_RESEARCH_BASE_POINTS * (1 + 0.1 * (level - 1))
            minutes = max(5, self.WS_RESEARCH_BASE_MINUTES * (1 + 0.15 * tech) / (1 + 0.08 * (level - 1)))
            if float(c["treasury"]) < cost:
                raise GameError("موجودی خزانه کافی نیست.")
            now = datetime.now(timezone.utc)
            instant = await self.is_test_mode(pid)
            fin = now if instant else now + timedelta(minutes=minutes)
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(c["treasury"]) - cost, code),
            )
            nid = await tx.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_workshop_jobs")
            await tx.execute(
                """
                INSERT INTO ng_workshop_jobs (id, country_code, job_type, started_at, finishes_at, cost, amount, status)
                VALUES ($1,$2,'research',$3,$4,$5,$6,'running')
                """,
                (int(nid["id"]), code, now.isoformat(), fin.isoformat(), cost, points),
            )
        await self.complete_due_jobs(code)
        await self.log_activity("workshop", f"شروع تحقیق فناوری سطح+{points:.0f}", code, pid)
        if instant:
            return f"✅ (تست) تحقیق فوری: +{points:.0f} سطح فناوری"
        return (
            f"✅ تحقیق فناوری صلح‌آمیز شروع شد\n"
            f"هزینه: {int(cost):,}\nپیشرفت: +{points:.0f} سطح\nمدت: {minutes:.0f} دقیقه"
        )

    async def complete_due_jobs(self, code: str | None = None) -> int:
        """Finish jobs whose time has passed; idempotent."""
        now = datetime.now(timezone.utc)
        if code:
            jobs = await self.db.fetch(
                "SELECT * FROM ng_workshop_jobs WHERE status='running' AND country_code=$1",
                (code,),
            )
        else:
            jobs = await self.db.fetch(
                "SELECT * FROM ng_workshop_jobs WHERE status='running'"
            )
        n = 0
        for j in jobs:
            try:
                fin = datetime.fromisoformat(str(j["finishes_at"]).replace("Z", "+00:00"))
                if fin.tzinfo is None:
                    fin = fin.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if now < fin:
                continue
            async with self.db.transaction() as tx:
                still = await tx.fetchrow(
                    "SELECT * FROM ng_workshop_jobs WHERE id=$1 AND status='running'",
                    (j["id"],),
                )
                if not still:
                    continue
                cc = still["country_code"]
                if still["job_type"] == "uranium":
                    inv = await tx.fetchrow(
                        "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='res_uranium'",
                        (cc,),
                    )
                    q = float(still["amount"])
                    if inv:
                        await tx.execute(
                            "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code='res_uranium'",
                            (float(inv["quantity"]) + q, cc),
                        )
                    else:
                        await tx.execute(
                            "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,'res_uranium',$2)",
                            (cc, q),
                        )
                elif still["job_type"] == "research":
                    ws = await tx.fetchrow("SELECT tech_level FROM ng_workshop WHERE country_code=$1", (cc,))
                    if not ws:
                        await tx.execute(
                            "INSERT INTO ng_workshop (country_code, level, tech_level) VALUES ($1,1,$2)",
                            (cc, int(float(still["amount"]))),
                        )
                    else:
                        await tx.execute(
                            "UPDATE ng_workshop SET tech_level=$1 WHERE country_code=$2",
                            (int(ws["tech_level"]) + int(float(still["amount"])), cc),
                        )
                await tx.execute(
                    "UPDATE ng_workshop_jobs SET status='done' WHERE id=$1 AND status='running'",
                    (j["id"],),
                )
            n += 1
            await self.log_activity("workshop", f"اتمام {j['job_type']} مقدار {j['amount']}", j["country_code"])
        return n

    async def request_npt_change(self, code: str, pid: int, request_type: str) -> str:
        if request_type not in ("join", "leave"):
            raise GameError("نوع درخواست نامعتبر")
        if await self.is_group(code):
            raise GameError("گروهک‌ها امکان عضویت یا درخواست NPT ندارند.")
        c = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
            (code, pid),
        )
        if not c:
            raise GameError("مالکیت معتبر نیست.")
        is_member = int(c["npt_member"] or 0) == 1
        if request_type == "join" and is_member:
            raise GameError("کشور هم‌اکنون عضو NPT است.")
        if request_type == "leave" and not is_member:
            raise GameError("کشور عضو NPT نیست.")
        pending = await self.db.fetchrow(
            "SELECT id FROM ng_npt_requests WHERE country_code=$1 AND status='pending'",
            (code,),
        )
        if pending:
            raise GameError("یک درخواست NPT در انتظار بررسی دارید.")
        now = datetime.now(timezone.utc).isoformat()
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_npt_requests")
        rid = int(nid["id"])
        await self.db.execute(
            """
            INSERT INTO ng_npt_requests (id, country_code, player_id, request_type, status, created_at)
            VALUES ($1,$2,$3,$4,'pending',$5)
            """,
            (rid, code, pid, request_type, now),
        )
        label = "عضویت در NPT" if request_type == "join" else "خروج از NPT"
        cname = c.get("name_fa") or code
        body = (
            f"☢ درخواست {label}\n"
            f"کشور: {cname}\n"
            f"بازیکن: {pid}\n"
            f"شناسه درخواست: #{rid}\n"
            f"زمان: {now}"
        )
        await self._owner_inbox("npt", rid, f"درخواست NPT — {cname}", body)
        await self.log_activity("npt", f"درخواست {label}", code, pid)
        # group + owner PVs
        await self.broadcast_log("admin", f"☢ {cname} درخواست «{label}» ثبت کرد (#{rid}).")
        try:
            owners = await self.all_owner_ids()
        except Exception:
            owners = [self.owner_id] if self.owner_id else []
        for oid in owners:
            if not oid:
                continue
            try:
                await self.log_activity(
                    "dm_notice",
                    f"{body}\n\nاز پنل مالک → درخواست‌های NPT بررسی کنید.\nتأیید: ng:nptok:{rid} | رد: ng:nptno:{rid}",
                    code,
                    int(oid),
                )
            except Exception:
                log.exception("npt owner dm %s", oid)
        # Away mode: auto-approve NPT join/leave
        try:
            if await self.get_owner_away():
                try:
                    auto_msg = await self.review_npt(rid, True, int(self.owner_id))
                    return (
                        f"✅ درخواست {label} ثبت و به‌خاطر حالت «در دسترس نیستم» خودکار تأیید شد."
                        + chr(10) + str(auto_msg)
                    )
                except Exception:
                    log.exception("away auto npt")
        except Exception:
            log.exception("away npt check")

        return f"✅ درخواست «{label}» ثبت شد و برای مالک ارسال گردید."

    async def review_npt(self, request_id: int, approve: bool, actor: int) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک می‌تواند تصمیم بگیرد.")
        async with self.db.transaction() as tx:
            r = await tx.fetchrow(
                "SELECT * FROM ng_npt_requests WHERE id=$1 AND status='pending'", (request_id,)
            )
            if not r:
                raise GameError("درخواست یافت نشد یا قبلاً بررسی شده است.")
            now = datetime.now(timezone.utc).isoformat()
            status = "approved" if approve else "rejected"
            await tx.execute(
                "UPDATE ng_npt_requests SET status=$1, reviewed_at=$2, reviewer_id=$3 WHERE id=$4 AND status='pending'",
                (status, now, actor, request_id),
            )
            if approve:
                new_val = 1 if r["request_type"] == "join" else 0
                await tx.execute(
                    "UPDATE ng_countries SET npt_member=$1 WHERE country_code=$2",
                    (new_val, r["country_code"]),
                )
        label = "عضویت" if r["request_type"] == "join" else "خروج"
        cname = await self.country_name_only(r["country_code"])
        target_pid = int(r.get("player_id") or 0)
        if approve:
            await self.log_activity("npt", f"تأیید {label} NPT", r["country_code"], actor)
            await self.admin_log(actor, "npt_approve", f"{r['country_code']} {label}")
            msg_g = f"✅ درخواست {label} NPT کشور «{cname}» تأیید شد."
            await self.broadcast_log("admin", msg_g)
            if target_pid:
                await self.log_activity(
                    "dm_notice",
                    f"✅ درخواست {label} NPT شما برای «{cname}» تأیید شد.",
                    r["country_code"],
                    target_pid,
                )
            return f"✅ درخواست {label} NPT برای {cname} تأیید شد."
        await self.admin_log(actor, "npt_reject", f"{r['country_code']} {label}")
        msg_g = f"❌ درخواست {label} NPT کشور «{cname}» رد شد."
        await self.broadcast_log("admin", msg_g)
        if target_pid:
            await self.log_activity(
                "dm_notice",
                f"❌ درخواست {label} NPT شما برای «{cname}» رد شد.",
                r["country_code"],
                target_pid,
            )
        return f"درخواست {label} NPT رد شد. وضعیت قبلی حفظ شد."

    async def _owner_inbox(self, kind: str, ref_id: int, title: str, body: str) -> None:
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_owner_inbox")
        await self.db.execute(
            """
            INSERT INTO ng_owner_inbox (id, kind, ref_id, title, body, created_at, delivered)
            VALUES ($1,$2,$3,$4,$5,$6,0)
            """,
            (
                int(nid["id"]),
                kind,
                ref_id,
                title,
                body,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    async def pop_owner_inbox(self, limit: int = 10) -> list[dict]:
        rows = await self.db.fetch(
            "SELECT * FROM ng_owner_inbox WHERE delivered=0 ORDER BY id ASC"
        )
        rows = rows[:limit]
        for r in rows:
            await self.db.execute(
                "UPDATE ng_owner_inbox SET delivered=1 WHERE id=$1", (r["id"],)
            )
        return rows

    async def pending_npt_list(self) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ng_npt_requests WHERE status='pending' ORDER BY id DESC"
        )

    async def pending_statements_list(self) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ng_statements WHERE status='pending' ORDER BY id DESC"
        )


    async def _seed_membership(self) -> None:
        row = await self.db.fetchrow("SELECT id FROM ng_membership_cfg WHERE id=1")
        if not row:
            await self.db.execute(
                "INSERT INTO ng_membership_cfg (id, force_enabled) VALUES (1,1)"
            )
        exists = await self.db.fetchrow(
            "SELECT id FROM ng_forced_chats WHERE chat_id=$1", ("@warworld3",)
        )
        if not exists:
            nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_forced_chats")
            await self.db.execute(
                """
                INSERT INTO ng_forced_chats (id, chat_id, title, invite_link, kind, active)
                VALUES ($1,$2,$3,$4,'group',1)
                """,
                (int(nid["id"]), "@warworld3", "WORLD WAR", "https://ble.ir/warworld3"),
            )

    # ---------- test mode ----------
    async def is_test_mode(self, pid: int) -> bool:
        row = await self.db.fetchrow(
            "SELECT active FROM ng_test_mode WHERE player_id=$1", (pid,)
        )
        return bool(row and int(row.get("active") or 0) == 1)

    async def is_test_active_for_country(self, code: str) -> bool:
        c = await self.db.fetchrow(
            "SELECT owner_player_id FROM ng_countries WHERE country_code=$1", (code,)
        )
        if not c or not c.get("owner_player_id"):
            return False
        return await self.is_test_mode(int(c["owner_player_id"]))

    async def is_test_mode_player_country(self, code: str) -> bool:
        return await self.is_test_active_for_country(code)

    async def enable_test_mode(self, actor: int) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        code = await self.player_country(actor)
        if not code:
            raise GameError("ابتدا یک کشور انتخاب کنید تا Snapshot گرفته شود.")
        existing = await self.db.fetchrow(
            "SELECT active FROM ng_test_mode WHERE player_id=$1", (actor,)
        )
        if existing and int(existing.get("active") or 0) == 1:
            raise GameError("حالت تست از قبل فعال است.")
        # snapshot real state
        c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        inv = await self.db.fetch(
            "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1", (code,)
        )
        ws = await self.db.fetchrow("SELECT * FROM ng_workshop WHERE country_code=$1", (code,))
        war = await self.db.fetchrow("SELECT * FROM ng_war_state WHERE country_code=$1", (code,))
        snap = {
            "country_code": code,
            "country": {
                "treasury": float(c["treasury"]),
                "hp": float(c["hp"]),
                "daily_income": float(c["daily_income"]),
                "daily_expense": float(c["daily_expense"]),
            },
            "inventory": [{"item_code": r["item_code"], "quantity": float(r["quantity"])} for r in inv],
            "workshop": dict(ws) if ws else None,
            "war_state": dict(war) if war else None,
        }
        now = datetime.now(timezone.utc).isoformat()
        if existing:
            await self.db.execute(
                "UPDATE ng_test_mode SET active=1, snapshot_json=$1, activated_at=$2 WHERE player_id=$3",
                (json.dumps(snap, ensure_ascii=False), now, actor),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_test_mode (player_id, active, snapshot_json, activated_at) VALUES ($1,1,$2,$3)",
                (actor, json.dumps(snap, ensure_ascii=False), now),
            )
        # grant test resources (does not touch other players)
        await self.db.execute(
            "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
            (999_999_999.0, code),
        )
        for item, qty in (
            ("g_inf", 500),
            ("g_armor", 100),
            ("a_fight", 50),
            ("s_patrol", 50),
            ("d_sam", 50),
            ("sp_scientist", 20),
            ("b_refinery_s", 1),
        ):
            inv_r = await self.db.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (code, item),
            )
            if inv_r:
                await self.db.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (float(inv_r["quantity"]) + qty, code, item),
                )
            else:
                await self.db.execute(
                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                    (code, item, qty),
                )
        await self.db.execute(
            "DELETE FROM ng_war_state WHERE country_code=$1", (code,)
        )
        await self.admin_log(actor, "test_on", code)
        return "✅ حالت تست فعال شد. منابع آزمایشی فقط روی کشور شما اعمال شد. با خاموش کردن، وضعیت واقعی برمی‌گردد."

    async def disable_test_mode(self, actor: int) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        row = await self.db.fetchrow(
            "SELECT * FROM ng_test_mode WHERE player_id=$1 AND active=1", (actor,)
        )
        if not row:
            raise GameError("حالت تست فعال نیست.")
        snap = json.loads(row["snapshot_json"] or "{}")
        code = snap.get("country_code") or await self.player_country(actor)
        if not code:
            await self.db.execute(
                "UPDATE ng_test_mode SET active=0 WHERE player_id=$1", (actor,)
            )
            return "حالت تست خاموش شد (کشور یافت نشد)."
        async with self.db.transaction() as tx:
            country = snap.get("country") or {}
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1, hp=$2, daily_income=$3, daily_expense=$4 WHERE country_code=$5",
                (
                    float(country.get("treasury") or 0),
                    float(country.get("hp") or 1000),
                    float(country.get("daily_income") or 0),
                    float(country.get("daily_expense") or 0),
                    code,
                ),
            )
            await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (code,))
            for r in snap.get("inventory") or []:
                await tx.execute(
                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                    (code, r["item_code"], float(r["quantity"])),
                )
            await tx.execute(
                "UPDATE ng_test_mode SET active=0 WHERE player_id=$1", (actor,)
            )
        await self.recalc_income(code)
        await self.admin_log(actor, "test_off", code)
        return "✅ حالت تست خاموش شد. موجودی واقعی از Snapshot بازیابی شد."

    # ---------- forced membership ----------
    async def membership_enabled(self) -> bool:
        row = await self.db.fetchrow("SELECT force_enabled FROM ng_membership_cfg WHERE id=1")
        return bool(row and int(row.get("force_enabled") or 0) == 1)

    async def set_membership_enabled(self, actor: int, enabled: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.db.execute(
            "UPDATE ng_membership_cfg SET force_enabled=$1 WHERE id=1",
            (1 if enabled else 0,),
        )
        return "عضویت اجباری فعال شد." if enabled else "عضویت اجباری خاموش شد."

    async def list_forced_chats(self) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ng_forced_chats ORDER BY id"
        )

    def _normalize_chat_ref(self, raw: str) -> str:
        ref = (raw or "").strip().replace(" ", "")
        for ch in ("\u200e", "\u200f", "\u200c", "\ufeff"):
            ref = ref.replace(ch, "")
        low = ref.lower()
        if "t.me/" in low or "ble.ir/" in low:
            part = ref.rstrip("/").split("/")[-1]
            if part.startswith("+"):
                raise GameError("لینک دعوت خصوصی پشتیبانی نمی‌شود. @یوزرنیم یا آیدی عددی بفرستید.")
            ref = part if part.startswith("@") else ("@" + part)
        if not ref:
            raise GameError("آیدی عددی یا @یوزرنیم را بفرستید.")
        if ref.lstrip("-").isdigit():
            return str(int(ref))
        if ref.startswith("@"):
            if len(ref) < 5:
                raise GameError("یوزرنیم کوتاه است.")
            return "@" + ref.lstrip("@")
        if ref.replace("_", "").isalnum() and len(ref) >= 4:
            return "@" + ref
        raise GameError("فرمت نامعتبر. مثال: @warworld3 یا -1001234567890")

    async def _probe_bot_admin(self, bot, chat_ref: str) -> tuple[str, str, str, str]:
        """Return (chat_id, title, kind, invite_link). Raises GameError if bot not admin when bot is provided."""
        title = chat_ref
        kind = "group"
        invite = ""
        resolved = chat_ref
        if bot is None:
            if chat_ref.startswith("@"):
                invite = "https://ble.ir/" + chat_ref.lstrip("@")
            return resolved, title, kind, invite
        try:
            chat = None
            if hasattr(bot, "get_chat"):
                candidates = [chat_ref]
                if chat_ref.startswith("@"):
                    candidates.append(chat_ref[1:])
                for cid in candidates:
                    try:
                        chat = await bot.get_chat(cid)
                        if chat is not None:
                            break
                    except Exception:
                        continue
            if chat is not None:
                cid_val = getattr(chat, "id", None)
                if cid_val is not None:
                    resolved = str(cid_val)
                title = (
                    getattr(chat, "title", None)
                    or getattr(chat, "full_name", None)
                    or getattr(chat, "username", None)
                    or chat_ref
                )
                uname = getattr(chat, "username", None)
                if uname:
                    invite = "https://ble.ir/" + str(uname).lstrip("@")
                ctype = str(getattr(chat, "type", None) or getattr(chat, "chat_type", None) or "").lower()
                if "channel" in ctype:
                    kind = "channel"
                else:
                    kind = "group"
        except Exception as e:
            log.warning("get_chat force membership failed: %s", e)

        try:
            me = None
            if hasattr(bot, "get_me"):
                me = await bot.get_me()
            bot_id = getattr(me, "id", None) if me is not None else None
            if bot_id is None:
                raise GameError("شناسه ربات مشخص نشد.")
            if not hasattr(bot, "get_chat_member"):
                raise GameError("API بررسی عضویت در دسترس نیست.")
            member = None
            for cid in (resolved, chat_ref, str(chat_ref).lstrip("@")):
                try:
                    member = await bot.get_chat_member(cid, bot_id)
                    if member is not None:
                        break
                except Exception:
                    continue
            if member is None:
                raise GameError(
                    "ربات در این گروه/کانال پیدا نشد. ابتدا ربات را عضو کنید و ادمین بگذارید."
                )
            st = str(getattr(member, "status", None) or getattr(member, "member_status", None) or "").lower()
            is_admin = bool(getattr(member, "is_chat_admin", False)) or st in (
                "administrator", "creator", "owner", "admin"
            )
            if not is_admin:
                raise GameError(
                    "ربات عضو است ولی ادمین نیست. برای بررسی عضویت کاربران، ربات باید ادمین باشد."
                )
        except GameError:
            raise
        except Exception as e:
            log.warning("bot admin probe failed (soft allow): %s", e)
            # Soft-allow: still register so owner is not stuck with silent/no feedback path

        if not invite and str(chat_ref).startswith("@"):
            invite = "https://ble.ir/" + str(chat_ref).lstrip("@")
        return str(resolved), str(title), kind, invite or ""

    async def add_forced_chat(self, actor: int, chat_id: str, title: str = "", link: str = "", kind: str = "group", bot=None) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        ref = self._normalize_chat_ref(chat_id)
        resolved, title2, kind2, invite = await self._probe_bot_admin(bot, ref)
        title = (title or title2 or ref).strip()
        link = (link or invite or "").strip()
        if kind not in ("group", "channel"):
            kind = kind2 if kind2 in ("group", "channel") else "group"
        store_id = resolved if str(resolved).lstrip("-").isdigit() else ref
        exists = await self.db.fetchrow(
            "SELECT id FROM ng_forced_chats WHERE chat_id=$1 OR chat_id=$2",
            (store_id, ref),
        )
        if exists:
            await self.db.execute(
                "UPDATE ng_forced_chats SET title=$1, invite_link=$2, kind=$3, active=1, chat_id=$4 WHERE id=$5",
                (title, link, kind, store_id, int(exists["id"])),
            )
            await self.admin_log(actor, "force_update", store_id)
            return f"✅ به‌روزرسانی شد: {title} ({'کانال' if kind == 'channel' else 'گروه'})\nشناسه: {store_id}"
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_forced_chats")
        await self.db.execute(
            """
            INSERT INTO ng_forced_chats (id, chat_id, title, invite_link, kind, active)
            VALUES ($1,$2,$3,$4,$5,1)
            """,
            (int(nid["id"]), store_id, title, link, kind),
        )
        await self.admin_log(actor, "force_add", store_id)
        return f"✅ اضافه شد: {title} ({'کانال' if kind == 'channel' else 'گروه'})\nشناسه: {store_id}"

    async def remove_forced_chat(self, actor: int, chat_pk: int) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.db.execute("DELETE FROM ng_forced_chats WHERE id=$1", (chat_pk,))
        return "حذف شد."

    async def toggle_forced_chat(self, actor: int, chat_pk: int, active: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.db.execute(
            "UPDATE ng_forced_chats SET active=$1 WHERE id=$2",
            (1 if active else 0, chat_pk),
        )
        return "به‌روز شد."

    async def active_forced_chats(self) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ng_forced_chats WHERE active=1"
        )


    # ---------- membership verify ----------
    async def membership_cache_ok(self, pid: int, chat_id: str, max_age_hours: float = 3) -> bool:
        row = await self.db.fetchrow(
            "SELECT verified_at FROM ng_member_cache WHERE player_id=$1 AND chat_id=$2",
            (pid, chat_id),
        )
        if not row:
            return False
        try:
            ts = datetime.fromisoformat(str(row["verified_at"]).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - ts).total_seconds() < max_age_hours * 3600
        except Exception:
            return False

    async def membership_cache_clear(self, pid: int, chat_id: str | None = None) -> None:
        try:
            if chat_id:
                await self.db.execute(
                    "DELETE FROM ng_member_cache WHERE player_id=$1 AND chat_id=$2",
                    (pid, chat_id),
                )
            else:
                await self.db.execute(
                    "DELETE FROM ng_member_cache WHERE player_id=$1",
                    (pid,),
                )
        except Exception:
            log.exception("membership_cache_clear")

    async def membership_cache_set(self, pid: int, chat_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        row = await self.db.fetchrow(
            "SELECT player_id FROM ng_member_cache WHERE player_id=$1 AND chat_id=$2",
            (pid, chat_id),
        )
        if row:
            await self.db.execute(
                "UPDATE ng_member_cache SET verified_at=$1 WHERE player_id=$2 AND chat_id=$3",
                (now, pid, chat_id),
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_member_cache (player_id, chat_id, verified_at) VALUES ($1,$2,$3)",
                (pid, chat_id, now),
            )

    async def verify_membership(self, bot, pid: int, chat_id: str, *, force: bool = False) -> tuple[bool, str]:
        """Returns (is_member, detail). detail: member|not_member|api_error|cache

        Cache is trusted for up to 3 hours unless force=True (manual confirm).
        """
        if not force and await self.membership_cache_ok(pid, chat_id, max_age_hours=3):
            return True, "cache"
        if bot is None:
            return False, "api_error"
        candidates = [chat_id]
        if isinstance(chat_id, str) and chat_id.startswith("@"):
            candidates.append(chat_id[1:])
        last_err = None
        for cid in candidates:
            try:
                if not hasattr(bot, "get_chat_member"):
                    return False, "api_error"
                m = await bot.get_chat_member(cid, pid)
                if m is None:
                    last_err = "none"
                    continue
                # preferred flag
                if getattr(m, "is_member", None) is True:
                    await self.membership_cache_set(pid, chat_id)
                    return True, "is_member"
                if getattr(m, "is_member", None) is False:
                    await self.membership_cache_clear(pid, chat_id)
                    return False, "not_member"
                st = str(getattr(m, "status", "") or "").lower()
                if st in ("member", "administrator", "creator", "owner"):
                    await self.membership_cache_set(pid, chat_id)
                    return True, st
                if st in ("left", "kicked"):
                    await self.membership_cache_clear(pid, chat_id)
                    return False, st
                if st == "restricted":
                    # restricted users may still be in chat
                    await self.membership_cache_set(pid, chat_id)
                    return True, st
                last_err = st or "unknown"
            except Exception as e:
                last_err = str(e)
                log.warning("get_chat_member fail chat=%s user=%s err=%s", cid, pid, e)
                continue
        if last_err in ("none", "left", "kicked", "not_member"):
            return False, "not_member"
        return False, "api_error"

    # ---------- atom bomb craft ----------
    BOMB_URANIUM_COST = 25  # units of res_uranium or res_uranium_90 (90 counts as 2x)
    BOMB_MONEY_COST = 15_000_000

    async def craft_atom_bomb(self, code: str, pid: int) -> str:
        """Build abstract game atom bomb from uranium + money."""
        instant = await self.is_test_mode(pid)
        async with self.db.transaction() as tx:
            c = await tx.fetchrow(
                "SELECT treasury FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (code, pid),
            )
            if not c:
                raise GameError("مالکیت معتبر نیست.")
            money_cost = 0 if instant else self.BOMB_MONEY_COST
            if float(c["treasury"]) < money_cost:
                raise GameError(f"برای ساخت بمب اتم به {int(self.BOMB_MONEY_COST):,} پول نیاز است.")
            # uranium pool: res_uranium counts 1, res_uranium_90 counts 2
            u = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='res_uranium'",
                (code,),
            )
            u90 = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='res_uranium_90'",
                (code,),
            )
            q_u = float(u["quantity"]) if u else 0.0
            q_90 = float(u90["quantity"]) if u90 else 0.0
            need = 0 if instant else float(self.BOMB_URANIUM_COST)
            points = q_u + q_90 * 2
            if points < need:
                raise GameError(
                    f"اورانیوم کافی نیست. نیاز: {int(need)} واحد "
                    f"(اورانیوم معمولی=۱، اورانیوم ۹۰٪=۲). موجودی امتیاز: {points:.0f}"
                )
            # consume uranium
            remain = need
            take90 = min(q_90, remain / 2)
            # prefer consuming whole units of 90
            take90 = min(q_90, (remain + 1) // 2) if remain else 0
            # simpler: consume 90 first
            take90 = 0.0
            while remain > 0 and q_90 > 0:
                q_90 -= 1
                take90 += 1
                remain -= 2
            if remain < 0:
                remain = 0
            take_u = min(q_u, remain)
            remain -= take_u
            if remain > 0 and not instant:
                raise GameError("اورانیوم کافی نیست.")
            if u90:
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code='res_uranium_90'",
                    (q_90, code),
                )
            if u:
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code='res_uranium'",
                    (q_u - take_u, code),
                )
            if money_cost:
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (float(c["treasury"]) - money_cost, code),
                )
            inv_b = await tx.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='nuke_bomb'",
                (code,),
            )
            if inv_b:
                await tx.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code='nuke_bomb'",
                    (float(inv_b["quantity"]) + 1, code),
                )
            else:
                await tx.execute(
                    "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,'nuke_bomb',1)",
                    (code,),
                )
        await self.log_activity("workshop", "ساخت بمب اتم بازی", code, pid)
        if instant:
            return "✅ (تست) بمب اتم فوری ساخته شد و به انبار اضافه شد."
        return (
            f"✅ بمب اتم ساخته شد.\\n"
            f"هزینه پول: {int(self.BOMB_MONEY_COST):,}\\n"
            f"مصرف اورانیوم: {int(self.BOMB_URANIUM_COST)} واحد معادل"
        )


    async def count_atom_bombs(self, code: str) -> float:
        total = 0.0
        for ic in ATOM_BOMB_CODES:
            row = await self.db.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (code, ic),
            )
            if row:
                total += float(row["quantity"] or 0)
        return total

    async def consume_atom_bomb(self, code: str, tx=None) -> None:
        """Consume 1 bomb from either shop or workshop item code."""
        db = tx or self.db
        for ic in ATOM_BOMB_CODES:
            row = await db.fetchrow(
                "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                (code, ic),
            )
            if not row:
                continue
            q = float(row["quantity"] or 0)
            if q < 1:
                continue
            left = q - 1.0
            if left <= 0:
                await db.execute(
                    "DELETE FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                    (code, ic),
                )
            else:
                await db.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (left, code, ic),
                )
            return
        raise GameError("بمب اتم در انبار ندارید. از فروشگاه (هسته‌ای) بخرید یا در کارگاه بسازید.")

    async def attack_nuclear(self, attacker: str, defender: str, pid: int) -> str:
        destroyed = False
        damage = 0.0
        new_hp = 0.0
        pct = 0.0
        shield_note = ""
        un_atk = self.is_un_force(attacker, pid)
        hack_atk = self.is_hacker_force(attacker, pid)
        free_atk = un_atk or hack_atk
        # Legendary system removed — no immunity / lock checks
        """Abstract nuclear strike: consumes 1 bomb, deals 25-35% max_hp damage."""
        meta = await self.db.fetchrow("SELECT * FROM world_meta WHERE id=1")
        if not free_atk and meta and int(meta.get("war_enabled") or 0) != 1:
            raise GameError("جنگ توسط سازمان ملل بسته شده است.")
        if not free_atk and meta and int(meta.get("nuclear_enabled") or 0) != 1:
            raise GameError("قابلیت هسته‌ای بازی توسط سازمان ملل غیرفعال است. از /panel آن را فعال کنید.")
        if not free_atk and await self.at_peace(attacker, defender):
            raise GameError("پیمان صلح فعال است؛ حمله ممکن نیست.")
        if not free_atk:
            try:
                ma = await self.alliances.member_of(attacker)
                md = await self.alliances.member_of(defender)
                if ma and md and int(ma.get("alliance_id") or 0) == int(md.get("alliance_id") or 0):
                    raise GameError("⚠️ شما با این کشور هم‌پیمان هستید و نمی‌توانید به آن حمله کنید.")
            except GameError:
                raise
            except Exception:
                log.exception("alliance nuclear attack check")
        if attacker == defender:
            raise GameError("نامعتبر")
        test_atk = await self.is_test_active_for_country(attacker) or free_atk
        async with self.db.transaction() as tx:
            a = await tx.fetchrow(
                "SELECT * FROM ng_countries WHERE country_code=$1 AND owner_player_id=$2",
                (attacker, pid),
            )
            d = await tx.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (defender,))
            if not a or not d or int(d.get("is_destroyed") or 0):
                raise GameError("هدف معتبر نیست.")
            if not d.get("owner_player_id"):
                raise GameError("کشور هدف بدون بازیکن است.")
            # cooldown
            ws = await tx.fetchrow("SELECT * FROM ng_war_state WHERE country_code=$1", (attacker,))
            now = datetime.now(timezone.utc)
            if ws and ws.get("last_attack_at") and not test_atk and not free_atk:
                try:
                    last = datetime.fromisoformat(str(ws["last_attack_at"]).replace("Z", "+00:00"))
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    elapsed = (now - last).total_seconds()
                    # nuclear: 60s default, or 30s if owner enabled fast CD for this player
                    need_cd = await self.nuke_cooldown_sec()
                    try:
                        if await self.has_fast_attack_cd(int(pid)):
                            need_cd = int(self.PLAYER_FAST_ATTACK_CD_SEC)
                    except Exception:
                        pass
                    if elapsed < need_cd:
                        raise GameError(
                            f"محدودیت حمله اتمی: {int(need_cd - elapsed)} ثانیه دیگر صبر کنید."
                        )
                except GameError:
                    raise
                except Exception:
                    pass
            # accept both shop (nuke_bomb) and legacy (item_atom_bomb) codes
            if not free_atk:
                total_bombs = 0.0
                for _ic in ATOM_BOMB_CODES:
                    _row = await tx.fetchrow(
                        "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                        (attacker, _ic),
                    )
                    if _row:
                        total_bombs += float(_row["quantity"] or 0)
                if total_bombs < 1:
                    raise GameError("بمب اتم در انبار ندارید. از فروشگاه بخرید یا در کارگاه بسازید.")
                consumed = False
                for _ic in ATOM_BOMB_CODES:
                    _row = await tx.fetchrow(
                        "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                        (attacker, _ic),
                    )
                    if not _row:
                        continue
                    bq = float(_row["quantity"] or 0)
                    if bq < 1:
                        continue
                    left = bq - 1.0
                    if left <= 0:
                        await tx.execute(
                            "DELETE FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                            (attacker, _ic),
                        )
                    else:
                        await tx.execute(
                            "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                            (left, attacker, _ic),
                        )
                    consumed = True
                    break
                if not consumed:
                    raise GameError("بمب اتم در انبار ندارید.")
            pct = random.uniform(0.20, 0.38)
            damage = float(d.get("max_hp") or d.get("hp") or 1000) * pct
            cover, _ = await self.defense_coverage(defender, "nuclear")
            # Anti-nuke shield: NEVER affected by cyber hack; each unit fully absorbs
            # one nuclear strike and breaks after 3 absorbed hits (durability).
            shield_blocked = False
            shield_note = ""
            try:
                try:
                    await self.expire_nuke_shields(defender)
                except Exception:
                    pass
                inv_s = await tx.fetchrow(
                    "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code='d_nuke_shield'",
                    (defender,),
                )
                shield_q = float((inv_s or {}).get("quantity") or 0)
                if shield_q > 0:
                    # Full absorb — cyber disable must not reduce this
                    shield_blocked = True
                    intercepted = float(damage)
                    damage = 0.0
                    # durability tracking: 3 nuclear hits per unit
                    wear = await tx.fetchrow(
                        "SELECT hits FROM ng_nuke_shield_wear WHERE country_code=$1",
                        (defender,),
                    )
                    hits = int((wear or {}).get("hits") or 0) + 1
                    if wear:
                        await tx.execute(
                            "UPDATE ng_nuke_shield_wear SET hits=$1 WHERE country_code=$2",
                            (hits, defender),
                        )
                    else:
                        await tx.execute(
                            "INSERT INTO ng_nuke_shield_wear (country_code, hits) VALUES ($1,$2)",
                            (defender, hits),
                        )
                    if hits >= 3:
                        left = shield_q - 1.0
                        if left <= 0:
                            await tx.execute(
                                "DELETE FROM ng_inventory WHERE country_code=$1 AND item_code='d_nuke_shield'",
                                (defender,),
                            )
                        else:
                            await tx.execute(
                                "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                                (left, defender, "d_nuke_shield"),
                            )
                        await tx.execute(
                            "UPDATE ng_nuke_shield_wear SET hits=0 WHERE country_code=$1",
                            (defender,),
                        )
                        shield_note = "🛡 پدافند ضد اتم ضربه را کامل گرفت و پس از ۳ ضربه ۱ واحد از بین رفت."
                    else:
                        shield_note = f"🛡 پدافند ضد اتم ضربه را کامل گرفت ({hits}/۳ تا فرسایش واحد)."
            except Exception:
                log.exception("nuke shield absorb")
                shield_blocked = False
            if not shield_blocked:
                intercepted = damage * cover
                # residual always possible without dedicated anti-nuke
                damage = max(damage * 0.15, damage - intercepted)
            else:
                # damage already 0; keep intercepted for report
                pass
            max_hp_d = float(d.get("max_hp") or 1000) or 1000.0
            new_hp = max(0.0, float(d["hp"]) - damage)
            if _is_lethal_hp(new_hp, max_hp_d):
                new_hp = 0.0
            await tx.execute(
                "UPDATE ng_countries SET hp=$1 WHERE country_code=$2", (new_hp, defender)
            )
            seq = int((ws or {}).get("attack_seq") or 0) + 1
            try:
                if ws:
                    await tx.execute(
                        "UPDATE ng_war_state SET last_attack_at=$1, attack_seq=$2 WHERE country_code=$3",
                        (now.isoformat(), seq, attacker),
                    )
                else:
                    await tx.execute(
                        "INSERT INTO ng_war_state (country_code, last_attack_at, attack_seq) VALUES ($1,$2,$3)",
                        (attacker, now.isoformat(), seq),
                    )
            except Exception:
                # concurrent insert: fall back to update
                await tx.execute(
                    "UPDATE ng_war_state SET last_attack_at=$1, attack_seq=$2 WHERE country_code=$3",
                    (now.isoformat(), seq, attacker),
                )
            destroyed = _is_lethal_hp(new_hp, max_hp_d)
            if destroyed:
                new_hp = 0.0
                try:
                    await self._apply_defeat_in_tx(
                        tx,
                        attacker=attacker,
                        defender=defender,
                        now=now,
                        half_money=float(d.get("treasury") or 0) * 0.5,
                        a_treas=0,
                    )
                except Exception:
                    log.exception("nuclear destroy primary")
                try:
                    chk = await tx.fetchrow(
                        "SELECT owner_player_id FROM ng_countries WHERE country_code=$1",
                        (defender,),
                    )
                    if chk and chk.get("owner_player_id") is not None:
                        prev = int(chk["owner_player_id"])
                        await tx.execute(
                            """
                            UPDATE ng_countries
                            SET owner_player_id=NULL, claimed_at=NULL, is_destroyed=0,
                                hp=1000, max_hp=1000,
                                daily_income=0, daily_expense=0
                            WHERE country_code=$1
                            """,
                            (defender,),
                        )
                        until = (now + timedelta(seconds=int(DESTROY_WAIT_SEC or 1800))).isoformat()
                        await tx.execute(
                            "UPDATE ng_players SET country_code=NULL, destroy_cooldown_until=$1 WHERE player_id=$2",
                            (until, prev),
                        )
                        try:
                            await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (defender,))
                        except Exception:
                            pass
                except Exception:
                    log.exception("nuclear force free")
        atk_name = await self.country_label(attacker)
        def_name = await self.country_label(defender)
        report = (
            f"☢️ گزارش حمله اتمی (بازی)\n\n"
            f"مهاجم: {atk_name}\nمدافع: {def_name}\n"
            f"تخریب: {pct*100:.1f}٪ از حداکثر سلامت\n"
            f"خسارت: {int(damage)}\n"
            f"سلامت فعلی: {int(new_hp)}/{int(float(d['max_hp']))}\n"
            f"بمب مصرف‌شده: ۱"
        )
        try:
            if shield_note:
                report = report + chr(10) + shield_note
        except Exception:
            pass
        if destroyed:
            report += chr(10) + chr(10) + "💀 کشور مدافع نابود و آزاد شد."
        try:
            await self.log_activity("attack", report.replace(chr(10), " | "), attacker, pid)
        except Exception:
            log.exception("log nuclear attack")
        try:
            await self.broadcast_log("attack", report)
        except Exception:
            log.exception("broadcast nuclear attack")
        if destroyed:
            try:
                await self.alliances.on_country_destroyed(defender)
            except Exception:
                log.exception("alliance on nuclear destroy")
            try:
                await self.broadcast_log("destroy", f"💥 کشور {def_name} در اثر حمله اتمی نابود شد.")
            except Exception:
                log.exception("broadcast nuclear destroy")
        return report


    # ---------- owner users panel ----------
    PAGE_SIZE = 8

    async def record_start(self, pid: int) -> None:
        await self.ensure_activity_table()
        now = datetime.now(timezone.utc).isoformat()
        pid = int(pid)
        row = await self.db.fetchrow(
            "SELECT player_id FROM ng_player_activity WHERE player_id=$1", (pid,)
        )
        if row:
            await self.db.execute(
                """
                UPDATE ng_player_activity
                SET last_start_at=$1, last_active_at=$1, start_count=start_count+1
                WHERE player_id=$2
                """,
                (now, pid),
            )
        else:
            await self.db.execute(
                """
                INSERT INTO ng_player_activity (player_id, last_start_at, last_active_at, start_count)
                VALUES ($1,$2,$3,1)
                """,
                (pid, now, now),
            )

    async def player_stats(self) -> dict:
        total_rows = await self.db.fetch("SELECT player_id FROM ng_players")
        total = len(total_rows)
        today = datetime.now(TEHRAN).date().isoformat()
        acts = await self.db.fetch("SELECT * FROM ng_player_activity")
        active_today = 0
        for a in acts:
            ts = a.get("last_start_at")
            if not ts:
                continue
            try:
                dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt.astimezone(TEHRAN).date().isoformat() == today:
                    active_today += 1
            except Exception:
                continue
        return {"total": total, "active_today": active_today}

    async def list_players_page(self, page: int = 0) -> tuple[list[dict], int]:
        """Always refresh country from live ownership so owner panel stays accurate."""
        rows = await self.db.fetch("SELECT * FROM ng_players ORDER BY player_id")
        enriched: list[dict] = []
        for raw in rows:
            p = dict(raw)
            pid = int(p["player_id"])
            try:
                live = await self.resolve_country_for_player(
                    pid, include_un_for_owner=(self.owner_id and pid == int(self.owner_id))
                )
            except Exception:
                live = p.get("country_code")
            # keep ng_players.country_code in sync with reality
            cached = p.get("country_code")
            if live and cached != live:
                try:
                    await self.db.execute(
                        "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
                        (live, pid),
                    )
                except Exception:
                    pass
                p["country_code"] = live
            elif not live and cached:
                try:
                    await self.db.execute(
                        "UPDATE ng_players SET country_code=NULL WHERE player_id=$1",
                        (pid,),
                    )
                except Exception:
                    pass
                p["country_code"] = None
            else:
                p["country_code"] = live or cached
            # human label
            if p.get("country_code"):
                try:
                    p["country_label"] = await self.country_label(p["country_code"])
                except Exception:
                    p["country_label"] = str(p["country_code"])
            else:
                p["country_label"] = "بدون کشور"
            enriched.append(p)
        # players with country first, then by id
        enriched.sort(
            key=lambda x: (0 if x.get("country_code") else 1, int(x["player_id"]))
        )
        total = len(enriched)
        page = max(0, int(page))
        start = page * self.PAGE_SIZE
        return enriched[start:start + self.PAGE_SIZE], total

    async def search_players(self, query: str, limit: int = 30) -> list[dict]:
        """Owner search by @username, display name, player id, or country."""
        q = (query or "").strip()
        if not q:
            return []
        if q.startswith("@"):
            q = q[1:].strip()
        if not q:
            return []
        # normalize persian digits
        trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        q_norm = q.translate(trans).strip()
        q_lower = q_norm.lower()

        rows = await self.db.fetch("SELECT * FROM ng_players ORDER BY player_id")
        hits: list[dict] = []
        for raw in rows:
            p = dict(raw)
            pid = int(p["player_id"])
            try:
                live = await self.resolve_country_for_player(
                    pid, include_un_for_owner=(self.owner_id and pid == int(self.owner_id))
                )
            except Exception:
                live = p.get("country_code")
            p["country_code"] = live
            if live:
                try:
                    p["country_label"] = await self.country_label(live)
                except Exception:
                    p["country_label"] = str(live)
                try:
                    p["country_name"] = await self.country_name_only(live)
                except Exception:
                    p["country_name"] = str(live)
            else:
                p["country_label"] = "بدون کشور"
                p["country_name"] = ""

            un = str(p.get("username") or "").lstrip("@").lower()
            dn = str(p.get("display_name") or "").lower()
            pid_s = str(pid)
            cc = str(p.get("country_code") or "").lower()
            cn = str(p.get("country_name") or "").lower()
            cl = str(p.get("country_label") or "").lower()

            matched = False
            if q_lower in un or un == q_lower:
                matched = True
            elif q_lower in dn:
                matched = True
            elif q_norm.isdigit() and (pid_s == q_norm or pid_s.endswith(q_norm)):
                matched = True
            elif q_lower in cc or q_lower in cn or q_lower in cl:
                matched = True
            if matched:
                hits.append(p)
            if len(hits) >= max(1, min(50, int(limit))):
                break
        return hits


    @staticmethod
    def format_tehran_time(ts) -> str:
        """Human-readable Tehran time relative to now."""
        if not ts or ts in ("—", "-", "None"):
            return "اطلاعاتی ثبت نشده"
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            local = dt.astimezone(TEHRAN)
            now = datetime.now(TEHRAN)
            delta = now.date() - local.date()
            tstr = local.strftime("%H:%M")
            if delta.days == 0:
                return f"امروز، ساعت {tstr}"
            if delta.days == 1:
                return f"دیروز، ساعت {tstr}"
            if delta.days < 7:
                return f"{delta.days} روز پیش، ساعت {tstr}"
            if delta.days < 30:
                weeks = max(1, delta.days // 7)
                return f"{weeks} هفته پیش ({local.strftime('%Y/%m/%d')} ساعت {tstr})"
            return f"{local.strftime('%Y/%m/%d')} ساعت {tstr}"
        except Exception:
            return "اطلاعاتی ثبت نشده"

    async def npt_status_text(self, code: str | None, player_id: int | None = None) -> str:
        if not code:
            return "غیرعضو NPT"
        c = await self.db.fetchrow(
            "SELECT npt_member FROM ng_countries WHERE country_code=$1", (code,)
        )
        member = int((c or {}).get("npt_member") or 0) == 1
        pending = await self.db.fetchrow(
            """
            SELECT request_type, status, created_at FROM ng_npt_requests
            WHERE country_code=$1 AND status='pending'
            ORDER BY id DESC LIMIT 1
            """,
            (code,),
        )
        if pending:
            rt = pending.get("request_type") or "join"
            if rt in ("leave", "exit", "withdraw"):
                return "درخواست خروج از NPT — در انتظار تأیید"
            return "درخواست عضویت NPT — در انتظار تأیید"
        if member:
            return "عضو فعال NPT"
        # latest rejected
        rejected = await self.db.fetchrow(
            """
            SELECT request_type, status, created_at FROM ng_npt_requests
            WHERE country_code=$1 AND status IN ('rejected','denied')
            ORDER BY id DESC LIMIT 1
            """,
            (code,),
        )
        if rejected:
            return "غیرعضو NPT (آخرین درخواست رد شده)"
        return "غیرعضو NPT"

    async def player_admin_card(self, target_id: int) -> str:
        target_id = int(target_id)
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (target_id,))
        if not p:
            raise GameError("بازیکن یافت نشد")
        # live ownership resolution
        code = await self.resolve_country_for_player(target_id)
        if not code:
            code = p.get("country_code")
        c = None
        if code:
            c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
            # verify ownership match when possible
            if c and c.get("owner_player_id") and int(c["owner_player_id"]) != target_id and code != UN_CODE:
                # prefer actual owned country
                owned = await self.db.fetchrow(
                    "SELECT * FROM ng_countries WHERE owner_player_id=$1 AND country_code<>$2",
                    (target_id, UN_CODE),
                )
                if owned:
                    c = owned
                    code = owned["country_code"]

        banned = int(p.get("is_banned") or 0) == 1
        ban = "مسدود 🚫" if banned else "آزاد ✅"
        ban_reason = (p.get("ban_reason") or "").strip() or "—"
        if banned and p.get("banned_until"):
            ban += f" (تا {self.format_tehran_time(p.get('banned_until'))})"

        country_name = "بدون کشور"
        treas = 0
        hp_line = "❤️ HP کشور: —"
        if c:
            country_name = f"{c.get('flag') or ''} {c.get('name_fa') or code}".strip()
            treas = float(c.get("treasury") or 0)
            hp = float(c.get("hp") or 0)
            max_hp = float(c.get("max_hp") or 1000) or 1000
            dbl = " ×۲" if int(c.get("double_hp") or 0) else ""
            hp_line = f"❤️ HP کشور: {int(hp)} / {int(max_hp)}{dbl}"

        npt = await self.npt_status_text(code, target_id)

        # military equipment count (combat categories)
        eq_count = 0
        if code:
            inv = await self.db.fetch(
                "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1 AND quantity>0",
                (code,),
            )
            combat_cats = {"ground", "air", "sea", "missile", "defense", "specialist"}
            for r in inv:
                meta = self._cat.get(r["item_code"]) or {}
                if meta.get("category") in combat_cats:
                    eq_count += int(float(r["quantity"]))

        # alliances
        ally_n = 0
        ally_names = []
        try:
            mems = await self.db.fetch(
                "SELECT alliance_id FROM ng_alliance_members WHERE player_id=$1 OR country_code=$2",
                (target_id, code or ""),
            )
            ids = {int(m["alliance_id"]) for m in mems}
            ally_n = len(ids)
            for aid in list(ids)[:3]:
                a = await self.db.fetchrow(
                    "SELECT name, status FROM ng_alliances WHERE id=$1", (aid,)
                )
                if a:
                    ally_names.append(f"{a['name']} ({a.get('status') or '—'})")
        except Exception:
            pass
        ally_line = f"{ally_n}"
        if ally_names:
            ally_line += " — " + "، ".join(ally_names)

        # active wars approximation: recent attacks involving country in last 24h
        wars = 0
        if code:
            try:
                rows = await self.db.fetch(
                    "SELECT id, summary, created_at FROM ng_activity WHERE kind='attack' ORDER BY id DESC LIMIT 50"
                )
                now = datetime.now(timezone.utc)
                for r in rows:
                    sm = r.get("summary") or ""
                    if code not in sm and (c and (c.get("name_fa") or "") not in sm):
                        continue
                    try:
                        dt = datetime.fromisoformat(str(r.get("created_at")).replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        if (now - dt).total_seconds() <= 86400:
                            wars += 1
                    except Exception:
                        pass
            except Exception:
                wars = 0

        last_seen = self.format_tehran_time(p.get("last_seen_at"))
        act = await self.db.fetchrow(
            "SELECT last_start_at, start_count FROM ng_player_activity WHERE player_id=$1",
            (target_id,),
        )
        last_start = self.format_tehran_time((act or {}).get("last_start_at"))
        start_count = int((act or {}).get("start_count") or 0)

        lines = [
            "👤 مدیریت کاربر",
            f"شناسه: `{target_id}`",
            f"نام کاربری: @{p.get('username') or '—'}",
            f"نام نمایشی: {p.get('display_name') or '—'}",
            f"کشور: {country_name}",
            f"وضعیت حساب: {ban}",
            f"دلیل مسدودیت: {ban_reason}",
            f"💰 موجودی: {int(treas):,}",
            f"NPT: {npt}",
            f"🪖 تجهیزات نظامی: {eq_count}",
            f"⚔️ درگیری‌های ۲۴س اخیر: {wars}",
            f"🤝 اتحادها: {ally_line}",
            hp_line,
            f"آخرین فعالیت: {last_seen}",
            f"آخرین /start: {last_start}",
        ]
        if start_count:
            lines.append(f"تعداد /start: {start_count}")
        try:
            if await self.has_fast_attack_cd(target_id):
                lines.append("⚡ کول‌داون حمله: ۳۰ ثانیه (فعال)")
            else:
                base = await self.attack_cooldown_sec()
                lines.append(f"⏱ کول‌داون حمله: {base} ثانیه (عادی)")
        except Exception:
            log.exception("fast attack cd status")
        try:
            lines.append("")
            lines.append(await self.legendary.admin_player_legendary_block(target_id))
        except Exception:
            log.exception("admin legendary block")
        return chr(10).join(lines)

    async def list_owned_countries_hp(self, page: int = 0, page_size: int = 12) -> tuple[str, int]:
        """Owner view: HP of all player-owned countries, sorted high→low."""
        rows = await self.db.fetch(
            """
            SELECT country_code, name_fa, flag, hp, max_hp, double_hp, owner_player_id
            FROM ng_countries
            WHERE owner_player_id IS NOT NULL AND country_code<>$1 AND COALESCE(is_destroyed,0)=0
            ORDER BY hp DESC, name_fa ASC
            """,
            (UN_CODE,),
        )
        total = len(rows)
        page = max(0, int(page))
        start = page * page_size
        chunk = rows[start:start + page_size]
        lines = ["❤️ وضعیت HP کشورها", f"تعداد: {total}", ""]
        if not chunk:
            lines.append("کشوری با بازیکن یافت نشد.")
        for r in chunk:
            flag = r.get("flag") or ""
            name = r.get("name_fa") or r["country_code"]
            hp = int(float(r.get("hp") or 0))
            mx = int(float(r.get("max_hp") or 1000) or 1000)
            dbl = " ×۲" if int(r.get("double_hp") or 0) else ""
            lines.append(f"{flag} {name} — HP: {hp} / {mx}{dbl}")
        pages = max(1, (total + page_size - 1) // page_size)
        lines.append("")
        lines.append(f"صفحه {page + 1} از {pages}")
        return chr(10).join(lines), total



    async def ranking_power(self, page: int = 0, page_size: int = 12) -> tuple[str, int]:
        """Owner ranking: money + HP + equipment value. #1 = superpower."""
        rows = await self.db.fetch(
            """
            SELECT country_code, name_fa, flag, treasury, hp, max_hp, owner_player_id, double_hp
            FROM ng_countries
            WHERE owner_player_id IS NOT NULL
              AND COALESCE(is_destroyed,0)=0
              AND country_code <> $1
            """,
            (UN_CODE,),
        )
        # equipment value per country
        inv_rows = await self.db.fetch(
            """
            SELECT country_code, item_code, quantity
            FROM ng_inventory
            WHERE quantity > 0
            """
        )
        inv_map: dict[str, float] = {}
        qty_map: dict[str, float] = {}
        for r in inv_rows:
            cc = str(r.get("country_code") or "")
            ic = str(r.get("item_code") or "")
            q = float(r.get("quantity") or 0)
            if q <= 0 or not cc:
                continue
            price = 0.0
            try:
                meta = (self._cat or {}).get(ic) or {}
                price = float(meta.get("unit_price") or 0)
            except Exception:
                price = 0.0
            inv_map[cc] = inv_map.get(cc, 0.0) + q * max(0.0, price)
            qty_map[cc] = qty_map.get(cc, 0.0) + q

        ranked = []
        for r in rows:
            cc = str(r["country_code"])
            money = float(r.get("treasury") or 0)
            hp = float(r.get("hp") or 0)
            eq_val = float(inv_map.get(cc, 0.0))
            eq_qty = float(qty_map.get(cc, 0.0))
            # composite score: money + equipment market value + HP weight
            score = money + eq_val + (hp * 50_000.0)
            ranked.append({
                "code": cc,
                "name": r.get("name_fa") or cc,
                "flag": r.get("flag") or "",
                "money": money,
                "hp": hp,
                "max_hp": float(r.get("max_hp") or 1000),
                "dbl": int(r.get("double_hp") or 0),
                "eq_val": eq_val,
                "eq_qty": eq_qty,
                "owner": r.get("owner_player_id"),
                "score": score,
            })
        ranked.sort(key=lambda x: (-x["score"], -x["money"], -x["eq_val"], -x["hp"]))
        total = len(ranked)
        page = max(0, int(page))
        page_size = max(5, min(20, int(page_size)))
        start = page * page_size
        chunk = ranked[start:start + page_size]
        lines = [
            "🏅 رنکینگ قدرت کشورها",
            "ترتیب بر اساس مجموع: پول + ارزش تجهیزات + جان",
            f"تعداد کشورهای دارای رهبر: {total}",
            "",
        ]
        if not chunk:
            lines.append("کشوری برای رنکینگ یافت نشد.")
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        for i, r in enumerate(chunk, start=start + 1):
            medal = medals.get(i, f"{i}.")
            title = " — 🌟 ابرقدرت" if i == 1 else ""
            dbl = " ×۲" if r["dbl"] else ""
            lines.append(f"{medal} {r['flag']} {r['name']}{title}")
            lines.append(
                f"   💰 پول: {int(r['money']):,}  |  ❤️ جان: {int(r['hp'])}/{int(r['max_hp'])}{dbl}"
            )
            lines.append(
                f"   🪖 تجهیزات: {int(r['eq_qty'])} واحد  |  ارزش≈ {int(r['eq_val']):,}"
            )
            lines.append(f"   📊 امتیاز قدرت: {int(r['score']):,}")
            lines.append(f"   👤 مالک: {r['owner']}")
            lines.append("")
        pages = max(1, (total + page_size - 1) // page_size)
        lines.append(f"صفحه {page + 1} از {pages}")
        return chr(10).join(lines), total


    async def ledger_write(self, kind: str, amount: float, actor: int, from_c=None, to_c=None, reason: str = "") -> None:
        nid = await self.db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_finance_ledger")
        await self.db.execute(
            """
            INSERT INTO ng_finance_ledger (id, kind, from_country, to_country, amount, actor_id, reason, created_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            """,
            (
                int(nid["id"]), kind, from_c, to_c, float(amount), actor, reason[:200],
                datetime.now(timezone.utc).isoformat(),
            ),
        )


    async def admin_set_hp(
        self,
        actor: int,
        target_player_id: int,
        hp: float | str,
        max_hp: float | None = None,
    ) -> str:
        """Owner set HP/max without upper limit.

        Preferred owner chat format: "300/1000" or "4000/4000".
        Single number still works (max raised if needed).
        """
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        code = await self.resolve_country_for_player(int(target_player_id))
        if not code:
            raise GameError("این بازیکن کشور فعالی ندارد")
        c = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE country_code=$1", (code,)
        )
        if not c:
            raise GameError("کشور یافت نشد")
        cur_max = float(c.get("max_hp") or 1000)
        if cur_max <= 0:
            cur_max = 1000.0

        if isinstance(hp, str):
            raw = str(hp).strip()
            for ch in ("‎", "‏", "​", "‌", "‍", "﻿", " "):
                raw = raw.replace(ch, "")
            raw = raw.replace(",", "").replace("،", "").replace(" ", "")
            if "/" in raw or "／" in raw:
                parts = raw.replace("／", "/").split("/", 1)
                try:
                    hp_v = float(parts[0].strip())
                    max_v = float(parts[1].strip())
                except Exception:
                    raise GameError("فرمت نامعتبر. مثال: 300/1000")
                hp = hp_v
                max_hp = max_v
            else:
                try:
                    hp = float(raw)
                except Exception:
                    raise GameError("فرمت نامعتبر. مثال: 300/1000")

        hp = float(hp)
        if max_hp is None:
            new_max = max(cur_max, hp) if hp > cur_max else cur_max
        else:
            new_max = float(max_hp)

        if hp < 0 or new_max < 0:
            raise GameError("HP و سقف نمی‌توانند منفی باشند")
        if new_max <= 0:
            raise GameError("سقف HP باید بیشتر از صفر باشد")
        if hp > new_max:
            new_max = hp

        await self.db.execute(
            "UPDATE ng_countries SET hp=$1, max_hp=$2, is_destroyed=0 WHERE country_code=$3",
            (hp, new_max, code),
        )
        await self.admin_log(actor, "set_hp", f"{code}={hp}/{new_max}")
        label = await self.country_label(code)
        return f"✅ HP «{label}» روی {int(hp)} / {int(new_max)} تنظیم شد."


    async def admin_set_npt(self, actor: int, code: str, member: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        if member and await self.is_group(code):
            raise GameError("گروهک‌ها عضو NPT نمی‌شوند")
        c = await self.db.fetchrow("SELECT country_code FROM ng_countries WHERE country_code=$1", (code,))
        if not c:
            raise GameError("کشور یافت نشد")
        await self.db.execute(
            "UPDATE ng_countries SET npt_member=$1 WHERE country_code=$2",
            (1 if member else 0, code),
        )
        await self.admin_log(actor, "npt_manual", f"{code}={member}")
        return f"✅ وضعیت NPT برای {code} به {'عضو' if member else 'غیرعضو'} تغییر کرد."

    async def admin_take_money(self, actor: int, code: str, amount: float, reason: str = "برداشت مالک") -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        amount = float(amount)
        if amount <= 0:
            raise GameError("مبلغ نامعتبر")
        res = await self.adjust_treasury(code, -amount, actor=actor, reason=reason)
        return f"✅ {int(amount):,} از {res['name_fa']} کسر شد. موجودی جدید: {int(res['after']):,}"

    async def admin_tax_user(self, actor: int, code: str, amount: float) -> str:
        """Tax one country into UN treasury."""
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        amount = float(amount)
        if amount <= 0:
            raise GameError("مبلغ نامعتبر")
        async with self.db.transaction() as tx:
            c = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (code,))
            if not c:
                raise GameError("کشور یافت نشد")
            have = float(c["treasury"])
            if have < amount:
                raise GameError("موجودی کاربر برای این مالیات کافی نیست")
            un = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (UN_CODE,))
            if not un:
                raise GameError("خزانه سازمان ملل یافت نشد")
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (have - amount, code),
            )
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (float(un["treasury"]) + amount, UN_CODE),
            )
        await self.ledger_write("tax_user", amount, actor, from_c=code, to_c=UN_CODE, reason="مالیات اختصاصی")
        await self.admin_log(actor, "tax_user", f"{code} {amount}")
        return f"✅ مالیات {int(amount):,} از {code} به خزانه سازمان ملل واریز شد."

    async def global_tax(self, actor: int, amount: float) -> dict:
        """Levy amount from all player countries that can pay; credit UN. Idempotent per call."""
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        amount = float(amount)
        if amount <= 0:
            raise GameError("مبلغ نامعتبر")
        collected = 0.0
        taxed = 0
        skipped = 0
        recipients = []
        async with self.db.transaction() as tx:
            countries = await tx.fetch(
                "SELECT * FROM ng_countries WHERE owner_player_id IS NOT NULL AND is_destroyed=0 AND country_code<>$1",
                (UN_CODE,),
            )
            un = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (UN_CODE,))
            if not un:
                raise GameError("سازمان ملل موجود نیست")
            un_treas = float(un["treasury"])
            for c in countries:
                have = float(c["treasury"])
                if have < amount:
                    skipped += 1
                    continue
                await tx.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                    (have - amount, c["country_code"]),
                )
                un_treas += amount
                collected += amount
                taxed += 1
                recipients.append(int(c["owner_player_id"]))
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (un_treas, UN_CODE),
            )
        await self.ledger_write(
            "tax_global", collected, actor, to_c=UN_CODE, reason=f"مالیات سراسری {amount}"
        )
        await self.admin_log(actor, "tax_global", f"amt={amount} collected={collected} n={taxed}")
        notice = (
            f"💰 مالیات سازمان ملل\n\n"
            f"از تمامی بازیکنان مبلغ {int(amount):,} واحد پول به‌عنوان مالیات کسر شد.\n\n"
            f"دلیل: مالیات سراسری سازمان ملل"
        )
        await self.broadcast_log("admin", notice)
        # queue DM notices once
        for rid in recipients:
            await self.log_activity("dm_notice", notice, player_id=rid)
        return {
            "amount": amount,
            "collected": collected,
            "taxed": taxed,
            "skipped": skipped,
            "notice": notice,
            "recipients": recipients,
        }

    async def condemn_country(self, actor: int, code: str, speech: str) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        speech = (speech or "").strip()
        if len(speech) < 2:
            raise GameError("متن سخنرانی کوتاه است")
        c = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE country_code=$1", (code,)
        )
        if not c or c.get("country_code") == UN_CODE:
            raise GameError("کشور معتبر نیست")
        name = c["name_fa"]
        text = (
            f"⚖️ بیانیه سازمان ملل\n\n"
            f"سازمان ملل کشور {name} را محکوم کرد.\n\n"
            f"او در پی سخنرانی خود گفت:\n«{speech[:1500]}»"
        )
        await self.broadcast_log("statement", text)
        await self.log_activity("group_pin_statement", text, UN_CODE, actor)
        players = await self.db.fetch("SELECT player_id FROM ng_players")
        for pl in players:
            await self.log_activity("dm_notice", text, player_id=int(pl["player_id"]))
        await self.admin_log(actor, "condemn", f"{code}")
        return f"✅ بیانیه محکومیت {name} ثبت و برای انتشار صف شد."


    async def _next_snapshot_id(self, tx=None) -> int:
        db = tx or self.db
        row = await db.fetchrow("SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_destroy_snapshots")
        return int(row["id"])


    async def _apply_defeat_in_tx(self, tx, *, attacker: str, defender: str, now, half_money: float, a_treas: float) -> None:
        """Free defender after lethal damage. Uses savepoints so optional SQL cannot abort the TX."""
        d_row = await tx.fetchrow(
            "SELECT treasury, owner_player_id, max_hp FROM ng_countries WHERE country_code=$1",
            (defender,),
        )
        if not d_row:
            return
        prev = d_row.get("owner_player_id")
        treas = float(d_row.get("treasury") or 0)
        take = min(treas, max(0.0, float(half_money or 0)))
        left = max(0.0, treas - take)

        if prev:
            async def _snap():
                await self._capture_destroy_snapshot(
                    tx, int(prev), defender, clear_assets=True
                )
            await self._sp_run(tx, "defeat_snap", _snap)

        # Core free — must succeed
        await tx.execute(
            """
            UPDATE ng_countries
            SET treasury=$1,
                owner_player_id=NULL,
                is_destroyed=0,
                claimed_at=NULL,
                hp=1000, max_hp=1000,
                daily_income=0,
                daily_expense=0
            WHERE country_code=$2
            """,
            (left, defender),
        )
        if take > 0 and attacker:
            async def _loot_money():
                await tx.execute(
                    "UPDATE ng_countries SET treasury=treasury+$1 WHERE country_code=$2",
                    (take, attacker),
                )
            await self._sp_run(tx, "defeat_loot_money", _loot_money)

        async def _clear_inv():
            await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (defender,))
        await self._sp_run(tx, "defeat_clear_inv", _clear_inv)

        async def _clear_bld():
            await tx.execute("DELETE FROM ng_buildings WHERE country_code=$1", (defender,))
        await self._sp_run(tx, "defeat_clear_bld", _clear_bld)

        if prev:
            hardcore = False
            try:
                hardcore = await self.is_hardcore_mode()
            except Exception:
                hardcore = False
            if hardcore:
                # effectively permanent until owner recovery
                until = (now + timedelta(days=3650)).isoformat()
            else:
                until = (now + timedelta(seconds=int(DESTROY_WAIT_SEC or 1800))).isoformat()
            await tx.execute(
                "UPDATE ng_players SET country_code=NULL, destroy_cooldown_until=$1 WHERE player_id=$2",
                (until, int(prev)),
            )

            async def _clear_other():
                await tx.execute(
                    """
                    UPDATE ng_countries
                    SET owner_player_id=NULL, claimed_at=NULL
                    WHERE owner_player_id=$1 AND country_code<>$2
                    """,
                    (int(prev), defender),
                )
            await self._sp_run(tx, "defeat_clear_other", _clear_other)

            async def _cash():
                # never wipe higher saved cash; store remaining country money if larger
                rowc = await tx.fetchrow(
                    "SELECT cash FROM ng_players WHERE player_id=$1", (int(prev),)
                )
                prev_cash = float((rowc or {}).get("cash") or 0)
                new_cash = max(prev_cash, float(left or 0))
                await tx.execute(
                    "UPDATE ng_players SET cash=$1 WHERE player_id=$2",
                    (new_cash, int(prev)),
                )
            await self._sp_run(tx, "defeat_cash", _cash)

            if hardcore:
                async def _hc():
                    try:
                        await tx.execute(
                            "ALTER TABLE ng_player_flags ADD COLUMN hardcore_lock INTEGER NOT NULL DEFAULT 0"
                        )
                    except Exception:
                        pass
                    try:
                        await tx.execute(
                            "ALTER TABLE ng_players ADD COLUMN hardcore_dead INTEGER NOT NULL DEFAULT 0"
                        )
                    except Exception:
                        pass
                    exists = await tx.fetchrow(
                        "SELECT player_id FROM ng_player_flags WHERE player_id=$1", (int(prev),)
                    )
                    if exists:
                        await tx.execute(
                            "UPDATE ng_player_flags SET hardcore_lock=1 WHERE player_id=$1",
                            (int(prev),),
                        )
                    else:
                        await tx.execute(
                            "INSERT INTO ng_player_flags (player_id, hardcore_lock) VALUES ($1,1)",
                            (int(prev),),
                        )
                    await tx.execute(
                        "UPDATE ng_players SET hardcore_dead=1 WHERE player_id=$1",
                        (int(prev),),
                    )
                await self._sp_run(tx, "defeat_hardcore", _hc)

            dm = (
                "💀 کشور شما نابود شد."
                + chr(10)
                + "پول پایدار حساب حفظ شد."
            )
            if hardcore:
                dm += chr(10) + "☠️ حالت هاردکور فعال است — بازگشت فقط با ریکاوری مالک."
            else:
                dm += chr(10) + "محدودیت ۳۰ دقیقه‌ای فعال است."
            await self._tx_log_activity(
                tx,
                "dm_notice",
                dm,
                defender,
                int(prev),
            )

    async def _capture_destroy_snapshot(
        self,
        tx,
        player_id: int,
        country_code: str,
        *,
        treasury_override: float | None = None,
        max_hp_override: float | None = None,
        clear_assets: bool = False,
    ) -> None:
        """Save country peak state for owner recovery (6h window)."""
        if not player_id or not country_code:
            return
        # previous unrecovered snaps are closed after successful insert below
        c = await tx.fetchrow(
            "SELECT treasury, max_hp, hp FROM ng_countries WHERE country_code=$1",
            (country_code,),
        )
        if not c:
            return
        inv = await tx.fetch(
            "SELECT item_code, quantity FROM ng_inventory WHERE country_code=$1 AND quantity>0",
            (country_code,),
        )
        buildings = []
        try:
            buildings = await tx.fetch(
                "SELECT * FROM ng_buildings WHERE country_code=$1", (country_code,)
            )
        except Exception:
            buildings = []
        inv_payload = [
            {"item_code": r["item_code"], "quantity": float(r["quantity"])}
            for r in inv
        ]
        bld_payload = [{k: r[k] for k in r.keys()} for r in buildings]
        now = datetime.now(timezone.utc).isoformat()
        sid = await self._next_snapshot_id(tx)
        treas = float(treasury_override) if treasury_override is not None else float(c.get("treasury") or 0)
        mhp = float(max_hp_override) if max_hp_override is not None else float(c.get("max_hp") or 1000)
        if mhp <= 0:
            mhp = 1000.0
        await tx.execute(
            """
            INSERT INTO ng_destroy_snapshots
            (id, player_id, country_code, treasury, max_hp, inventory_json, buildings_json, destroyed_at, recovered)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,0)
            """,
            (
                sid,
                int(player_id),
                country_code,
                max(0.0, treas),
                mhp,
                json.dumps(inv_payload, ensure_ascii=False),
                json.dumps(bld_payload, ensure_ascii=False),
                now,
            ),
        )
        try:
            await tx.execute(
                """
                UPDATE ng_destroy_snapshots
                SET recovered=1, recovered_at=$1
                WHERE player_id=$2 AND COALESCE(recovered,0)=0 AND id<>$3
                """,
                (now, int(player_id), int(sid)),
            )
        except Exception:
            pass
        if clear_assets:
            await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (country_code,))
            try:
                await tx.execute("DELETE FROM ng_buildings WHERE country_code=$1", (country_code,))
            except Exception:
                pass


    async def build_nightly_report(self) -> str:
        """Tehran daily league-style report — real DB stats only."""
        from datetime import datetime, timedelta
        now = datetime.now(TEHRAN)
        day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_iso = day0.isoformat()
        # attacks today
        attacks = await self.db.fetch(
            "SELECT summary, country_code, player_id, created_at FROM ng_activity WHERE kind='attack' ORDER BY id DESC LIMIT 200"
        )
        atk_lines = []
        for a in attacks[:15]:
            atk_lines.append("• " + str(a.get("summary") or "")[:120])
        # top buyers
        buys = await self.db.fetch(
            "SELECT player_id, COUNT(*) AS n FROM ng_activity WHERE kind IN ('buy','checkout','shop') GROUP BY player_id ORDER BY n DESC LIMIT 5"
        )
        # alliances
        allies = []
        try:
            allies = await self.db.fetch(
                "SELECT name, member_count, treasury FROM ng_alliances WHERE COALESCE(active,1)=1 ORDER BY member_count DESC LIMIT 10"
            )
        except Exception:
            try:
                allies = await self.db.fetch("SELECT * FROM ng_alliances LIMIT 10")
            except Exception:
                allies = []
        top_ally_mem = allies[0] if allies else None
        top_ally_treas = None
        try:
            ranked = sorted(allies, key=lambda x: -float(x.get("treasury") or 0))
            top_ally_treas = ranked[0] if ranked else None
        except Exception:
            pass
        # richest players by country treasury
        rich = await self.db.fetch(
            """
            SELECT c.name_fa, c.treasury, c.owner_player_id, c.flag
            FROM ng_countries c
            WHERE c.owner_player_id IS NOT NULL AND COALESCE(c.is_destroyed,0)=0
            ORDER BY c.treasury DESC LIMIT 5
            """
        )
        # military value
        inv = await self.db.fetch(
            """
            SELECT i.country_code, i.item_code, i.quantity, c.name_fa, c.owner_player_id, c.flag
            FROM ng_inventory i
            JOIN ng_countries c ON c.country_code=i.country_code
            WHERE c.owner_player_id IS NOT NULL AND COALESCE(c.is_destroyed,0)=0 AND i.quantity>0
            """
        )
        mil = {}
        for r in inv:
            meta = self._cat.get(r["item_code"]) or {}
            if str(meta.get("category") or "") in ("infra", "mine") or int(meta.get("is_building") or 0):
                continue
            price = float(meta.get("unit_price") or 0)
            key = r["country_code"]
            mil[key] = mil.get(key, 0.0) + price * float(r["quantity"] or 0)
        mil_rank = sorted(mil.items(), key=lambda x: -x[1])[:5]
        # overall score = treasury + 0.4*military
        overall = []
        for c in rich:
            code = None
            # need code - query again
            pass
        countries = await self.db.fetch(
            "SELECT country_code, name_fa, treasury, owner_player_id, flag FROM ng_countries WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=0"
        )
        for c in countries:
            code = c["country_code"]
            score = float(c.get("treasury") or 0) + 0.4 * float(mil.get(code) or 0)
            overall.append((score, c))
        overall.sort(key=lambda x: -x[0])
        # new players today
        new_p = 0
        try:
            rows = await self.db.fetch("SELECT player_id, joined_at, last_seen_at FROM ng_players")
            for r in rows:
                js = str(r.get("joined_at") or r.get("last_seen_at") or "")
                if js.startswith(now.strftime("%Y-%m-%d")) or day_iso[:10] in js:
                    new_p += 1
        except Exception:
            pass
        lines = [
            "🌙 گزارش شبانه‌ی جهان — " + now.strftime("%Y/%m/%d"),
            "━━━━━━━━━━━━━━",
            "⚔️ حملات امروز:",
        ]
        lines += atk_lines[:12] if atk_lines else ["• حمله‌ای ثبت نشده"]
        lines.append("")
        lines.append("🛒 بیشترین خرید (تعداد تراکنش):")
        if buys:
            for b in buys:
                lines.append(f"• بازیکن {b.get('player_id')}: {b.get('n')} خرید")
        else:
            lines.append("• داده‌ای نیست")
        lines.append("")
        if top_ally_mem:
            lines.append(f"🤝 اتحاد با بیشترین عضو: {top_ally_mem.get('name') or '—'} ({top_ally_mem.get('member_count') or '?'} نفر)")
        if top_ally_treas:
            lines.append(f"🏦 اتحاد با بیشترین خزانه: {top_ally_treas.get('name') or '—'} — {int(float(top_ally_treas.get('treasury') or 0)):,}")
        lines.append("")
        lines.append("💰 پول‌دارترین کشورها:")
        for c in rich[:5]:
            lines.append(f"• {c.get('flag') or ''} {c.get('name_fa')}: {int(float(c.get('treasury') or 0)):,}")
        lines.append("")
        lines.append("🪖 قدرتمندترین از نظر تجهیزات:")
        for code, val in mil_rank[:5]:
            nm = await self.country_label(code)
            lines.append(f"• {nm}: ارزش تقریبی {int(val):,}")
        lines.append("")
        if overall:
            best = overall[0][1]
            lines.append(f"🏆 بهترین کلی: {best.get('flag') or ''} {best.get('name_fa')} (امتیاز ترکیبی)")
        lines.append(f"🆕 بازیکن جدید امروز: {new_p}")
        lines.append("━━━━━━━━━━━━━━")
        lines.append("این گزارش هر شب ساعت ۰۰:۰۰ تهران ارسال و پین می‌شود.")
        return chr(10).join(lines)

    async def clear_destroy_cooldown(self, actor: int, target_id: int) -> str:
        """Owner removes the 30-minute post-destroy claim restriction."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک مجاز است")
        target_id = int(target_id)
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (target_id,))
        if not p:
            raise GameError(f"بازیکن {target_id} در جدول بازیکنان نیست")
        try:
            cd = p.get("destroy_cooldown_until")
        except Exception:
            cd = p["destroy_cooldown_until"] if p else None
        try:
            await self.db.execute(
                "UPDATE ng_players SET destroy_cooldown_until=NULL WHERE player_id=$1",
                (target_id,),
            )
        except Exception as e:
            log.exception("clear_destroy_cooldown SQL")
            raise GameError(f"خطای دیتابیس: {e}")
        try:
            await self.admin_log(int(actor), "clear_destroy_cd", f"target={target_id} was={cd}")
        except Exception:
            log.exception("admin_log clear_destroy_cd")
        if cd in (None, "", 0, "None"):
            return (
                f"✅ برای بازیکن {target_id} محدودیت فعال ثبت نشده بود." + "\n"
                + "مقدار دوباره NULL شد. الان می‌تواند کشور انتخاب کند."
            )
        return (
            f"✅ محدودیت ۳۰ دقیقه برای بازیکن {target_id} برداشته شد." + "\n"
            + f"مقدار قبلی: {cd}" + "\n"
            + "الان می‌تواند کشور جدید انتخاب کند."
        )


    async def ensure_destroy_snapshots_table(self) -> None:
        try:
            await self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS ng_destroy_snapshots (
                    id INTEGER PRIMARY KEY,
                    player_id INTEGER NOT NULL,
                    country_code TEXT NOT NULL,
                    treasury REAL NOT NULL DEFAULT 0,
                    max_hp REAL NOT NULL DEFAULT 1000,
                    inventory_json TEXT NOT NULL DEFAULT '[]',
                    buildings_json TEXT NOT NULL DEFAULT '[]',
                    destroyed_at TEXT NOT NULL,
                    recovered INTEGER NOT NULL DEFAULT 0,
                    recovered_at TEXT
                )
                """
            )
        except Exception:
            log.exception("ensure_destroy_snapshots_table")

    async def get_latest_destroy_snapshot(self, player_id: int):
        """Latest snapshot for player (prefer unrecovered, else any)."""
        await self.ensure_destroy_snapshots_table()
        pid = int(player_id)
        snap = await self.db.fetchrow(
            """
            SELECT * FROM ng_destroy_snapshots
            WHERE player_id=$1 AND COALESCE(recovered,0)=0
            ORDER BY id DESC LIMIT 1
            """,
            (pid,),
        )
        if snap:
            return snap
        return await self.db.fetchrow(
            """
            SELECT * FROM ng_destroy_snapshots
            WHERE player_id=$1
            ORDER BY id DESC LIMIT 1
            """,
            (pid,),
        )

    async def recover_destroyed_player(self, actor: int, target_id: int) -> str:
        """Owner recovery: restore last destroyed country to peak state. Ignores 6h window for owner."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        target_id = int(target_id)
        await self.ensure_destroy_snapshots_table()
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (target_id,))
        if not p:
            raise GameError("بازیکن یافت نشد")
        live = None
        try:
            live = await self.resolve_country_for_player(target_id)
        except Exception:
            live = p.get("country_code")
        if live:
            raise GameError(
                f"این بازیکن هم‌اکنون کشور دارد ({live}). "
                "اول با ریست کشور فعلی را آزاد کنید یا از «تنظیم کشور» استفاده کنید."
            )
        snap = await self.get_latest_destroy_snapshot(target_id)
        if not snap:
            # any snapshot at all
            snap = await self.db.fetchrow(
                """
                SELECT * FROM ng_destroy_snapshots
                WHERE player_id=$1
                ORDER BY id DESC LIMIT 1
                """,
                (target_id,),
            )
        if not snap:
            raise GameError(
                "اسنپ‌شات نابودی برای این بازیکن پیدا نشد."
                + chr(10)
                + "از «🗺 تنظیم کشور» یک کشور آزاد به او بدهید."
            )
        code = str(snap["country_code"]).strip()
        inv_list = []
        try:
            inv_list = json.loads(snap.get("inventory_json") or "[]")
            if not isinstance(inv_list, list):
                inv_list = []
        except Exception:
            inv_list = []
        treasury = float(snap.get("treasury") or 0)
        max_hp = float(snap.get("max_hp") or 1000) or 1000.0
        full_hp = float(max_hp)
        now = datetime.now(timezone.utc).isoformat()

        async with self.db.transaction() as tx:
            c = await tx.fetchrow(
                "SELECT * FROM ng_countries WHERE UPPER(country_code)=$1",
                (code.upper(),),
            )
            if not c:
                raise GameError(f"کشور اسنپ‌شات ({code}) در دیتابیس نیست")
            code = str(c["country_code"])
            owner = c.get("owner_player_id")
            if owner is not None and str(owner).strip() != "" and int(owner) != target_id:
                raise GameError(
                    f"کشور الان بازیکن دیگری دارد (id={owner})."
                    + chr(10)
                    + "از «تنظیم کشور» یک کشور آزاد انتخاب کنید."
                )
            await tx.execute(
                """
                UPDATE ng_countries
                SET owner_player_id=$1, treasury=$2, hp=$3, max_hp=$4,
                    is_destroyed=0, claimed_at=$5
                WHERE UPPER(country_code)=$6
                """,
                (target_id, treasury, full_hp, max_hp, now, code.upper()),
            )
            await tx.execute("DELETE FROM ng_inventory WHERE country_code=$1", (code,))
            restored = 0
            for it in inv_list:
                try:
                    qty = float(it.get("quantity") or 0)
                    ic = it.get("item_code")
                    if qty <= 0 or not ic:
                        continue
                    await tx.execute(
                        "INSERT INTO ng_inventory (country_code, item_code, quantity) VALUES ($1,$2,$3)",
                        (code, ic, qty),
                    )
                    restored += 1
                except Exception:
                    log.exception("recover inv item %s", it)
            await tx.execute(
                """
                UPDATE ng_players
                SET country_code=$1, destroy_cooldown_until=NULL
                WHERE player_id=$2
                """,
                (code, target_id),
            )
            try:
                await tx.execute(
                    """
                    UPDATE ng_destroy_snapshots
                    SET recovered=1, recovered_at=$1
                    WHERE id=$2
                    """,
                    (now, int(snap["id"])),
                )
            except Exception:
                log.exception("mark snapshot recovered")

        # unlock hardcore outside txn
        try:
            await self.clear_hardcore_lock(target_id)
        except Exception:
            log.exception("clear hardcore on recover")
        try:
            await self.db.execute(
                "UPDATE ng_players SET hardcore_dead=0 WHERE player_id=$1",
                (target_id,),
            )
        except Exception:
            pass
        try:
            await self.set_player_cash(target_id, max(float(await self.get_player_cash(target_id) or 0), treasury))
        except Exception:
            log.exception("recover cash")
        # verify restore
        v = await self.db.fetchrow(
            "SELECT owner_player_id, hp, treasury FROM ng_countries WHERE UPPER(country_code)=$1",
            (code.upper(),),
        )
        if not v or int(v.get("owner_player_id") or 0) != target_id:
            raise GameError("ریکاوری در دیتابیس ثبت نشد — دوباره تلاش کنید")
        inv_n = await self.db.fetchrow(
            "SELECT COUNT(*) AS n FROM ng_inventory WHERE country_code=$1 AND quantity>0",
            (code,),
        )
        try:
            await self.admin_log(
                int(actor), "destroy_recover",
                f"target={target_id} country={code} hp={int(full_hp)} treasury={int(treasury)}",
            )
        except Exception:
            pass
        label = await self.country_label(code)
        return (
            f"✅ ریکاوری کامل انجام شد."
            + chr(10)
            + f"بازیکن: {target_id}"
            + chr(10)
            + f"کشور: {label}"
            + chr(10)
            + f"خزانه: {int(float(v.get('treasury') or treasury)):,} تومان"
            + chr(10)
            + f"تجهیزات بازیابی‌شده: {int((inv_n or {}).get('n') or 0)} نوع"
            + chr(10)
            + f"HP: {int(float(v.get('hp') or full_hp))}/{int(max_hp)}"
            + chr(10)
            + "قفل هاردکور برداشته شد."
        )

    async def admin_assign_country(self, actor: int, target_id: int, country_code: str) -> str:
        """Owner assigns any free/staff country to a player. Works in hardcore; clears locks."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        try:
            await self.ensure_staff_countries()
        except Exception:
            log.exception("ensure_staff_countries in admin_assign")
        target_id = int(target_id)
        code_in = str(country_code or "").strip().upper()
        if not code_in:
            raise GameError("کد کشور خالی است")
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (target_id,))
        if not p:
            raise GameError("بازیکن یافت نشد")
        c = await self.db.fetchrow(
            "SELECT * FROM ng_countries WHERE UPPER(country_code)=$1", (code_in,)
        )
        if not c and code_in in ("HELPER", "MSTAFF", "ASTAFF", "COSTAFF"):
            try:
                await self.ensure_staff_countries()
            except Exception:
                pass
            c = await self.db.fetchrow(
                "SELECT * FROM ng_countries WHERE UPPER(country_code)=$1", (code_in,)
            )
        if not c:
            raise GameError(f"کشور «{code_in}» یافت نشد — یک‌بار ربات را ری‌استارت کنید یا دوباره تلاش کنید")
        code = str(c["country_code"])
        owner = c.get("owner_player_id")
        et = str(c.get("entity_type") or "country")
        if owner is not None and str(owner).strip() != "" and int(owner) != target_id:
            if et == "staff_hidden":
                await self.db.execute(
                    "UPDATE ng_countries SET owner_player_id=NULL WHERE country_code=$1",
                    (code,),
                )
            else:
                raise GameError(f"این کشور الان بازیکن دیگری دارد (id={owner})")
        # free any other country still bound to this player
        live = None
        try:
            live = await self.resolve_country_for_player(target_id)
        except Exception:
            live = p.get("country_code")
        now = datetime.now(timezone.utc).isoformat()
        max_hp = float(c.get("max_hp") or 1000) or 1000.0
        hp = float(c.get("hp") or 0)
        if hp <= 0 or int(c.get("is_destroyed") or 0) == 1:
            hp = max_hp
        async with self.db.transaction() as tx:
            # detach other owned countries
            await tx.execute(
                """
                UPDATE ng_countries
                SET owner_player_id=NULL, claimed_at=NULL
                WHERE owner_player_id=$1 AND UPPER(country_code)<>$2
                """,
                (target_id, code.upper()),
            )
            if live and str(live).upper() != code.upper():
                await tx.execute(
                    """
                    UPDATE ng_countries
                    SET owner_player_id=NULL, claimed_at=NULL
                    WHERE UPPER(country_code)=$1
                    """,
                    (str(live).upper(),),
                )
            await tx.execute(
                """
                UPDATE ng_countries
                SET owner_player_id=$1, is_destroyed=0, hp=$2, max_hp=$3, claimed_at=$4
                WHERE UPPER(country_code)=$5
                """,
                (target_id, hp, max_hp, now, code.upper()),
            )
            await tx.execute(
                """
                UPDATE ng_players
                SET country_code=$1, destroy_cooldown_until=NULL
                WHERE player_id=$2
                """,
                (code, target_id),
            )
        # hardcore unlock outside txn
        try:
            await self.clear_hardcore_lock(target_id)
        except Exception:
            log.exception("clear hardcore on assign")
        try:
            await self.db.execute(
                "UPDATE ng_players SET hardcore_dead=0 WHERE player_id=$1",
                (target_id,),
            )
        except Exception:
            pass
        # verify
        verify = await self.db.fetchrow(
            "SELECT owner_player_id, hp, is_destroyed FROM ng_countries WHERE UPPER(country_code)=$1",
            (code.upper(),),
        )
        prow = await self.db.fetchrow(
            "SELECT country_code FROM ng_players WHERE player_id=$1", (target_id,)
        )
        if not verify or int(verify.get("owner_player_id") or 0) != target_id:
            raise GameError("تخصیص کشور در دیتابیس ثبت نشد — دوباره تلاش کنید")
        if not prow or str(prow.get("country_code") or "").upper() != code.upper():
            await self.db.execute(
                "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
                (code, target_id),
            )
        try:
            await self.admin_log(int(actor), "assign_country", f"{target_id}->{code}")
        except Exception:
            pass
        label = await self.country_label(code)
        return (
            f"✅ کشور تنظیم شد."
            + chr(10)
            + f"بازیکن: {target_id}"
            + chr(10)
            + f"کشور: {label}"
            + chr(10)
            + f"کد: {code}"
            + chr(10)
            + f"HP: {int(hp)}/{int(max_hp)}"
            + chr(10)
            + "قفل هاردکور این بازیکن برداشته شد."
        )

    async def owner_force_country(self, actor: int, target_pid: int, code: str) -> str:
        """Owner-only: assign any country (including staff codes) to a player after freeing old."""
        if not self.is_owner(int(actor)):
            raise GameError("فقط مالک")
        code = str(code or "").upper().strip()
        target_pid = int(target_pid)
        try:
            await self.ensure_staff_countries()
        except Exception:
            pass
        row = await self.db.fetchrow(
            "SELECT country_code FROM ng_countries WHERE UPPER(country_code)=$1", (code,)
        )
        if not row:
            raise GameError("کشور یافت نشد")
        # free target old
        await self.db.execute(
            "UPDATE ng_countries SET owner_player_id=NULL WHERE owner_player_id=$1 AND country_code<>$2",
            (target_pid, code),
        )
        # if country has another owner, free them
        await self.db.execute(
            "UPDATE ng_countries SET owner_player_id=NULL WHERE country_code=$1 AND owner_player_id IS DISTINCT FROM $2",
            (code, target_pid),
        )
        await self.db.execute(
            "UPDATE ng_players SET country_code=NULL WHERE country_code=$1 AND player_id<>$2",
            (code, target_pid),
        )
        await self.db.execute(
            "UPDATE ng_countries SET owner_player_id=$1, is_destroyed=0 WHERE country_code=$2",
            (target_pid, code),
        )
        await self.db.execute(
            "UPDATE ng_players SET country_code=$1 WHERE player_id=$2",
            (code, target_pid),
        )
        await self.admin_log(int(actor), "force_country", f"{target_pid}->{code}")
        return f"✅ کشور {code} برای بازیکن {target_pid} تنظیم شد."

    async def list_free_countries_for_assign(
        self, page: int = 0, page_size: int = 20, *, include_staff: bool = False
    ):
        """Countries available for owner assign. Staff codes included when include_staff."""
        page = max(0, int(page))
        page_size = max(5, min(30, int(page_size)))
        # ensure staff countries exist for owner lists
        if include_staff and getattr(self, "admin_sys", None):
            try:
                await self.admin_sys.seed_staff_countries()
            except Exception:
                log.exception("seed staff for assign list")
        if include_staff:
            rows = await self.db.fetch(
                """
                SELECT country_code, name_fa, flag, entity_type, is_destroyed, hp, max_hp, owner_player_id
                FROM ng_countries
                WHERE COALESCE(is_destroyed,0)=0
                  AND (
                    owner_player_id IS NULL
                    OR COALESCE(entity_type,'country') = 'staff_hidden'
                  )
                ORDER BY
                  CASE WHEN COALESCE(entity_type,'country')='staff_hidden' THEN 0 ELSE 1 END,
                  name_fa
                """
            )
        else:
            rows = await self.db.fetch(
                """
                SELECT country_code, name_fa, flag, entity_type, is_destroyed, hp, max_hp, owner_player_id
                FROM ng_countries
                WHERE owner_player_id IS NULL
                  AND COALESCE(entity_type, 'country') <> 'staff_hidden'
                ORDER BY name_fa
                """
            )
        free = []
        for r in (rows or []):
            code = str(r.get("country_code") or "").upper()
            if not code or self.is_un_country(code):
                continue
            free.append(r)
        total = len(free)
        start = page * page_size
        chunk = free[start : start + page_size]
        return chunk, total


    async def reset_player(self, actor: int, target_id: int) -> str:
        """Free player country and progress; keep identity, bans, audit logs.

        PostgreSQL-safe: essential ownership changes are in one short transaction.
        Optional cleanup runs outside that transaction so a missing table/column
        cannot abort the whole reset with "current transaction is aborted".
        """
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        if int(target_id) == int(self.owner_id or 0):
            raise GameError("ریست مالک / سازمان ملل مجاز نیست.")
        try:
            if self.is_owner(int(target_id)):
                raise GameError("ریست مالک‌های سیستم مجاز نیست.")
        except GameError:
            raise
        except Exception:
            pass
        target_id = int(target_id)
        p = await self.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (target_id,))
        if not p:
            raise GameError("بازیکن یافت نشد")
        code = await self.resolve_country_for_player(target_id)
        if not code:
            code = p.get("country_code")
        if code and str(code).upper() in (str(UN_CODE).upper(), "UN", "UN2", "UN3"):
            raise GameError("کشور سازمان ملل قابل ریست از این مسیر نیست.")
        label = await self.country_label(code) if code else "بدون کشور"

        owned_rows = await self.db.fetch(
            "SELECT country_code FROM ng_countries WHERE owner_player_id=$1",
            (target_id,),
        )
        codes: list[str] = []
        for r in owned_rows:
            cc = str(r.get("country_code") or "").strip()
            if cc and cc not in codes:
                codes.append(cc)
        if code and str(code) not in codes:
            codes.append(str(code))
        codes = [c for c in codes if str(c).upper() not in ("UN", "UN2", "UN3", "")]

        # Essential ownership free — only known-safe columns
        async with self.db.transaction() as tx:
            for cc in codes:
                await tx.execute(
                    """
                    UPDATE ng_countries SET
                        owner_player_id=NULL,
                        treasury=0,
                        daily_income=0,
                        daily_expense=0,
                        hp=1000,
                        max_hp=1000,
                        double_hp=0,
                        is_destroyed=0,
                        claimed_at=NULL
                    WHERE country_code=$1
                    """,
                    (cc,),
                )
            await tx.execute(
                "UPDATE ng_players SET country_code=NULL WHERE player_id=$1",
                (target_id,),
            )

        async def _safe(sql: str, args: tuple = ()) -> None:
            try:
                await self.db.execute(sql, args)
            except Exception:
                log.debug("reset cleanup skip: %s", sql[:80], exc_info=True)

        for cc in codes:
            await _safe("DELETE FROM ng_inventory WHERE country_code=$1", (cc,))
            await _safe("DELETE FROM ng_buildings WHERE country_code=$1", (cc,))
            await _safe("DELETE FROM ng_war_state WHERE country_code=$1", (cc,))
            await _safe("DELETE FROM ng_workshop WHERE country_code=$1", (cc,))
            await _safe("DELETE FROM ng_workshop_jobs WHERE country_code=$1", (cc,))
            await _safe(
                "UPDATE ng_market SET status='cancelled' WHERE seller_country=$1 AND status='open'",
                (cc,),
            )
            await _safe(
                "UPDATE ng_peace SET status='expired' WHERE (a_code=$1 OR b_code=$1) AND status IN ('pending','active')",
                (cc,),
            )
            await _safe(
                "UPDATE ng_countries SET peace_penalty_until=NULL WHERE country_code=$1",
                (cc,),
            )
        await _safe("DELETE FROM ng_cart WHERE player_id=$1", (target_id,))
        await _safe(
            "UPDATE ng_players SET destroy_cooldown_until=NULL WHERE player_id=$1",
            (target_id,),
        )

        primary = codes[0] if codes else (code or "")
        try:
            await self.admin_log(actor, "player_reset", f"target={target_id} country={primary}")
        except Exception:
            log.exception("admin_log reset")
        try:
            await self.log_activity(
                "admin",
                f"ریست کاربر {target_id} — کشور {label} آزاد شد",
                primary or None,
                actor,
            )
        except Exception:
            log.exception("log_activity reset")
        lines = [
            f"✅ کاربر {target_id} ریست شد.",
            f"کشور قبلی: {label}",
            "اکنون می‌تواند کشور جدید انتخاب کند.",
            "بن بودن او تغییر نکرد. لاگ‌ها حفظ شدند.",
        ]
        return "\n".join(lines)



    # ---------- alliances (active peace) ----------

    async def set_double_hp(self, actor: int, code: str, enabled: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("فقط مالک")
        # ensure column exists (SQLite/Postgres)
        try:
            await self.db.execute(
                "ALTER TABLE ng_countries ADD COLUMN double_hp INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            pass
        c = await self.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        if not c:
            raise GameError("کشور یافت نشد")
        try:
            cur = int(c.get("double_hp") or 0) == 1
        except Exception:
            cur = False
        if enabled and cur:
            return "جان ۲ برابر از قبل فعال است."
        if not enabled and not cur:
            return "جان ۲ برابر از قبل غیرفعال است."
        hp = float(c["hp"])
        mx = float(c["max_hp"])
        if enabled:
            new_mx = mx * 2
            new_hp = min(hp * 2, new_mx)
            flag = 1
            msg = f"✅ جان ۲ برابر برای {c['name_fa']} فعال شد.\nسلامت: {int(new_hp)}/{int(new_mx)} ×۲"
        else:
            new_mx = max(1.0, mx / 2.0)
            new_hp = min(hp / 2.0 if cur else hp, new_mx)
            # when disabling, scale current hp back proportionally
            new_hp = min(hp / 2.0, new_mx)
            flag = 0
            msg = f"✅ جان ۲ برابر برای {c['name_fa']} غیرفعال شد.\nسلامت: {int(new_hp)}/{int(new_mx)}"
        await self.db.execute(
            "UPDATE ng_countries SET hp=$1, max_hp=$2, double_hp=$3 WHERE country_code=$4",
            (new_hp, new_mx, flag, code),
        )
        await self.admin_log(actor, "double_hp", f"{code}={flag}")
        return msg

    async def apply_defense_wear(self, code: str) -> str | None:
        """After being attacked, accumulate hits; every 20–40 hits destroy 1 defense unit."""
        import random
        row = await self.db.fetchrow(
            "SELECT * FROM ng_defense_hits WHERE country_code=$1", (code,)
        )
        if not row:
            break_at = random.randint(20, 40)
            try:
                await self.db.execute(
                    "INSERT INTO ng_defense_hits (country_code, hits, break_at) VALUES ($1,$2,$3)",
                    (code, 1, break_at),
                )
            except Exception:
                pass
            return None
        hits = int(row["hits"]) + 1
        break_at = int(row["break_at"] or 20)
        if hits < break_at:
            await self.db.execute(
                "UPDATE ng_defense_hits SET hits=$1 WHERE country_code=$2",
                (hits, code),
            )
            return None
        inv = await self.db.fetch(
            "SELECT * FROM ng_inventory WHERE country_code=$1 AND quantity>0", (code,)
        )
        defense = []
        for r in inv:
            meta = self._cat.get(r["item_code"], {})
            if meta.get("category") == "defense":
                defense.append(r)
        broken_name = None
        if defense:
            defense.sort(key=lambda r: -float(r["quantity"]))
            victim = defense[0]
            meta = self._cat.get(victim["item_code"], {})
            broken_name = meta.get("name_fa") or victim["item_code"]
            left = float(victim["quantity"]) - 1
            if left <= 0:
                await self.db.execute(
                    "DELETE FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                    (code, victim["item_code"]),
                )
            else:
                await self.db.execute(
                    "UPDATE ng_inventory SET quantity=$1 WHERE country_code=$2 AND item_code=$3",
                    (left, code, victim["item_code"]),
                )
        new_break = random.randint(20, 40)
        await self.db.execute(
            "UPDATE ng_defense_hits SET hits=0, break_at=$1 WHERE country_code=$2",
            (new_break, code),
        )
        if broken_name:
            return f"پدافند «{broken_name}» پس از فشار حملات از بین رفت و باید دوباره خریداری شود."
        return None

    async def list_alliances(self) -> list[dict]:
        return await self.alliances.list_active()

    async def alliance_detail_text(self, peace_id: int) -> str:
        p = await self.db.fetchrow("SELECT * FROM ng_peace WHERE id=$1", (peace_id,))
        if not p:
            raise GameError("اتحاد یافت نشد")
        a = await self.country_label(p["country_a"])
        b = await self.country_label(p["country_b"])
        return (
            f"🤝 جزئیات اتحاد #{p['id']}\n\n"
            f"کشور اول: {a}\n"
            f"کشور دوم: {b}\n"
            f"وضعیت: {p['status']}\n"
            f"نوع: پیمان صلح / اتحاد موقت\n"
            f"مدت توافق: {p.get('duration_hours')} ساعت\n"
            f"شروع: {p.get('started_at') or '—'}\n"
            f"پایان: {p.get('ends_at') or '—'}\n"
            f"درخواست‌دهنده: {p.get('requested_by') or '—'}"
        )

    async def alliances_summary_text(self) -> str:
        rows = await self.list_alliances()
        lines = [f"🤝 مدیریت اتحادها", f"تعداد اتحاد فعال: {len(rows)}", ""]
        for p in rows[:40]:
            a = await self.country_name_only(p["country_a"])
            b = await self.country_name_only(p["country_b"])
            lines.append(f"#{p['id']} {a} ↔ {b}")
        if not rows:
            lines.append("اتحاد فعالی ثبت نشده است.")
        return "\n".join(lines)

    async def get_owner_away(self) -> bool:
        v = await self.get_setting("owner_away", "0")
        return str(v) in ("1", "true", "yes", "on")

    async def set_owner_away(self, actor: int, enabled: bool) -> str:
        if not self.is_owner(actor):
            raise GameError("مجاز نیستید")
        await self.ensure_bot_settings_table()
        val = "1" if enabled else "0"
        row = await self.db.fetchrow("SELECT key FROM ng_bot_settings WHERE key=$1", ("owner_away",))
        if row:
            await self.db.execute(
                "UPDATE ng_bot_settings SET value=$1 WHERE key=$2", (val, "owner_away")
            )
        else:
            await self.db.execute(
                "INSERT INTO ng_bot_settings (key, value) VALUES ($1,$2)", ("owner_away", val)
            )
        await self.admin_log(actor, "owner_away", val)
        extra = ""
        if enabled:
            try:
                extra = await self.process_away_auto_queue(int(actor))
            except Exception:
                log.exception("process_away_auto_queue")
                extra = ""
            return (
                "🔕 حالت «در دسترس نیستم» فعال شد." + chr(10)
                + "بیانیه‌ها / NPT / قوانین از این به بعد خودکار تأیید می‌شوند."
                + (("" + chr(10) + extra) if extra else "")
            )
        return "🔔 حالت «در دسترس نیستم» غیرفعال شد. موارد جدید نیاز به تأیید دستی دارند."

    async def process_away_auto_queue(self, actor: int) -> str:
        """Approve pending NPT + laws immediately when away turns on."""
        import random
        lines = []
        # NPT
        n_ok = 0
        try:
            pending = await self.pending_npt_list()
            for r in pending or []:
                try:
                    await self.review_npt(int(r["id"]), True, int(actor))
                    n_ok += 1
                except Exception:
                    log.exception("auto npt %s", r.get("id"))
        except Exception:
            log.exception("auto npt list")
        if n_ok:
            lines.append(f"☢ درخواست NPT خودکار تأیید شد: {n_ok}")
        # Laws
        l_ok = 0
        try:
            laws = await self.control.pending_laws()
            for law in laws or []:
                try:
                    bonus = float(random.randint(1_000_000, 5_000_000))
                    await self.control.review_law(int(law["id"]), int(actor), True, bonus)
                    l_ok += 1
                except Exception:
                    log.exception("auto law %s", law.get("id"))
        except Exception:
            log.exception("auto law list")
        if l_ok:
            lines.append(f"📜 قانون در صف تأیید خودکار شد: {l_ok} (پاداش ۱ تا ۵ میلیون)")
        # Statements already auto in submit_statement
        return chr(10).join(lines) if lines else "صف انتظاری برای تأیید خودکار نبود."

    async def owner_admin_summary(self) -> str:
        """Dashboard text shown on /admin."""
        lines = ["🛡 خلاصه وضعیت پنل مالک", "━━━━━━━━━━━━━━"]
        try:
            la = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_laws WHERE status='approved'"
            )
            lr = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_laws WHERE status='rejected'"
            )
            lp = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_laws WHERE status='pending'"
            )
            lines.append(
                f"📜 قوانین — تصویب: {int((la or {}).get('c') or 0)} | "
                f"رد: {int((lr or {}).get('c') or 0)} | "
                f"در انتظار: {int((lp or {}).get('c') or 0)}"
            )
        except Exception:
            lines.append("📜 قوانین — نامشخص")
        try:
            sa = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_statements WHERE status='approved'"
            )
            sp = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_statements WHERE status='pending'"
            )
            sr = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_statements WHERE status='rejected'"
            )
            lines.append(
                f"📣 بیانیه‌ها — تأیید: {int((sa or {}).get('c') or 0)} | "
                f"رد: {int((sr or {}).get('c') or 0)} | "
                f"در انتظار: {int((sp or {}).get('c') or 0)}"
            )
        except Exception:
            lines.append("📣 بیانیه‌ها — نامشخص")
        try:
            np = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_npt_requests WHERE status='pending'"
            )
            na = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_npt_requests WHERE status='approved'"
            )
            lines.append(
                f"☢ NPT — تأییدشده: {int((na or {}).get('c') or 0)} | "
                f"در انتظار: {int((np or {}).get('c') or 0)}"
            )
        except Exception:
            lines.append("☢ NPT — نامشخص")
        try:
            total_p = await self.db.fetchrow("SELECT COUNT(*) AS c FROM ng_players")
            owned = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_countries WHERE owner_player_id IS NOT NULL"
            )
            lines.append(
                f"👥 بازیکنان ثبت‌شده: {int((total_p or {}).get('c') or 0)} | "
                f"کشور دارای رهبر: {int((owned or {}).get('c') or 0)}"
            )
        except Exception:
            pass
        try:
            # players joined last 24h if joined_at exists
            from datetime import timedelta
            since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            new_p = await self.db.fetchrow(
                "SELECT COUNT(*) AS c FROM ng_players WHERE joined_at IS NOT NULL AND joined_at >= $1",
                (since,),
            )
            lines.append(f"🆕 بازیکن جدید ۲۴ساعته: {int((new_p or {}).get('c') or 0)}")
        except Exception:
            pass
        try:
            away = await self.get_owner_away()
            shop = await self.is_shop_locked_by_owner()
            war = await self.is_war_open()
            lines.append("━━━━━━━━━━━━━━")
            lines.append(f"🔕 در دسترس نیستم: {'فعال' if away else 'خاموش'}")
            lines.append(f"🔒 قفل فروشگاه: {'فعال' if shop else 'خاموش'}")
            lines.append(f"⚔️ جنگ: {'باز' if war else 'بسته'}")
        except Exception:
            pass
        return chr(10).join(lines)


    async def lucky_spin_panel(self, pid: int) -> str:
        from modules.ng.lucky_spin import status, panel_text, ensure_tables
        await ensure_tables(self.db)
        st = await status(self.db, int(pid), bypass_cooldown=self.is_owner(int(pid)))
        return panel_text(st)

    async def lucky_spin(self, pid: int) -> str:
        """Spin wheel; grant prize to player's country. One per 6h (owners unlimited)."""
        from modules.ng.lucky_spin import status, pick_prize, mark_spin, format_wait, ensure_tables
        from modules.ng.oil_resource import add_stock, get_stock
        await ensure_tables(self.db)
        pid = int(pid)
        is_owner = bool(self.is_owner(pid))
        st = await status(self.db, pid, bypass_cooldown=is_owner)
        if not st.get("ready"):
            raise GameError(
                f"هنوز زود است. {format_wait(int(st.get('wait_sec') or 0))} صبر کنید."
            )
        code = await self.player_country(pid)
        if not code:
            raise GameError("ابتدا کشور انتخاب کنید، بعد چرخ شانس را بچرخانید.")
        # ownership check
        own = await self.db.fetchrow(
            "SELECT owner_player_id, treasury FROM ng_countries WHERE country_code=$1",
            (code,),
        )
        if not own or int(own.get("owner_player_id") or 0) != pid:
            raise GameError("مالکیت کشور معتبر نیست.")

        prize_id, label, kind, payload = pick_prize()
        granted_detail = label

        try:
            if kind == "money":
                amount = float(int(payload))
                new_t = float(own.get("treasury") or 0) + amount
                await self.db.execute(
                    "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2 AND owner_player_id=$3",
                    (new_t, code, pid),
                )
                try:
                    await self.sync_cash_from_country(code)
                except Exception:
                    log.exception("spin cash sync")
                granted_detail = f"{int(amount):,} پول"

            elif kind == "oil":
                barrels = float(int(payload))
                before = await get_stock(self.db, code)
                after = await add_stock(self.db, code, barrels)
                if after + 1e-6 < before + barrels:
                    raise GameError("واریز نفت ناموفق بود")
                granted_detail = f"{int(barrels)} بشکه نفت"

            elif kind == "item":
                item_code, qty = payload
                item_code = str(item_code)
                qty = int(qty)
                if qty <= 0:
                    raise GameError("مقدار جایزه نامعتبر")
                meta = (self._cat.get(item_code) if getattr(self, "_cat", None) else None) or {}
                name_fa = meta.get("name_fa") or item_code
                # use shared inventory helper (same as shop/aid)
                await self.add_inventory(code, item_code, float(qty))
                if int(meta.get("is_building") or 0):
                    from datetime import datetime, timezone
                    now = datetime.now(timezone.utc).isoformat()
                    for _ in range(qty):
                        nid = await self.db.fetchrow(
                            "SELECT COALESCE(MAX(id),0)+1 AS id FROM ng_buildings"
                        )
                        await self.db.execute(
                            "INSERT INTO ng_buildings (id, country_code, building_code, level, built_at, active) "
                            "VALUES ($1,$2,$3,1,$4,1)",
                            (int(nid["id"]), code, item_code, now),
                        )
                    try:
                        await self.recalc_income(code)
                    except Exception:
                        log.exception("spin recalc")
                # verify inventory row exists with positive qty
                inv = await self.db.fetchrow(
                    "SELECT quantity FROM ng_inventory WHERE country_code=$1 AND item_code=$2",
                    (code, item_code),
                )
                if not inv or float(inv.get("quantity") or 0) <= 0:
                    raise GameError(f"واریز آیتم {name_fa} به انبار ناموفق بود")
                granted_detail = f"{qty} × {name_fa}"
            else:
                raise GameError("جایزه نامعتبر")
        except GameError:
            raise
        except Exception as e:
            log.exception("lucky_spin grant failed prize=%s pid=%s", prize_id, pid)
            raise GameError(f"خطا در واریز جایزه: {e}")

        # only mark cooldown after successful grant
        try:
            await mark_spin(self.db, pid, label)
        except Exception:
            log.exception("mark_spin")
        try:
            await self.log_activity("lucky_spin", f"چرخ شانس: {label}", code, pid)
        except Exception:
            log.exception("spin log")

        return (
            "🎉 خوش‌شانس بودی!\n"
            "━━━━━━━━━━━━\n"
            f"✅ برنده شدی: {granted_detail}\n"
            f"🏷 {label}\n"
            "📦 جایزه به دارایی/انبار کشورت اضافه شد."
        )

    def _make_ref_code(self, pid: int) -> str:
        return f"WW{int(pid)}"

    async def ensure_referral_row(self, pid: int) -> dict:
        row = await self.db.fetchrow("SELECT * FROM ng_referrals WHERE player_id=$1", (pid,))
        if row:
            return row
        code = self._make_ref_code(pid)
        await self.db.execute(
            "INSERT INTO ng_referrals (player_id, referral_code) VALUES ($1,$2)",
            (pid, code),
        )
        return await self.db.fetchrow("SELECT * FROM ng_referrals WHERE player_id=$1", (pid,))

    async def referral_panel_text(self, pid: int, bot_username: str | None = None) -> str:
        row = await self.ensure_referral_row(pid)
        code = row["referral_code"]
        kids = await self.db.fetch(
            "SELECT player_id FROM ng_referrals WHERE referrer_id=$1", (pid,)
        )
        names = []
        for k in kids[:30]:
            p = await self.db.fetchrow(
                "SELECT username, display_name FROM ng_players WHERE player_id=$1",
                (k["player_id"],),
            )
            names.append((p or {}).get("display_name") or (p or {}).get("username") or str(k["player_id"]))
        referrer_txt = "بدون دعوت‌کننده"
        if row.get("referrer_id"):
            rp = await self.db.fetchrow(
                "SELECT username, display_name FROM ng_players WHERE player_id=$1",
                (int(row["referrer_id"]),),
            )
            referrer_txt = (rp or {}).get("display_name") or (rp or {}).get("username") or str(row["referrer_id"])
        link_line = f"لینک: https://ble.ir/{bot_username}?start={code}" if bot_username else ""
        lines = [
            "هی! می‌دونستی می‌تونی با دعوت دوستات هم خودت و هم دوستت پول بگیرین؟ 😍",
            "",
            f"کد دعوت شما: {code}",
        ]
        if link_line:
            lines.append(link_line)
        lines += [
            "",
            f"پاداش دعوت‌شونده: {int(self.REF_INVITEE_REWARD):,} تومان",
            f"پاداش دعوت‌کننده: {int(self.REF_REFERRER_REWARD):,} تومان",
            "",
            f"تعداد زیرمجموعه‌ها: {len(kids)} نفر",
            f"شما زیرمجموعه چه کسی هستید؟ {referrer_txt}",
            "",
            "افرادی که دعوت کرده‌اید:",
        ]
        if names:
            lines.extend(f"• {n}" for n in names)
        else:
            lines.append("هنوز کسی با کد شما وارد نشده.")
        return "\n".join(lines)

    async def apply_referral_code(self, pid: int, code: str) -> str:
        """Bind invitee to referrer and pay both sides (atomic). Pays cash + country treasury."""
        pid = int(pid)
        raw = str(code or "").strip()
        # normalize: strip spaces, @, zero-width, persian digits
        trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        raw = raw.translate(trans)
        for ch in ("\u200c", "\u200f", "\u200e", " ", "\t", "@"):
            raw = raw.replace(ch, "")
        code_u = raw.upper()
        if not code_u:
            raise GameError("کد خالی است")

        me = await self.ensure_referral_row(pid)
        if me.get("referrer_id"):
            raise GameError("شما قبلاً دعوت‌کننده ثبت کرده‌اید.")
        my_own = str(me.get("referral_code") or "").upper().replace(" ", "")
        candidates_self = {my_own, my_own.removeprefix("WW"), f"WW{my_own.removeprefix('WW')}"}
        if code_u in candidates_self or code_u.removeprefix("WW") in candidates_self:
            raise GameError("نمی‌توانید کد خودتان را وارد کنید.")

        owner_row = None
        variants = []
        for cand in (code_u, code_u.removeprefix("WW"), f"WW{code_u.removeprefix('WW')}"):
            c = (cand or "").strip().upper()
            if c and c not in variants:
                variants.append(c)
        for cand in variants:
            try:
                owner_row = await self.db.fetchrow(
                    "SELECT * FROM ng_referrals WHERE UPPER(TRIM(COALESCE(referral_code,'')))=$1",
                    (cand,),
                )
            except Exception:
                owner_row = None
            if owner_row:
                break
            try:
                owner_row = await self.db.fetchrow(
                    "SELECT * FROM ng_referrals WHERE REPLACE(UPPER(TRIM(COALESCE(referral_code,''))),' ','')=$1",
                    (cand.replace(" ", ""),),
                )
            except Exception:
                owner_row = None
            if owner_row:
                break
        if not owner_row:
            digits = code_u.removeprefix("WW")
            if digits.isdigit():
                cand_pid = int(digits)
                try:
                    await self.ensure_referral_row(cand_pid)
                    owner_row = await self.db.fetchrow(
                        "SELECT * FROM ng_referrals WHERE player_id=$1", (cand_pid,)
                    )
                except Exception:
                    log.exception("referral by pid")
                    owner_row = None

        if not owner_row:
            raise GameError("کد دعوت نامعتبر است. کد را دقیق وارد کنید (مثال: WW123456).")

        rid = int(owner_row["player_id"])
        if rid == pid:
            raise GameError("نمی‌توانید کد خودتان را وارد کنید.")
        rp = await self.db.fetchrow("SELECT player_id FROM ng_players WHERE player_id=$1", (rid,))
        if not rp:
            raise GameError("دعوت‌کننده معتبر نیست.")

        my_code = await self.player_country(pid)
        ref_code_c = await self.player_country(rid)
        if not my_code:
            try:
                await self.db.execute(
                    """CREATE TABLE IF NOT EXISTS ng_pending_referral (
                        player_id BIGINT PRIMARY KEY,
                        code TEXT NOT NULL,
                        created_at TEXT
                    )"""
                )
                from datetime import datetime, timezone
                await self.db.execute(
                    """
                    INSERT INTO ng_pending_referral (player_id, code, created_at) VALUES ($1,$2,$3)
                    ON CONFLICT (player_id) DO UPDATE SET code=$2, created_at=$3
                    """,
                    (pid, code_u, datetime.now(timezone.utc).isoformat()),
                )
            except Exception:
                log.exception("save pending referral")
            return (
                f"🎟 کد دعوت «{code_u}» ذخیره شد.\n"
                "بعد از انتخاب کشور به‌صورت خودکار اعمال می‌شود."
            )
        if not ref_code_c:
            raise GameError("دعوت‌کننده هنوز کشور ندارد؛ بعداً تلاش کنید.")

        invitee_pay = float(getattr(self, "REF_INVITEE_REWARD", 30_000_000) or 30_000_000)
        referrer_pay = float(getattr(self, "REF_REFERRER_REWARD", 30_000_000) or 30_000_000)
        if invitee_pay <= 0:
            invitee_pay = 30_000_000.0
        if referrer_pay <= 0:
            referrer_pay = 30_000_000.0
        now = datetime.now(timezone.utc).isoformat()

        async with self.db.transaction() as tx:
            cur = await tx.fetchrow("SELECT * FROM ng_referrals WHERE player_id=$1", (pid,))
            if cur and cur.get("referrer_id"):
                raise GameError("شما قبلاً دعوت‌کننده ثبت کرده‌اید.")
            await tx.execute(
                "UPDATE ng_referrals SET referrer_id=$1, bound_at=$2, invitee_reward=$3, referrer_reward=$4 WHERE player_id=$5",
                (rid, now, invitee_pay, referrer_pay, pid),
            )
            me_c = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (my_code,))
            ref_c = await tx.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (ref_code_c,))
            if not me_c or not ref_c:
                raise GameError("کشور دعوت‌کننده یا دعوت‌شونده پیدا نشد.")
            me_treasury = float(me_c.get("treasury") or 0) + invitee_pay
            ref_treasury = float(ref_c.get("treasury") or 0) + referrer_pay
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (me_treasury, my_code),
            )
            await tx.execute(
                "UPDATE ng_countries SET treasury=$1 WHERE country_code=$2",
                (ref_treasury, ref_code_c),
            )

        # persistent cash (survives season reset)
        try:
            await self.set_player_cash(pid, await self.get_player_cash(pid) + invitee_pay)
            await self.set_player_cash(rid, await self.get_player_cash(rid) + referrer_pay)
            # treasury already includes reward; sync cash from country so they stay aligned
            await self.sync_cash_from_country(my_code)
            await self.sync_cash_from_country(ref_code_c)
        except Exception:
            log.exception("referral cash sync")

        try:
            await self.ledger_write("referral_invitee", invitee_pay, pid, to_c=my_code, reason=code_u)
            await self.ledger_write("referral_referrer", referrer_pay, rid, to_c=ref_code_c, reason=code_u)
        except Exception:
            log.exception("referral ledger")

        try:
            await self.log_activity(
                "dm_notice",
                f"🎁 یک نفر با کد دعوت شما وارد شد و {int(referrer_pay):,} تومان به خزانه‌تان اضافه شد.",
                None,
                rid,
            )
        except Exception:
            log.exception("referral dm")

        return (
            "✅ کد دعوت با موفقیت ثبت شد.\n"
            f"پاداش شما: {int(invitee_pay):,} تومان\n"
            f"پاداش دعوت‌کننده: {int(referrer_pay):,} تومان"
        )

    async def referral_stats_text(self) -> str:
        rows = await self.db.fetch("SELECT * FROM ng_referrals WHERE referrer_id IS NOT NULL")
        total = len(rows)
        paid = sum(float(r.get("invitee_reward") or 0) + float(r.get("referrer_reward") or 0) for r in rows)
        counts: dict = {}
        for r in rows:
            rid = int(r["referrer_id"])
            counts[rid] = counts.get(rid, 0) + 1
        top = sorted(counts.items(), key=lambda x: -x[1])[:10]
        lines = [
            "📊 آمار دعوت",
            f"دعوت‌های موفق: {total}",
            f"مجموع پاداش پرداخت‌شده: {int(paid):,}",
            "",
            "برترین دعوت‌کنندگان:",
        ]
        if not top:
            lines.append("—")
        for rid, n in top:
            p = await self.db.fetchrow(
                "SELECT username, display_name FROM ng_players WHERE player_id=$1", (rid,)
            )
            name = (p or {}).get("display_name") or (p or {}).get("username") or str(rid)
            lines.append(f"• {name}: {n} نفر")
        return "\n".join(lines)

