"""Staff duty panel + owner admin management UI (Bale inline)."""
from __future__ import annotations

import logging
from modules.ng.admin_system import RANK_FA, RANK_ORDER, rank_label, parse_jail_duration, has_perm

log = logging.getLogger(__name__)


def _ik(rows):
    from bot.ng_ui import ik
    return ik(rows)


async def handle_admin_text(game, bot, message, pid, text, reply, out=None) -> bool:
    """Return True if handled."""
    t = (text or "").strip()
    low = t.lower()
    if low not in ("/admin", "/aduty", "admin", "aduty"):
        return False
    adm = getattr(game, "admin_sys", None)
    if not adm:
        await reply(message, "سیستم ادمین هنوز آماده نیست.")
        return True
    rank = await adm.get_rank(pid)
    if not rank:
        await reply(message, "❌ شما عضو تیم مدیریت نیستید.")
        return True
    try:
        msg, newly = await adm.go_on_duty(pid)
    except PermissionError as e:
        await reply(message, f"❌ {e}")
        return True
    except Exception as e:
        log.exception("on duty")
        await reply(message, f"❌ {e}")
        return True
    body = msg + "\n\n" + await adm.duty_status_text(pid) + "\n\nپنل مدیریت:"
    rows = adm.main_panel_rows(rank)
    await reply(message, body, _ik(rows))
    if newly:
        # announce to main group
        try:
            name = None
            p = await game.db.fetchrow("SELECT display_name, username FROM ng_players WHERE player_id=$1", (int(pid),))
            if p:
                name = p.get("display_name") or p.get("username")
            name = name or str(pid)
            gref = await game.get_main_group()
            if gref and hasattr(bot, "send_message"):
                await bot.send_message(
                    gref,
                    f"ادمین {name} تایم کاری خود را آغاز کرد و On Duty شد.",
                )
        except Exception:
            log.exception("duty announce on")
    return True


