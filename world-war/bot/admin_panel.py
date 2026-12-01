"""Staff duty panel + owner admin management UI (Bale inline)."""
from __future__ import annotations

import logging
from modules.ng.admin_system import RANK_FA, RANK_ORDER, rank_label, parse_jail_duration, has_perm

log = logging.getLogger(__name__)


def _ik(rows):
    from bot.ng_ui import ik
    return ik(rows)


async def _ensure_admin_sys(game):
    """Lazy-init admin_sys if bootstrap missed it."""
    adm = getattr(game, "admin_sys", None)
    if adm is not None:
        return adm
    try:
        from modules.ng.admin_system import AdminSystem
        game.admin_sys = AdminSystem(game.db, game)
        await game.admin_sys.ensure_schema()
        return game.admin_sys
    except Exception:
        log.exception("lazy admin_sys init")
        return None


async def handle_admin_text(game, bot, message, pid, text, reply, out=None) -> bool:
    """Return True if handled."""
    t = (text or "").strip()
    low = t.lower().lstrip("/")
    # accept /admin /aduty admin aduty with optional @bot suffix
    base = low.split("@")[0].strip()
    if base not in ("admin", "aduty"):
        return False
    adm = await _ensure_admin_sys(game)
    if not adm:
        await reply(message, "❌ سیستم ادمین در دسترس نیست. چند لحظه بعد دوباره /aduty را بزنید.")
        return True
    # Creator/primary owner always has access even without staff row
    rank = await adm.get_rank(pid)
    is_creator = bool(getattr(game, "is_primary_owner", lambda x: False)(pid))
    if not rank and is_creator:
        rank = "creator"
        # ensure staff row exists for duty tracking
        try:
            await adm.add_staff(pid, pid, "creator")
        except Exception:
            try:
                now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
                await game.db.execute(
                    """
                    INSERT INTO ng_staff (player_id, rank, joined_at, duty_status, active, staff_setup)
                    VALUES ($1,'creator',$2,'off',1,0)
                    ON CONFLICT (player_id) DO UPDATE SET rank='creator', active=1
                    """,
                    (int(pid), now),
                )
            except Exception:
                log.exception("ensure creator staff row")
        rank = "creator"
    if not rank:
        await reply(message, "❌ شما عضو تیم مدیریت نیستید.\nاگر Creator هستید، OWNER_ID را در تنظیمات بررسی کنید.")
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
    # Creator: emphasize owner panel entry
    if rank == "creator" or is_creator:
        body += "\n\n👑 برای مدیریت تیم: دکمه «پنل مالک»"
    await reply(message, body, _ik(rows))
    if newly:
        try:
            name = None
            p = await game.db.fetchrow("SELECT display_name, username FROM ng_players WHERE player_id=$1", (int(pid),))
            if p:
                name = p.get("display_name") or p.get("username")
            name = name or str(pid)
            await adm.publish_log(
                "admin",
                f"🟢 On Duty\nادمین {name} ({pid}) تایم کاری خود را آغاز کرد.",
            )
        except Exception:
            log.exception("duty announce on")
    return True


async def handle_admin_callback(game, bot, cq, pid, data, out, reply_message=None) -> bool:
    if not data.startswith("ad:"):
        return False
    adm = await _ensure_admin_sys(game)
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
            await adm.publish_log("admin", f"🔴 Off Duty | ادمین {name} ({pid}) تایم را تمام کرد.")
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
        btns.append([("🔍 سرچ ID / @یوزرنیم", "ad:psearch")])
        btns.append([("↩️ پنل اصلی", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data == "ad:psearch":
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_player_search")
        await out(
            "🔍 جستجوی بازیکن\n━━━━━━━━━━━━\n"
            "یکی از این‌ها را بفرستید:\n"
            "• آیدی عددی (مثال: 123456789)\n"
            "• یوزرنیم با @ (مثال: @username)\n"
            "• نام نمایشی",
            _ik([cancel_row(), [("↩️", "ad:home")]]),
        )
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
            await adm.publish_log("admin", f"🔓 Unjail | پلیر {tid} توسط ادمین {pid}")
            await adm.log_public("unjail", f"🔓 پلیر {tid} توسط ادمین {pid} از حبس موقت خارج شد.")
        except Exception:
            pass
        return True

    if data == "ad:tickets":
        if not await adm.check_perm(pid, "tickets.handle"):
            await out("❌ مجوز تیکت ندارید.")
            return True
        try:
            rows = await game.list_open_tickets()
        except Exception:
            log.exception("list_open_tickets")
            rows = []
        lines = ["🎫 تیکت‌های باز:", ""]
        btns = []
        if not rows:
            lines.append("موردی نیست.")
        for r in rows or []:
            lines.append(
                f"#{r['id']} — بازیکن {r.get('player_id')} — {r.get('status')} — "
                f"{(r.get('subject') or '')[:40]}"
            )
            btns.append([(f"#{r['id']} بازیکن {r.get('player_id')}", f"ad:tix:{r['id']}")])
        btns.append([("↩️ پنل اصلی", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data.startswith("ad:tix:") and not data.startswith("ad:tixok:") and not data.startswith("ad:tixreply:") and not data.startswith("ad:tixclose:"):
        tid = int(data.split(":")[-1])
        try:
            row = await game.get_ticket(tid)
        except Exception:
            row = None
        if not row:
            await out("تیکت پیدا نشد.", _ik([[("↩️", "ad:tickets")]]))
            return True
        try:
            msgs = await game.ticket_messages(tid, limit=10)
        except Exception:
            msgs = []
        lines = [
            f"🎫 تیکت #{tid}",
            f"بازیکن: {row.get('player_id')}",
            f"وضعیت: {row.get('status')}",
            f"موضوع: {row.get('subject') or '—'}",
            f"پذیرش‌کننده: {row.get('accepted_by') or row.get('handled_by') or '—'}",
            "",
            "آخرین پیام‌ها:",
        ]
        for m in msgs or []:
            who = "ادمین" if int(m.get("is_admin") or 0) else "کاربر"
            lines.append(f"• [{who}] {(m.get('body') or '')[:200]}")
        await out(
            "\n".join(lines),
            _ik([
                [("✅ قبول", f"ad:tixok:{tid}"), ("💬 پاسخ", f"ad:tixreply:{tid}")],
                [("🔒 بستن", f"ad:tixclose:{tid}")],
                [("↩️ تیکت‌ها", "ad:tickets"), ("↩️ پنل", "ad:home")],
            ]),
        )
        return True

    if data.startswith("ad:tixok:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "tickets.handle"):
            await out("❌ مجوز ندارید.")
            return True
        row = await game.get_ticket(tid)
        if not row:
            await out("تیکت نیست.")
            return True
        acc = row.get("accepted_by")
        if acc and int(acc) != int(pid) and str(row.get("status")) == "open":
            await out(f"این تیکت توسط {acc} پذیرفته شده است.")
            return True
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
        try:
            await game.db.execute(
                "UPDATE ng_tickets SET accepted_by=$1, accepted_at=$2, handled_by=$1, updated_at=$2 WHERE id=$3",
                (int(pid), now, tid),
            )
        except Exception:
            try:
                await game.db.execute(
                    "UPDATE ng_tickets SET handled_by=$1, updated_at=$2 WHERE id=$3",
                    (int(pid), now, tid),
                )
            except Exception:
                log.exception("accept ticket")
        await adm._bump_stat(pid, "tickets")
        await adm.log_action(pid, "ticket_accept", tid, "")
        await adm.publish_log("admin", f"ادمین {pid} تیکت #{tid} را پذیرفت.")
        await out(f"✅ تیکت #{tid} به شما اختصاص یافت.", _ik([[("🎫 باز کردن", f"ad:tix:{tid}")], [("↩️", "ad:tickets")]]))
        return True

    if data.startswith("ad:tixreply:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "tickets.handle"):
            await out("❌ مجوز ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_tix_reply", ticket_id=tid)
        await out(f"پاسخ تیکت #{tid} را بنویسید:", _ik([cancel_row(), [("↩️", f"ad:tix:{tid}")]]))
        return True

    if data.startswith("ad:tixclose:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "tickets.handle"):
            await out("❌ مجوز ندارید.")
            return True
        try:
            msg = await game.close_ticket(tid, pid)
        except Exception as e:
            msg = f"❌ {e}"
        await adm.log_action(pid, "ticket_close", tid, "")
        await adm.publish_log("admin", f"ادمین {pid} تیکت #{tid} را بست.")
        try:
            trow = await game.get_ticket(tid)
            if trow and hasattr(bot, "send_message"):
                await bot.send_message(
                    int(trow["player_id"]),
                    f"🔒 تیکت #{tid} توسط پشتیبانی بسته شد.\nبرای مشاهده کامل‌تر برو به بخش تیکت و «تیکت‌های من».\nبرای رفتن به منو اصلی حتما /start بزنید",
                )
        except Exception:
            log.exception("notify ticket close")
        await out(msg if isinstance(msg, str) else f"✅ تیکت #{tid} بسته شد.", _ik([[("↩️", "ad:tickets")]]))
        return True

    if data == "ad:rules":
        if not await adm.check_perm(pid, "rules.handle"):
            await out("❌ مجوز ندارید.")
            return True
        try:
            rows = await game.control.pending_laws()
        except Exception:
            log.exception("pending_laws")
            rows = []
        lines = ["📜 قوانین در انتظار:", ""]
        btns = []
        if not rows:
            lines.append("موردی نیست.")
        for r in rows or []:
            lines.append(f"#{r['id']} — {r.get('country_code')} — {(r.get('title') or '')[:40]}")
            btns.append([(f"#{r['id']}", f"ad:law:{r['id']}")])
        btns.append([("↩️ پنل", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data.startswith("ad:law:") and data.count(":") == 2:
        lid = int(data.split(":")[-1])
        try:
            law = await game.db.fetchrow("SELECT * FROM ng_laws WHERE id=$1", (lid,))
        except Exception:
            law = None
        if not law:
            await out("قانون پیدا نشد.", _ik([[("↩️", "ad:rules")]]))
            return True
        body = (
            f"📜 قانون #{lid}\n"
            f"کشور: {law.get('country_code')}\n"
            f"عنوان: {law.get('title')}\n"
            f"وضعیت: {law.get('status')}\n"
            f"متن: {(law.get('body') or law.get('text') or '')[:800]}"
        )
        rows = []
        if str(law.get("status")) == "pending":
            rows.append([("✅ تأیید", f"ad:lawok:{lid}"), ("❌ رد", f"ad:lawno:{lid}")])
        rows.append([("↩️ قوانین", "ad:rules"), ("↩️ پنل", "ad:home")])
        await out(body, _ik(rows))
        return True

    if data.startswith("ad:lawok:") or data.startswith("ad:lawno:"):
        lid = int(data.split(":")[-1])
        approve = data.startswith("ad:lawok:")
        if not await adm.check_perm(pid, "rules.handle"):
            await out("❌ مجوز ندارید.")
            return True
        try:
            if hasattr(game.control, "review_law"):
                msg = await game.control.review_law(lid, pid, approve)
            else:
                status = "approved" if approve else "rejected"
                await game.db.execute(
                    "UPDATE ng_laws SET status=$1, reviewed_at=$2, reviewed_by=$3 WHERE id=$4 AND status='pending'",
                    (status, __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(), int(pid), lid),
                )
                msg = f"✅ قانون #{lid} → {status}"
        except Exception as e:
            log.exception("review law")
            msg = f"❌ {e}"
        await adm._bump_stat(pid, "rules")
        await adm.log_action(pid, "law_approve" if approve else "law_reject", lid, "")
        await adm.publish_log("admin", f"ادمین {pid} قانون #{lid} را {'تأیید' if approve else 'رد'} کرد.")
        await out(str(msg), _ik([[("↩️ قوانین", "ad:rules")]]))
        return True

    if data == "ad:statements":
        if not await adm.check_perm(pid, "statements.handle"):
            await out("❌ مجوز ندارید.")
            return True
        try:
            rows = await game.db.fetch(
                "SELECT * FROM ng_statements WHERE status='pending' ORDER BY id DESC LIMIT 30"
            )
        except Exception:
            rows = []
        lines = ["📢 بیانیه‌های در انتظار:", ""]
        btns = []
        if not rows:
            lines.append("موردی نیست.")
        for r in rows or []:
            lines.append(f"#{r['id']} — {r.get('country_code')} — {(r.get('body') or '')[:40]}")
            btns.append([(f"#{r['id']}", f"ad:stmt:{r['id']}")])
        btns.append([("↩️ پنل", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data.startswith("ad:stmt:") and data.count(":") == 2:
        sid = int(data.split(":")[-1])
        try:
            s = await game.db.fetchrow("SELECT * FROM ng_statements WHERE id=$1", (sid,))
        except Exception:
            s = None
        if not s:
            await out("بیانیه نیست.", _ik([[("↩️", "ad:statements")]]))
            return True
        body = (
            f"📢 بیانیه #{sid}\nکشور: {s.get('country_code')}\nوضعیت: {s.get('status')}\n\n{(s.get('body') or '')[:1000]}"
        )
        rows = []
        if str(s.get("status")) == "pending":
            rows.append([("✅ تأیید", f"ad:stmtok:{sid}"), ("❌ رد", f"ad:stmtno:{sid}")])
        rows.append([("↩️", "ad:statements"), ("↩️ پنل", "ad:home")])
        await out(body, _ik(rows))
        return True

    if data.startswith("ad:stmtok:") or data.startswith("ad:stmtno:"):
        sid = int(data.split(":")[-1])
        approve = data.startswith("ad:stmtok:")
        if not await adm.check_perm(pid, "statements.handle"):
            await out("❌ مجوز ندارید.")
            return True
        try:
            msg = await game.review_statement(sid, approve, pid)
        except Exception as e:
            msg = f"❌ {e}"
        await adm._bump_stat(pid, "statements")
        await adm.log_action(pid, "stmt_approve" if approve else "stmt_reject", sid, "")
        await adm.publish_log("admin", f"ادمین {pid} بیانیه #{sid} را {'تأیید' if approve else 'رد'} کرد.")
        await out(str(msg), _ik([[("↩️", "ad:statements")]]))
        return True

    if data == "ad:countries":
        try:
            rows = await game.db.fetch(
                """
                SELECT country_code, name_fa, owner_player_id, treasury, daily_income, hp
                FROM ng_countries
                WHERE owner_player_id IS NOT NULL AND COALESCE(is_destroyed,0)=0
                ORDER BY name_fa LIMIT 25
                """
            )
        except Exception:
            rows = []
        lines = ["🌍 کشورهای فعال:", ""]
        for r in rows or []:
            lines.append(
                f"• {r.get('name_fa') or r.get('country_code')} | owner={r.get('owner_player_id')} | "
                f"💰{int(float(r.get('treasury') or 0)):,}"
            )
        await out("\n".join(lines), _ik([[("↩️ پنل", "ad:home")]]))
        return True

    if data == "ad:cm:home":
        code = await adm.staff_country(pid)
        if not code:
            await out("کشور مدیریتی تخصیص داده نشده.", _ik([[("↩️", "ad:home")]]))
            return True
        c = await game.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
        players = await game.db.fetch(
            "SELECT player_id, username, display_name FROM ng_players WHERE country_code=$1 LIMIT 30",
            (code,),
        )
        lines = [
            f"🏛 مدیریت کشور {code}",
            f"نام: {(c or {}).get('name_fa')}",
            f"خزانه: {int(float((c or {}).get('treasury') or 0)):,}",
            f"درآمد: {int(float((c or {}).get('daily_income') or 0)):,}",
            "",
            "بازیکنان:",
        ]
        btns = []
        for p in players or []:
            lines.append(f"• {p.get('display_name') or p.get('username') or p['player_id']}")
            btns.append([(str(p['player_id']), f"ad:pv:{p['player_id']}")])
        btns.append([("↩️ پنل", "ad:home")])
        await out("\n".join(lines), _ik(btns))
        return True

    if data == "ad:moderation":
        if not await adm.check_perm(pid, "players.ban") and not await adm.check_perm(pid, "players.jail"):
            await out("❌ مجوز ندارید.")
            return True
        await out(
            "🛡 ابزار مدیریت بازیکن\n━━━━━━━━━━━━\n"
            "ابتدا بازیکن را سرچ کنید، سپس از پروفایل:\n"
            "بن / آن‌بن / جیل / پول / HP",
            _ik([
                [("🔍 سرچ بازیکن", "ad:psearch")],
                [("🚫 بن با ID/@", "ad:banstart"), ("✅ آن‌بن", "ad:unbanstart")],
                [("↩️ پنل", "ad:home")],
            ]),
        )
        return True

    if data == "ad:banstart":
        if not await adm.check_perm(pid, "players.ban"):
            await out("❌ مجوز بن ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_ban_target")
        await out("شناسه یا @یوزرنیم بازیکن برای بن را بفرستید:", _ik([cancel_row()]))
        return True

    if data == "ad:unbanstart":
        if not await adm.check_perm(pid, "players.unban"):
            await out("❌ مجوز آن‌بن ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_unban_target")
        await out("شناسه یا @یوزرنیم برای آن‌بن را بفرستید:", _ik([cancel_row()]))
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
        try:
            body = await adm.format_staff_profile_full(tid)
        except Exception:
            body = await adm.format_staff_profile(tid)
        rows = [[("↩️", "ad:helpers"), ("↩️ پنل", "ad:home")]]
        if await adm.check_perm(pid, "staff.warn"):
            rows.insert(0, [("⚠️ اخطار مدیریتی", f"ad:staffwarn:{tid}")])
        if await adm.check_perm(pid, "staff.manage") or (hasattr(game, "is_primary_owner") and game.is_primary_owner(pid)):
            rows.insert(0, [("📨 پیام به ادمین", f"ad:staffmsg:{tid}"), ("⏱ تنظیم تایم", f"ad:stafftime:{tid}")])
        await out(body, _ik(rows))
        return True

    if data.startswith("ad:staffmsg:"):
        tid = int(data.split(":")[-1])
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_owner_msg", target=tid)
        await out(f"متن پیام برای ادمین `{tid}` را بفرستید:", _ik([cancel_row()]))
        return True

    if data.startswith("ad:stafftime:"):
        tid = int(data.split(":")[-1])
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_duty_adjust", target=tid)
        await out(
            f"تغییر تایم امروز برای `{tid}` را به دقیقه بفرستید.\n"
            f"مثال: 30  یا  -15",
            _ik([cancel_row()]),
        )
        return True

    if data.startswith("ad:staffwarn:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "staff.warn"):
            await out("❌ مجوز ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_staff_warn", target=tid)
        await out(f"متن اخطار مدیریتی برای استاف `{tid}` را بفرستید:", _ik([cancel_row()]))
        return True



    if data.startswith("ad:addrank:"):
        # ad:addrank:{tid}:{rank}
        parts = data.split(":")
        if len(parts) < 4:
            await out("داده نامعتبر")
            return True
        tid = int(parts[2])
        rank = parts[3]
        from bot.ng_ui import _set_pending
        # show confirm
        p = await game.db.fetchrow("SELECT display_name, username FROM ng_players WHERE player_id=$1", (tid,))
        name = (p or {}).get("display_name") or (p or {}).get("username") or str(tid)
        tok = adm.create_confirm_token(pid, {"op": "add_staff", "target": tid, "rank": rank, "name": name})
        await out(
            f"⚠️ تأیید افزودن ادمین\n"
            f"نام: {name}\nID: {tid}\nرنک: {rank_label(rank)}\n\nتأیید می‌کنید؟",
            _ik([
                [("✅ تأیید", f"ad:confirm:{tok}"), ("❌ لغو", "ad:owner")],
            ]),
        )
        return True

    if data.startswith("ad:confirm:"):
        tok = data.split(":", 2)[-1]
        payload = adm.pop_confirm_token(pid, tok)
        if not payload:
            await out("❌ این تأیید منقضی شده یا قبلاً استفاده شده.")
            return True
        op = payload.get("op")
        tid = int(payload.get("target"))
        reason = payload.get("reason") or ""
        try:
            await adm.assert_country_scope(pid, tid)
        except PermissionError as e:
            await out(f"❌ {e}")
            return True
        try:
            if op == "money":
                msg = await adm.admin_money(pid, tid, payload.get("mode"), float(payload.get("amount") or 0))
            elif op == "income":
                msg = await adm.admin_set_income(pid, tid, float(payload.get("amount") or 0))
            elif op == "hp":
                msg = await adm.admin_set_hp(pid, tid, float(payload.get("hp") or 1))
            elif op == "add_staff":
                msg = await adm.add_staff(pid, tid, payload.get("rank") or "helper")
                try:
                    if hasattr(bot, "send_message"):
                        await bot.send_message(
                            int(tid),
                            f"شما با رنک {rank_label(payload.get('rank') or 'helper')} به تیم مدیریت WORLD WAR اضافه شدید.\nبا /aduty وارد پنل شوید.",
                        )
                except Exception:
                    pass
            else:
                msg = "عملیات نامعتبر"
            await adm.log_action(pid, f"confirm_{op}", tid, f"{reason}|{payload.get('before')}->{payload.get('after')}")
        except Exception as e:
            msg = f"❌ {e}"
        await out(str(msg), _ik([[("👤 پروفایل", f"ad:pv:{tid}")], [("↩️", "ad:home")]]))
        return True

    if data.startswith("ad:money:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "players.money"):
            await out("❌ مجوز مالی ندارید.")
            return True
        try:
            await adm.assert_country_scope(pid, tid)
        except PermissionError as e:
            await out(f"❌ {e}")
            return True
        await out(
            f"💰 مدیریت پول بازیکن {tid}",
            _ik([
                [("➕ دادن", f"ad:moneygive:{tid}"), ("➖ گرفتن", f"ad:moneytake:{tid}")],
                [("⚙️ ست کردن", f"ad:moneyset:{tid}")],
                [("📈 ست درآمد", f"ad:incset:{tid}")],
                [("👤 پروفایل", f"ad:pv:{tid}"), ("↩️ پنل", "ad:home")],
            ]),
        )
        return True

    if data.startswith("ad:moneygive:") or data.startswith("ad:moneytake:") or data.startswith("ad:moneyset:"):
        tid = int(data.split(":")[-1])
        mode = "give" if "give" in data else ("take" if "take" in data else "set")
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_money", target=tid, mode=mode)
        await out(f"مبلغ را برای mode={mode} بازیکن {tid} بفرستید:", _ik([cancel_row()]))
        return True

    if data.startswith("ad:incset:"):
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "players.income"):
            await out("❌ مجوز ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_income", target=tid)
        await out(f"درآمد روزانه جدید برای {tid} را بفرستید:", _ik([cancel_row()]))
        return True

    if data.startswith("ad:hp:") and data.count(":") == 2:
        tid = int(data.split(":")[-1])
        if not await adm.check_perm(pid, "players.hp"):
            await out("❌ مجوز HP ندارید.")
            return True
        from bot.ng_ui import _set_pending, cancel_row
        await _set_pending(game, pid, "ad_hp", target=tid)
        await out(
            f"HP جدید برای {tid} را بفرستید.\nحداقل ۱ — حداکثر برای غیراصلی: 2000",
            _ik([cancel_row()]),
        )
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
            btns = []
            for s in staff:
                lines.append(
                    f"• {s['player_id']} — {rank_label(s.get('rank'))} — "
                    f"{'On' if s.get('duty_status')=='on' else 'Off'}"
                )
                btns.append([(f"{s['player_id']} {rank_label(s.get('rank'))}", f"ad:staff:{s['player_id']}")])
            btns.append([("↩️", "ad:owner")])
            await out("\n".join(lines) if staff else "خالی", _ik(btns))
            return True
        if sub == "syncstaff":
            n = await adm.sync_all_staff_countries()
            await out(f"✅ همگام‌سازی انجام شد. اصلاح‌شده: {n}", _ik([[("↩️", "ad:owner")]]))
            return True
        if sub == "setcountry":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_force_country")
            await out(
                "🏳️ تنظیم کشور بازیکن (فقط مالک)\n"
                "فرمت: <آیدی یا @یوزرنیم> <کد کشور>\n"
                "مثال: 123456 HELPER\n"
                "کدهای استاف: HELPER | MSTAFF | ASTAFF | COSTAFF",
                _ik([cancel_row(), [("↩️", "ad:owner")]]),
            )
            return True
        if sub == "add":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_owner_add")
            await out(
                "➕ افزودن ادمین\n━━━━━━━━━━━━\n"
                "شناسه عددی (Bale ID) بازیکن را بفرستید.\n"
                "مثال: 123456789",
                _ik([cancel_row(), [("↩️ پنل مالک", "ad:owner")]]),
            )
            return True
        if sub == "remove":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_owner_remove")
            await out("ID ادمینی که باید حذف شود را بفرستید:", _ik([cancel_row(), [("↩️", "ad:owner")]]))
            return True
        if sub == "bc":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_owner_bc")
            await out("متن پیام همگانی به ادمین‌ها را بفرستید:", _ik([cancel_row()]))
            return True
        if sub == "cm":
            from bot.ng_ui import _set_pending, cancel_row
            await _set_pending(game, pid, "ad_cm_assign")
            await out(
                "🌍 تخصیص Country Manager\nفرمت: <ID ادمین> <کد کشور>\nمثال: 123456 IR\nحذف: <ID> -",
                _ik([cancel_row(), [("↩️", "ad:owner")]]),
            )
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


async def _format_player_admin_card(game, adm, tid: int) -> str:
    """Full player+country card for admin panel."""
    tid = int(tid)
    p = await game.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (tid,))
    # Resolve live country (ownership may differ from cached country_code)
    code = None
    try:
        code = await game.resolve_country_for_player(tid)
    except Exception:
        code = (p or {}).get("country_code")
    if not code and p:
        code = p.get("country_code")
    c = None
    if code:
        try:
            await game.recalc_income(code)
        except Exception:
            pass
        c = await game.db.fetchrow("SELECT * FROM ng_countries WHERE country_code=$1", (code,))
    ban = None
    try:
        ban = await game.get_ban_info(tid)
    except Exception:
        pass
    jail = None
    try:
        jail = await adm.get_jail(tid)
    except Exception:
        pass
    warns = []
    try:
        warns = await adm.list_player_warnings(tid, limit=5)
    except Exception:
        pass
    # staff?
    staff = None
    try:
        staff = await adm.get_staff(tid)
    except Exception:
        pass
    # oil
    oil = 0
    try:
        if code and hasattr(game, "get_oil_stock"):
            oil = float(await game.get_oil_stock(code) or 0)
        elif c is not None:
            oil = float(c.get("oil_stock") or c.get("oil") or 0)
    except Exception:
        oil = float((c or {}).get("oil_stock") or 0)
    # inventory count
    inv_n = 0
    try:
        if code:
            row = await game.db.fetchrow(
                "SELECT COUNT(*) AS n, COALESCE(SUM(quantity),0) AS q FROM ng_inventory WHERE country_code=$1 AND quantity>0",
                (code,),
            )
            inv_n = int((row or {}).get("n") or 0)
    except Exception:
        pass
    name = (p or {}).get("display_name") or (p or {}).get("username") or str(tid)
    un = (p or {}).get("username") or "—"
    cname = (c or {}).get("name_fa") or code or "—"
    flag = (c or {}).get("flag") or ""
    treasury = int(float((c or {}).get("treasury") or 0))
    daily = int(float((c or {}).get("daily_income") or 0))
    expense = int(float((c or {}).get("daily_expense") or 0))
    income_cut = int(float((c or {}).get("income_cut") or 0))
    hp = int(float((c or {}).get("hp") or 0))
    max_hp = int(float((c or {}).get("max_hp") or 0))
    sat = (c or {}).get("satisfaction")
    try:
        sat_s = f"{int(float(sat))}/100" if sat is not None else "—"
    except Exception:
        sat_s = "—"
    cash = 0
    try:
        cash = int(float((p or {}).get("cash") or 0))
    except Exception:
        pass
    last_seen = (p or {}).get("last_seen_at") or "—"
    joined = (p or {}).get("joined_at") or "—"
    destroyed = int((c or {}).get("is_destroyed") or 0) == 1 if c else False
    owner_id = (c or {}).get("owner_player_id")
    lines = [
        "👤 پروفایل بازیکن",
        "━━━━━━━━━━━━",
        f"نام: {name}",
        f"یوزرنیم: @{un}" if un != "—" else "یوزرنیم: —",
        f"آیدی: `{tid}`",
        f"عضویت: {joined}",
        f"آخرین فعالیت: {last_seen}",
        "",
        f"🏳️ کشور: {flag} {cname}",
        f"کد کشور: {code or '—'}",
        f"مالک کشور: {owner_id or '—'}",
        f"وضعیت کشور: {'💥 نابود شده' if destroyed else '✅ فعال' if code else '— بدون کشور'}",
        "",
        "💰 اقتصاد",
        f"• خزانه: {treasury:,}",
        f"• درآمد روزانه (لحظه‌ای): {daily:,}",
        f"• هزینه روزانه: {expense:,}",
        f"• کسر درآمد (owner cut): {income_cut:,}",
        f"• موجودی نقدی پلیر: {cash:,}",
        f"• نفت ذخیره: {int(oil):,} بشکه",
        f"• اقلام انبار (نوع): {inv_n}",
        "",
        f"❤️ HP: {hp}/{max_hp}",
        f"😊 رضایت: {sat_s}",
        "",
        f"🚫 بن: {'بله' if ban else 'خیر'}",
    ]
    if ban:
        lines.append(f"  کد بن: #{ban.get('ban_code') or '—'}")
        lines.append(f"  دلیل: {(ban.get('ban_reason') or '—')[:80]}")
        lines.append(f"  تا: {ban.get('banned_until') or ('دائم' if ban.get('ban_permanent') else '—')}")
    lines.append(f"🔒 Jail: {'فعال' if jail else 'خیر'}")
    if jail:
        lines.append(f"  تا: {jail.get('end_at')}")
        lines.append(f"  دلیل: {(jail.get('reason') or '—')[:80]}")
    if warns:
        lines.append(f"⚠️ اخطارها: {len(warns)}")
        for w in warns[:3]:
            lines.append(f"  • {(w.get('reason') or '')[:50]}")
    if staff and int(staff.get("active") or 0) == 1:
        from modules.ng.admin_system import rank_label
        lines.append(f"🛡 استاف: {rank_label(staff.get('rank'))} | duty={staff.get('duty_status')}")
    return "\n".join(lines)


async def _show_player_admin(game, adm, admin_pid, tid, out):
    try:
        await adm.assert_country_scope(admin_pid, tid)
    except PermissionError as e:
        await out(f"❌ {e}", _ik([[("↩️", "ad:home")]]))
        return
    p = await game.db.fetchrow("SELECT * FROM ng_players WHERE player_id=$1", (int(tid),))
    if not p:
        # still allow profile if country owned
        try:
            code = await game.resolve_country_for_player(int(tid))
        except Exception:
            code = None
        if not code:
            await out("بازیکن پیدا نشد.", _ik([[("↩️", "ad:home")]]))
            return
    try:
        body = await _format_player_admin_card(game, adm, int(tid))
    except Exception as e:
        log.exception("player card")
        body = f"❌ خطا در ساخت پروفایل: {e}"
    rows = []
    if await adm.check_perm(admin_pid, "players.warn"):
        rows.append([("⚠️ Warning", f"ad:warn:{tid}")])
    if await adm.check_perm(admin_pid, "players.jail"):
        rows.append([("🔒 Jail", f"ad:jail:{tid}")])
    if await adm.check_perm(admin_pid, "players.unjail"):
        rows.append([("🔓 Unjail", f"ad:unjail:{tid}")])
    if await adm.check_perm(admin_pid, "players.money"):
        rows.append([("💰 پول", f"ad:money:{tid}"), ("📈 درآمد", f"ad:incset:{tid}")])
    if await adm.check_perm(admin_pid, "players.hp"):
        rows.append([("❤️ HP", f"ad:hp:{tid}")])
    if await adm.check_perm(admin_pid, "players.ban"):
        rows.append([("🚫 بن", f"ad:banp:{tid}")])
    if await adm.check_perm(admin_pid, "players.unban"):
        rows.append([("✅ آن‌بن", f"ad:unbanp:{tid}")])
    rows.append([("🔍 سرچ", "ad:psearch"), ("↩️ پنل", "ad:home")])
    await out(body, _ik(rows))



async def handle_admin_pending(game, bot, message, pid, text, st, reply) -> bool:
    kind = (st or {}).get("kind") or ""
    if not kind.startswith("ad_"):
        return False
    from bot.ng_ui import _clear_pending, _set_pending, cancel_row, ik
    adm = await _ensure_admin_sys(game)
    if not adm:
        await _clear_pending(game, pid)
        await reply(message, "سیستم ادمین آماده نیست.")
        return True

    if kind == "ad_force_country":
        parts = (text or "").strip().split()
        if len(parts) < 2:
            await reply(message, "فرمت: <آیدی/@یوزرنیم> <کد کشور>")
            return True
        tid = await game.resolve_player_id(parts[0])
        code = parts[1].upper()
        if not tid:
            await reply(message, "بازیکن پیدا نشد.")
            return True
        await _clear_pending(game, pid)
        try:
            msg = await game.owner_force_country(pid, int(tid), code)
        except Exception as e:
            msg = f"❌ {e}"
        await reply(message, msg, ik([[("↩️", "ad:owner")]]))
        return True

    if kind == "ad_player_search":
        raw = (text or "").strip()
        try:
            tid = await game.resolve_player_id(raw)
        except Exception:
            log.exception("resolve_player_id")
            tid = None
        if not tid:
            await reply(
                message,
                "بازیکن پیدا نشد.\n"
                "می‌توانید بفرستید:\n"
                "• آیدی عددی\n"
                "• @یوزرنیم\n"
                "• نام نمایشی",
                ik([[("🔍 دوباره", "ad:psearch"), ("↩️ پنل", "ad:home")]]),
            )
            return True
        await _clear_pending(game, pid)
        # Full profile as text + open button
        try:
            body = await _format_player_admin_card(game, adm, int(tid))
        except Exception:
            log.exception("format player card")
            body = f"بازیکن `{tid}` پیدا شد."
        await reply(
            message,
            body,
            ik([
                [("👤 پنل کامل", f"ad:pv:{tid}")],
                [("🔍 سرچ دوباره", "ad:psearch"), ("↩️ پنل", "ad:home")],
            ]),
        )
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
            await adm.publish_log("admin", f"🔒 Jail | پلیر {tid} توسط {pid} — {minutes} دقیقه | {reason}")
            # public summary without internal detail dump
            await adm.log_public(
                "jail",
                f"🔒 پلیر {tid} توسط ادمین {pid} به مدت {minutes} دقیقه در حبس موقت قرار گرفت.",
            )
            if hasattr(bot, "send_message"):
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
        await _clear_pending(game, pid)
        p = await game.db.fetchrow("SELECT display_name, username, player_id FROM ng_players WHERE player_id=$1", (tid,))
        name = (p or {}).get("display_name") or (p or {}).get("username") or "(هنوز در بازی ثبت نشده)"
        note = "" if p else "\n⚠️ این ID هنوز در ng_players نیست؛ با افزودن، ردیف staff ساخته می‌شود."
        # rank buttons
        rank_rows = []
        row = []
        for r in RANK_ORDER:
            if r == "creator":
                continue
            row.append((rank_label(r)[:18], f"ad:addrank:{tid}:{r}"))
            if len(row) == 2:
                rank_rows.append(row)
                row = []
        if row:
            rank_rows.append(row)
        rank_rows.append([("↩️ پنل مالک", "ad:owner")])
        await reply(
            message,
            f"بازیکن: {name}\nID: {tid}{note}\n\nرنک را انتخاب کنید:",
            ik(rank_rows),
        )
        return True

    if kind == "ad_owner_remove":
        raw = (text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        try:
            tid = int(raw.replace(" ", "").replace(",", ""))
        except Exception:
            await reply(message, "ID عددی معتبر بفرستید.")
            return True
        try:
            msg = await adm.remove_staff(pid, tid)
        except Exception as e:
            msg = f"❌ {e}"
        await _clear_pending(game, pid)
        await reply(message, msg, ik([[("📋 لیست", "ad:owner:list")], [("↩️", "ad:owner")]]))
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


    if kind == "ad_tix_reply":
        tid = int(st.get("ticket_id"))
        try:
            msg = await game.reply_ticket(tid, pid, text, is_admin=True)
        except Exception as e:
            await reply(message, f"❌ {e}")
            return True
        await _clear_pending(game, pid)
        await adm.log_action(pid, "ticket_reply", tid, (text or "")[:120])
        await reply(message, msg if isinstance(msg, str) else "✅ پاسخ ثبت شد.", ik([[("🎫", f"ad:tix:{tid}")]]))
        try:
            trow = await game.get_ticket(tid)
            if trow and hasattr(bot, "send_message"):
                await bot.send_message(
                    int(trow["player_id"]),
                    (
                        f"📩 ادمین در مورد تیکت #{tid} به شما گفت:\n\n"
                        f"{text}\n\n"
                        f"برای مشاهده کامل‌تر برو به بخش تیکت و «تیکت‌های من»."
                    )[:3500],
                )
        except Exception:
            pass
        return True

    if kind == "ad_staff_warn":
        tid = int(st.get("target"))
        try:
            msg = await adm.warn_staff(pid, tid, text)
        except Exception as e:
            await reply(message, f"❌ {e}")
            return True
        await _clear_pending(game, pid)
        await reply(message, msg, ik([[("👤", f"ad:staff:{tid}")]]))
        return True

    if kind == "ad_cm_assign":
        parts = (text or "").strip().split()
        if len(parts) < 2:
            await reply(message, "فرمت: ID کدکشور")
            return True
        try:
            tid = int(parts[0].translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")))
        except Exception:
            await reply(message, "ID نامعتبر")
            return True
        code = parts[1].strip().upper()
        try:
            if code in ("-", "NONE", "NULL", "حذف"):
                await game.db.execute("UPDATE ng_staff SET country_code=NULL WHERE player_id=$1", (tid,))
                await adm.log_action(pid, "cm_clear", tid, "")
                msg = f"✅ تخصیص کشور برای {tid} حذف شد."
            else:
                msg = await adm.set_staff_country(pid, tid, code)
        except Exception as e:
            await reply(message, f"❌ {e}")
            return True
        await _clear_pending(game, pid)
        await reply(message, msg, ik([[("↩️", "ad:owner")]]))
        return True

    if kind == "ad_money":
        tid = int(st.get("target"))
        mode = st.get("mode") or "give"
        raw = (text or "").replace(",", "").replace(" ", "").strip()
        raw = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        try:
            amount = float(raw)
        except Exception:
            await reply(message, "عدد معتبر بفرستید.")
            return True
        if amount < 0:
            await reply(message, "مبلغ منفی مجاز نیست.")
            return True
        await _set_pending(game, pid, "ad_money_reason", target=tid, mode=mode, amount=amount)
        await reply(message, "دلیل این عملیات را بنویسید:")
        return True

    if kind == "ad_money_reason":
        tid = int(st.get("target"))
        mode = st.get("mode") or "give"
        amount = float(st.get("amount") or 0)
        reason = (text or "").strip()[:300] or "—"
        try:
            code = await game.resolve_country_for_player(tid)
            row = await game.db.fetchrow("SELECT treasury FROM ng_countries WHERE country_code=$1", (code,)) if code else None
            before = float((row or {}).get("treasury") or 0)
        except Exception:
            before = 0.0
        after = before + amount if mode == "give" else (max(0.0, before - amount) if mode == "take" else amount)
        tok = adm.create_confirm_token(pid, {"op": "money", "target": tid, "mode": mode, "amount": amount, "reason": reason, "before": before, "after": after})
        await _clear_pending(game, pid)
        await reply(message, f"⚠️ تأیید عملیات مالی\nبازیکن: {tid}\nعملیات: {mode}\nفعلی: {int(before):,}\nپیشنهادی: {int(after):,}\nدلیل: {reason}", ik([[("✅ تأیید", f"ad:confirm:{tok}"), ("❌ لغو", "ad:home")]]))
        return True

    if kind == "ad_income":
        tid = int(st.get("target"))
        raw = (text or "").replace(",", "").replace(" ", "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        try:
            amount = float(raw)
        except Exception:
            await reply(message, "عدد معتبر بفرستید.")
            return True
        await _set_pending(game, pid, "ad_income_reason", target=tid, amount=amount)
        await reply(message, "دلیل تغییر درآمد را بنویسید:")
        return True

    if kind == "ad_income_reason":
        tid = int(st.get("target"))
        amount = float(st.get("amount") or 0)
        reason = (text or "").strip()[:300] or "—"
        try:
            code = await game.resolve_country_for_player(tid)
            row = await game.db.fetchrow("SELECT daily_income FROM ng_countries WHERE country_code=$1", (code,)) if code else None
            before = float((row or {}).get("daily_income") or 0)
        except Exception:
            before = 0.0
        tok = adm.create_confirm_token(pid, {"op": "income", "target": tid, "amount": amount, "reason": reason, "before": before, "after": amount})
        await _clear_pending(game, pid)
        await reply(message, f"⚠️ تأیید تغییر درآمد\nبازیکن: {tid}\nفعلی: {int(before):,}\nجدید: {int(amount):,}\nدلیل: {reason}", ik([[("✅ تأیید", f"ad:confirm:{tok}"), ("❌ لغو", "ad:home")]]))
        return True

    if kind == "ad_hp":
        tid = int(st.get("target"))
        raw = (text or "").replace(",", "").replace(" ", "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        try:
            hp = float(raw)
        except Exception:
            await reply(message, "عدد معتبر بفرستید.")
            return True
        await _set_pending(game, pid, "ad_hp_reason", target=tid, hp=hp)
        await reply(message, "دلیل تغییر HP را بنویسید:")
        return True

    if kind == "ad_hp_reason":
        tid = int(st.get("target"))
        hp = float(st.get("hp") or 1)
        reason = (text or "").strip()[:300] or "—"
        try:
            code = await game.resolve_country_for_player(tid)
            row = await game.db.fetchrow("SELECT hp FROM ng_countries WHERE country_code=$1", (code,)) if code else None
            before = float((row or {}).get("hp") or 0)
        except Exception:
            before = 0.0
        tok = adm.create_confirm_token(pid, {"op": "hp", "target": tid, "hp": hp, "reason": reason, "before": before, "after": hp})
        await _clear_pending(game, pid)
        await reply(message, f"⚠️ تأیید تغییر HP\nبازیکن: {tid}\nفعلی: {int(before)}\nجدید: {int(hp)}\nدلیل: {reason}", ik([[("✅ تأیید", f"ad:confirm:{tok}"), ("❌ لغو", "ad:home")]]))
        return True

    return False