async def handle_admin_callback(game, bot, cq, pid, data, out, reply_message=None) -> bool:
    if not data.startswith("ad:"):
        return False
    adm = getattr(game, "admin_sys", None)
    if not adm:
        await out("❌ سیستم ادمین آماده نیست.")
        return True
    rank = await adm.get_rank(pid)
    st = await adm.get_staff(pid)
    # Owner/creator can use without duty for owner panel; others need on duty for most
    on_duty = st and str(st.get("duty_status")) == "on"
    if data == "ad:offduty":
        try:
            msg = await adm.go_off_duty(pid)
        except Exception as e:
            msg = f"❌ {e}"
        await out(msg)
        try:
            p = await game.db.fetchrow("SELECT display_name, username FROM ng_players WHERE player_id=$1", (int(pid),))
            name = (p or {}).get("display_name") or (p or {}).get("username") or str(pid)
            gref = await game.get_main_group()
            if gref and hasattr(bot, "send_message"):
                await bot.send_message(gref, f"ادمین {name} تایم کاری خود را به اتمام رساند و Off Duty شد.")
        except Exception:
            log.exception("duty announce off")
        return True

    if data == "ad:home" or data == "ad:status":
        if not rank:
            await out("❌ رنک مدیریتی ندارید.")
            return True
        body = await adm.duty_status_text(pid)
        await out(body + "\n\nپنل:", _ik(adm.main_panel_rows(rank)))
        return True

    if not rank:
        await out("❌ دسترسی ندارید.")
        return True

    # require duty for staff tools (creator may bypass)
    if not on_duty and rank != "creator" and not data.startswith("ad:owner"):
        await out("ابتدا با /admin یا /aduty وارد On Duty شوید.")
        return True

    if data == "ad:players":
        if not await adm.check_perm(pid, "players.view"):
            await out("❌ مجوز ندارید.")
            return True
        rows = await game.db.fetch(
            "SELECT player_id, username, display_name, country_code FROM ng_players ORDER BY last_seen_at DESC NULLS LAST LIMIT 15"
        )
        lines = ["👤 آخرین بازیکنان:", ""]
        btns = []
        for r in rows or []:
            nm = r.get("display_name") or r.get("username") or r["player_id"]
            lines.append(f"• {nm} | {r.get('country_code') or '—'} | `{r['player_id']}`")
            btns.append([(f"{nm}"[:28], f"ad:pv:{r['player_id']}")])
        btns.append([("🔍 سرچ با ID", "ad:psearch")])
        btns.append([("↩️ پنل اصلی", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data == "ad:psearch":
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_player_search")
        await out("شناسه عددی بازیکن را بفرستید:", _ik([cancel_row(), [("↩️ پنل اصلی", "ad:home")]]))
        return True

    if data.startswith("ad:pv:"):
        tid = int(data.split(":")[-1])
        await _show_player_admin(game, adm, pid, tid, out)
        return True

    if data.startswith("ad:warn:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "players.warn"):
            await out("❌ مجوز Warning ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_warn", target=tid)
        await out(f"متن اخطار برای `{tid}` را بفرستید:", _ik([cancel_row(), [("↩️ پنل", "ad:home")]]))
        return True

    if data.startswith("ad:jail:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "players.jail"):
            await out("❌ مجوز Jail ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_jail_dur", target=tid)
        await out(
            f"مدت Jail برای `{tid}` را بفرستید.\nمثال: `15 د` یا `2 س`\nحداقل ۱۵ دقیقه، حداکثر ۵ ساعت.",
            _ik([cancel_row(), [("↩️ پنل", "ad:home")]]),
        )
        return True

    if data.startswith("ad:unjail:"):
        tid = int(data.split(":")[-1])
        try:
            msg = await adm.unjail_player(pid, tid)
        except Exception as e:
            msg = f"❌ {e}"
        await out(msg, _ik([[("👤 پروفایل", f"ad:pv:{tid}")], [("↩️ پنل", "ad:home")]]))
        try:
            gref = await game.get_main_group()
            if gref and hasattr(bot, "send_message"):
                await bot.send_message(gref, f"🔓 پلیر {tid} توسط ادمین {pid} از حبس موقت خارج شد.")
        except Exception:
            pass
        return True

    if data == "ad:tickets":
        # list open tickets from existing schema
        try:
            rows = await game.db.fetch(
                "SELECT id, player_id, status, created_at FROM ng_tickets WHERE COALESCE(status,'open') IN ('open','pending','new') ORDER BY id DESC LIMIT 20"
            )
        except Exception:
            rows = []
        lines = ["🎫 تیکت‌های در انتظار:", ""]
        btns = []
        if not rows:
            lines.append("موردی نیست.")
        for r in rows or []:
            lines.append(f"#{r['id']} — بازیکن {r.get('player_id')} — {r.get('status')}")
            btns.append([(f"تیکت #{r['id']}", f"ad:tix:{r['id']}")])
        btns.append([("↩️ پنل اصلی", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data.startswith("ad:tix:"):
        tid = int(data.split(":")[-1])
        try:
            row = await game.db.fetchrow("SELECT * FROM ng_tickets WHERE id=$1", (tid,))
        except Exception:
            row = None
        if not row:
            await out("تیکت پیدا نشد.", _ik([[("↩️", "ad:tickets")]]))
            return True
        body = (
            f"🎫 تیکت #{tid}\n"
            f"بازیکن: {row.get('player_id')}\n"
            f"وضعیت: {row.get('status')}\n"
            f"متن: {(row.get('body') or row.get('message') or row.get('text') or '—')[:500]}"
        )
        await out(
            body,
            _ik([
                [("✅ قبول رسیدگی", f"ad:tixok:{tid}")],
                [("↩️ تیکت‌ها", "ad:tickets"), ("↩️ پنل", "ad:home")],
            ]),
        )
        return True

    if data.startswith("ad:tixok:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "tickets.handle"):
            await out("❌ مجوز ندارید.")
            return True
        try:
            await game.db.execute(
                "UPDATE ng_tickets SET status='handled', handled_by=$1 WHERE id=$2",
                (int(pid), tid),
            )
        except Exception:
            try:
                await game.db.execute(
                    "UPDATE ng_tickets SET status='handled' WHERE id=$1",
                    (tid,),
                )
            except Exception:
                log.exception("ticket handle")
        await adm._bump_stat(pid, "tickets")
        await adm.log_action(pid, "ticket_handle", tid, "")
        await out(f"✅ تیکت #{tid} رسیدگی شد.", _ik([[("↩️", "ad:tickets")]]))
        return True

    if data in ("ad:rules", "ad:statements", "ad:countries"):
        label = {"ad:rules": "قوانین", "ad:statements": "بیانیه‌ها", "ad:countries": "کشورها"}[data]
        await out(
            f"بخش {label}: از سیستم فعلی بازی برای تأیید/رد استفاده می‌شود.\n"
            f"آمار رسیدگی در پروفایل ادمین ثبت می‌شود.",
            _ik([[("↩️ پنل اصلی", "ad:home")]]),
        )
        return True

    if data == "ad:helpers":
        if not await adm.check_perm(pid, "helpers.manage"):
            await out("❌ مجوز ندارید.")
            return True
        staff = await adm.list_staff()
        helpers = [s for s in staff if s.get("rank") in ("helper", "helper_manager")]
        lines = ["🛡 Helperها:", ""]
        btns = []
        for s in helpers:
            lines.append(f"• {s['player_id']} — {rank_label(s.get('rank'))} — {s.get('duty_status')}")
            btns.append([(f"{s['player_id']}", f"ad:staff:{s['player_id']}")])
        btns.append([("↩️ پنل", "ad:home")])
        await out("\n".join(lines) if helpers else "Helperای ثبت نشده.", _ik(btns))
        return True

    if data.startswith("ad:staff:"):
        tid = int(data.split(":")[-1])
        body = await adm.format_staff_profile(tid)
        await out(body, _ik([[("↩️", "ad:helpers")], [("↩️ پنل", "ad:home")]]))
        return True

    if data == "ad:owner" or data.startswith("ad:owner:"):
        if not await adm.check_perm(pid, "owner.panel") and not game.is_primary_owner(pid):
            await out("❌ فقط Creator")
            return True
        if data == "ad:owner":
            await out("👑 پنل مالک — مدیریت تیم و بازی", _ik(adm.owner_panel_rows()))
            return True
        sub = data.split(":")[2] if len(data.split(":")) > 2 else ""
        if sub == "list":
            staff = await adm.list_staff()
            lines = ["📋 تیم مدیریت:", ""]
            for s in staff:
                lines.append(
                    f"• {s['player_id']} — {rank_label(s.get('rank'))} — "
                    f"{'On' if s.get('duty_status')=='on' else 'Off'}"
                )
            await out("\n".join(lines) or "خالی", _ik([[("↩️", "ad:owner")]]))
            return True
        if sub == "add":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_owner_add")
            await out(
                "افزودن ادمین:\nابتدا ID عددی بازیکن را بفرستید.",
                _ik([cancel_row(), [("↩️", "ad:owner")]]),
            )
            return True
        if sub == "bc":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_owner_bc")
            await out("متن پیام همگانی به ادمین‌ها را بفرستید:", _ik([cancel_row()]))
            return True
        if sub in ("search", "jail", "eco", "mod", "rank"):
            await out(
                f"بخش {sub}: از سرچ بازیکن / لیست ادمین استفاده کنید.\n"
                f"تغییر رنک: ابتدا ادمین را از لیست انتخاب کنید.",
                _ik([[("📋 لیست", "ad:owner:list"), ("↩️", "ad:owner")]]),
            )
            return True

    await out("دکمه نامعتبر یا هنوز پیاده‌سازی نشده.", _ik([[("↩️ پنل", "ad:home")]]))
    return True


async def _show_player_admin(game, adm, admin_pid, tid, out):
    p = await game.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(tid),))
    if not p:
        await out("بازیکن پیدا نشد.", _ik([[("↩️", "ad:home")]]))
        return
    code = p.get("country_code")
    c = None
    if code:
        c = await game.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
    ban = None
    try:
        ban = await game.get_ban_info(int(tid))
    except Exception:
        pass
    jail = await adm.get_jail(int(tid))
    warns = await adm.list_player_warnings(int(tid), limit=5)
    lines = [
        f"👤 {p.get('display_name') or p.get('username') or tid}",
        f"ID: {tid}",
        f"کشور: {code or '—'}",
        f"پول/خزانه: {int(float((c or {}).get('treasury') or 0)):,}",
        f"درآمد روزانه: {int(float((c or {}).get('daily_income') or 0)):,}",
        f"HP: {int(float((c or {}).get('hp') or 0))}/{int(float((c or {}).get('max_hp') or 0))}",
        f"Ban: {'بله' if ban else 'خیر'}",
        f"Jail: {'فعال' if jail else 'خیر'}",
    ]
    if jail:
        lines.append(f"  تا: {jail.get('end_at')} | دلیل: {jail.get('reason')}")
    if warns:
        lines.append(f"اخطارها: {len(warns)} (آخرین: {warns[0].get('reason')[:40]})")
    rows = []
    if await adm.check_perm(admin_pid, "players.warn"):
        rows.append([("⚠️ Warning", f"ad:warn:{tid}")])
    if await adm.check_perm(admin_pid, "players.jail"):
        rows.append([("🔒 Jail", f"ad:jail:{tid}")])
    if await adm.check_perm(admin_pid, "players.unjail"):
        rows.append([("🔓 Unjail", f"ad:unjail:{tid}")])
    if await adm.check_perm(admin_pid, "players.money"):
        rows.append([("💰 پول", f"ad:money:{tid}")])
    if await adm.check_perm(admin_pid, "players.hp"):
        rows.append([("❤️ HP", f"ad:hp:{tid}")])
    rows.append([("↩️ بازیکنان", "ad:players"), ("↩️ پنل", "ad:home")])
    await out("\n".join(lines), _ik(rows))


async def handle_admin_pending(game, bot, message, pid, text, st, reply) -> bool:
    kind = (st or {}).get("kind") or ""
    if not kind.startswith("ad_"):
        return False
    from bot.ng_ui import _clear_pending, _set_pending, cancel_row, ik
    adm = getattr(game, "admin_sys", None)
    if not adm:
        await _clear_pending(game, pid)
        await reply(message, "سیستم ادمین آماده نیست.")
        return True

    if kind == "ad_player_search":
        raw = (text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        try:
            tid = int(raw.replace(",", "").replace(" ", ""))
        except Exception:
            await reply(message, "ID عددی معتبر بفرستید.")
            return True
        await _clear_pending(game, pid)
        # reuse show via reply text
        p = await game.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (tid,))
        if not p:
            await reply(message, "بازیکن پیدا نشد.", ik([[("↩️ پنل", "ad:home")]]))
            return True
        await reply(message, f"بازیکن `{tid}` پیدا شد. پروفایل:", ik([[("👤 باز کردن", f"ad:pv:{tid}")], [("↩️", "ad:home")]]))
        return True

    if kind == "ad_warn":
        tid = int(st.get("target"))
        reason = (text or "").strip()
        try:
            msg = await adm.warn_player(pid, tid, reason)
        except Exception as e:
            await reply(message, f"❌ {e}")
            return True
        await _clear_pending(game, pid)
        await reply(message, msg + "\n(برای بازیکن در PV ارسال می‌شود)", ik([[("👤 پروفایل", f"ad:pv:{tid}")]]))
        try:
            if hasattr(bot, "send_message"):
                await bot.send_message(int(tid), f"⚠️ اخطار مدیریتی:\n{reason}")
        except Exception:
            pass
        return True

    if kind == "ad_jail_dur":
        tid = int(st.get("target"))
        try:
            minutes = parse_jail_duration(text)
        except ValueError as e:
            await reply(message, f"❌ {e}")
            return True
        await _set_pending(game, pid, "ad_jail_reason", target=tid, minutes=minutes)
        await reply(message, f"مدت: {minutes} دقیقه.\nحالا دلیل Jail را بفرستید:")
        return True

    if kind == "ad_jail_reason":
        tid = int(st.get("target"))
        minutes = int(st.get("minutes") or 15)
        reason = (text or "").strip()
        await _set_pending(game, pid, "ad_jail_confirm", target=tid, minutes=minutes, reason=reason)
        await reply(
            message,
            f"پیش‌نمایش Jail:\nبازیکن: {tid}\nمدت: {minutes} دقیقه\nدلیل: {reason}\n\nبرای تأیید بنویسید: تأیید",
            ik([[("❌ لغو", "ad:home")]]),
        )
        return True

    if kind == "ad_jail_confirm":
        if (text or "").strip() not in ("تأیید", "تایید", "ok", "OK", "yes"):
            await reply(message, "برای تأیید کلمه «تأیید» را بفرستید یا لغو کنید.")
            return True
        tid = int(st.get("target"))
        minutes = int(st.get("minutes") or 15)
        reason = st.get("reason") or ""
        try:
            msg = await adm.jail_player(pid, tid, minutes, reason)
        except Exception as e:
            await _clear_pending(game, pid)
            await reply(message, f"❌ {e}")
            return True
        await _clear_pending(game, pid)
        await reply(message, msg, ik([[("👤", f"ad:pv:{tid}")], [("↩️", "ad:home")]]))
        try:
            gref = await game.get_main_group()
            if gref and hasattr(bot, "send_message"):
                await bot.send_message(
                    gref,
                    f"🔒 پلیر {tid} توسط ادمین {pid} به مدت {minutes} دقیقه در حبس موقت قرار گرفت.\nReason: {reason}",
                )
            await bot.send_message(int(tid), f"🔒 شما در حبس موقت قرار دارید.\nمدت: {minutes} دقیقه\nدلیل: {reason}")
        except Exception:
            log.exception("jail notify")
        return True

    if kind == "ad_owner_add":
        raw = (text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        try:
            tid = int(raw.replace(" ", "").replace(",", ""))
        except Exception:
            await reply(message, "ID عددی معتبر بفرستید.")
            return True
        await _set_pending(game, pid, "ad_owner_add_rank", target=tid)
        ranks = " / ".join(RANK_ORDER)
        await reply(message, f"رنک برای `{tid}` را با کلید انگلیسی بفرستید:\n{ranks}")
        return True

    if kind == "ad_owner_add_rank":
        tid = int(st.get("target"))
        rank = (text or "").strip().lower()
        try:
            msg = await adm.add_staff(pid, tid, rank)
        except Exception as e:
            await reply(message, f"❌ {e}")
            return True
        await _clear_pending(game, pid)
        await reply(message, msg, ik([[("📋 لیست", "ad:owner:list")], [("↩️", "ad:owner")]]))
        try:
            if hasattr(bot, "send_message"):
                await bot.send_message(int(tid), f"شما با رنک {rank_label(rank)} به تیم مدیریت WORLD WAR اضافه شدید.\nبا /admin وارد Duty شوید.")
        except Exception:
            pass
        return True

    if kind == "ad_owner_bc":
        body = (text or "").strip()
        if len(body) < 2:
            await reply(message, "متن کوتاه است.")
            return True
        staff = await adm.list_staff()
        ok = 0
        for s in staff:
            try:
                if hasattr(bot, "send_message"):
                    await bot.send_message(int(s["player_id"]), f"📨 پیام مدیریت:\n{body}")
                    ok += 1
            except Exception:
                pass
        await _clear_pending(game, pid)
        await adm.log_action(pid, "staff_broadcast", 0, body[:200])
        await reply(message, f"✅ ارسال به {ok} ادمین.")
        return True

    return False
