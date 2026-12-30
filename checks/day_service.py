"""Opt-in read-only reviewer. No new Telegram consumer, CRM writes or group posts."""
import asyncio
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from checks.first_line import MSK, build, collect_review, day, fresh, instant, personal, valid_id
from integrations.erp import ERPClient, ERPError, ERPSettings
from integrations.day_sheets import reconcile
from integrations.day_assignments import verify_deals
from checks.customer import PAUSE_FROM, RESUME
from checks.day_message import telegram_body
from services.logger import logger


def line(card, *, compact=False):
    marker = {"alarm": "🔴", "fix": "🟠", "check": "🟡", "remind": "🔔", "unknown": "⚪"}
    target = instant(card["due"])
    stamp = f" · срок {target:%d.%m %H:%M}" if target and (
        card["category"] != "Брони" or card["stage"] in {"fix","alarm"}) else ""
    links = [] if compact else [s for s in [card.get("task_link"),card["crm_link"],card["link"]] if s]
    subject = [] if compact and card["category"] in {"Клиенты","Дела","Задачи"} else [card["subject"]]
    title,notes=card["title"],card["items"]
    if card["category"]=="Задачи" and title=="Проверить задачу":
        title,notes=notes[0],notes[1:]
    return "\n".join([*card.get("prefix", []), *subject, f"{marker[card['stage']]} {title}{stamp}",
                      *("• " + s for s in notes), *links,*card.get("suffix", [])])


def grouped_lines(cards):
    """Group presentation only. Separate actions keep their evidence, due dates and receipts."""
    groups = defaultdict(list)
    for card in cards:
        identity = card["crm_link"] if card["recipient"] else None
        groups[(card["recipient"], identity or card["key"])].append(card)
    for group in groups.values():
        if len(group)==1:
            yield line(group[0])
            continue
        url=group[0]["crm_link"]
        label="Сделка" if "/deal/" in url else "Лид"
        links=dict.fromkeys(link for c in group for link in (c.get("task_link"),c["link"]) if link)
        yield "\n".join([f"{label} №{url.rstrip('/').split('/')[-1]}",
                         *(line(c,compact=True) for c in group),url,*links])


def digest(view):
    lines = ["Мой день · " + instant(view["checked_at"]).strftime("%d.%m, %H:%M МСК")]
    if "counts" in view and (not view["gaps"] or view["cards"]):
        lines.append(f"Всего вопросов · {sum(view['counts'].values())}. Вам решить · {len(view['cards'])}")
    if view["gaps"]:
        lines.append("Неполная сверка · " + ", ".join(view["gaps"]))
    if not view["cards"] and view["gaps"]:
        lines.append("Статус непроверенных вопросов неизвестен.")
    elif not view["cards"]:
        lines.append("По доступным данным срочных вопросов нет.")
    lines.extend(grouped_lines(view["cards"]))
    if view["bookings"]:
        lines.append("Ближайшие брони в проверенном периоде")
        for b in view["bookings"][:8]:
            expires=day(b["expires"])
            status="подтверждена" if b["state"]=="confirmed" else (
                f"предбронь по {expires:%d.%m} включительно" if expires else "предбронь, уточнить срок")
            lines.append(f"{b['label']} · {status}")
    return "\n\n".join(lines)


class Journal:
    """Claim once before network I/O. An ambiguous send is never auto-retried."""
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS notices (
                token TEXT PRIMARY KEY, updated_at TEXT, status TEXT, message_id INTEGER)""")

    def claim(self, token, now):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            return conn.execute("INSERT OR IGNORE INTO notices VALUES (?,?,?,NULL)",
                                (token, now.isoformat(), "unknown")).rowcount == 1

    def sent(self, tokens, message_id, sent_at):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany("UPDATE notices SET status='sent', message_id=?, updated_at=? WHERE token=?",
                             [(message_id, sent_at.isoformat(), token) for token in tokens])

    def receipts(self, facts):
        # Only a confirmed Telegram response for this assignment and both
        # deadlines can advance a dry correction plan. No raw text is retained.
        corrections = {}
        with closing(sqlite3.connect(self.path)) as conn:
            for key, plan in facts.get("corrections", {}).items():
                corrections[key] = dict(plan)
                token = plan_key(key, plan)
                if token and not plan.get("delivered_at"):
                    row = conn.execute("SELECT updated_at FROM notices WHERE token=? AND status='sent'",
                                       (token,)).fetchone()
                    if row:
                        corrections[key]["delivered_at"] = row[0]
        return {**facts, "corrections":corrections}


def plan_key(key, plan):
    uid = plan.get("recipient")
    due, fix = instant(plan.get("due")), instant(plan.get("fix_by"))
    if valid_id(uid) and due and fix and due < fix:
        return sha256(json.dumps(["correct", uid, key, due.isoformat(), fix.isoformat()]).encode()).hexdigest()


def notice_entries(board, facts, settings):
    now = instant(board["checked_at"])
    if PAUSE_FROM <= now < RESUME:
        return
    if not fresh(facts.get("delivery"), now):
        return
    # Each window is provided explicitly by the duty scheduler. No assumed shifts.
    windows = facts["delivery"].get("windows", {})
    owner = settings.owner_id
    summary = instant(facts["delivery"].get("summary_at"))
    window = windows.get(str(owner), {})
    start, stop = instant(window.get("start")), instant(window.get("end"))
    if (summary and owner in settings.allowed_user_ids and summary.date() == now.date()
            and start and stop and start <= summary <= now < stop):
        key = f"summary/{owner}/{now.date().isoformat()}"
        issues = personal(board,owner,owner=True)["cards"]
        message = (f"Итог дня · вам решить {len(issues)} · у команды {len(board['cards'])-len(issues)}"
                   if not board["gaps"] else "Итог дня · неполная сверка. Проверьте /day.")
        yield owner, sha256(key.encode()).hexdigest(), message, None
    for card in board["cards"]:
        recipient = settings.owner_id if card["stage"] == "alarm" else card["recipient"]
        if not recipient or recipient not in settings.allowed_user_ids or card["stage"] == "unknown":
            continue
        # No new reminders for an already delivered correction while it is pending.
        if card["stage"] == "fix":
            continue
        window = windows.get(str(recipient), {})
        start, stop = instant(window.get("start")), instant(window.get("end"))
        if not (start and stop and start <= now < stop):
            continue
        # An escalation stays single even across midnight. A changed hold
        # deadline has a new key. Rechecking alone never generates another post.
        key = [recipient, card["recipient"], card["key"], card["stage"], card["due"]]
        if card["stage"] != "alarm":
            key.append(now.date().isoformat())
        plan = facts.get("corrections", {}).get(card["key"], {})
        receipt_key = plan_key(card["key"], plan)
        if (card["stage"] == "check" and not card.get("discrepancy")
                and receipt_key and recipient == plan.get("recipient")
                and instant(plan["due"]) == instant(card["due"]) and not plan.get("delivered_at")):
            fix = instant(plan["fix_by"])
            if now >= fix:
                continue
            if instant(plan["due"]) <= now:
                reminder = dict(card, suffix=[f"🟠 Исправьте до {fix:%d.%m в %H:%M} МСК."])
                yield recipient, receipt_key, line(reminder), reminder
                continue
        if card["stage"] == "alarm":
            label = facts["roster"][str(card["recipient"])]
            reason = ("Срок исправления прошёл, результат не подтверждён."
                      if card["due"] else "Близкое мероприятие, требуется решение сегодня.")
            if card["title"] == "Проверить передачу лида":
                reason = "Ответственный автоматически не менялся."
            card = dict(card, prefix=[f"Требует решения · {label}"], suffix=[reason])
        yield recipient, sha256(json.dumps(key).encode()).hexdigest(), line(card), card


def notices(board, facts, settings):
    for recipient, token, body, _ in notice_entries(board,facts,settings):
        yield recipient,token,body


async def notify(board, facts, settings, bot, journal, now):
    if PAUSE_FROM <= now < RESUME:
        return
    if not fresh({**board, "complete": True}, now) or not fresh(facts.get("delivery"), now):
        return
    groups = defaultdict(list)
    for uid, token, body, card in notice_entries(board, facts, settings):
        slot = facts["delivery"]["windows"][str(uid)]
        if not instant(slot["start"]) <= now < instant(slot["end"]):
            continue
        if len(body.encode("utf-16-le")) <= 7500:
            groups[uid].append((token, body, card))
        else:
            logger.error("Oversize day notice skipped")
    for uid, notices_for_user in groups.items():
        chunks = [[]]
        size = 0
        for token, body, card in notices_for_user:
            cost = len(body.encode("utf-16-le")) + 4
            if size + cost > 7600:
                chunks.append([])
                size = 0
            chunks[-1].append((token, body, card))
            size += cost
        for chunk in chunks:
            claimed = [item for item in chunk if journal.claim(item[0], now)]
            if not claimed:
                continue
            parts = [body for _, body, c in claimed if c is None]
            parts.extend(grouped_lines([c for _, _, c in claimed if c is not None]))
            text = f"Мой день · {now:%H:%M} МСК\n\n" + "\n\n".join(parts)
            try:
                message = await bot.send_message(chat_id=uid, **telegram_body(text))
                if valid_id(message.message_id) and message.chat_id == uid and message.date.tzinfo:
                    journal.sent([item[0] for item in claimed], message.message_id, message.date.astimezone(MSK))
            except Exception as error:
                logger.error("Day notice unconfirmed, manual reconciliation required: %s", type(error).__name__)


async def cross_check(client, erp, facts):
    hook_file = os.getenv("QS_DAY_BITRIX_WEBHOOK_FILE")
    bound_sheets = bool(erp and facts.get("sheets"))
    if hook_file:
        try:
            hook = Path(hook_file).read_text(encoding="utf-8").strip()
        except OSError:
            hook = ""
        facts = await verify_deals(erp, facts, hook, read_actions=True)
    if bound_sheets:
        token_file = os.getenv("QS_DAY_SHEETS_TOKEN_FILE")
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip() if token_file else ""
        except OSError:
            token = ""
        facts = await reconcile(erp, facts, datetime.now(MSK), token)
    if client is not None and (hook_file or bound_sheets):
        final, _ = await client.review_index()
        if final != erp["calendar_revision"]:
            raise ValueError("Календарь изменился во время проверки источников")
    return facts


async def refresh(settings, journal=None):
    # Service-owned file only. Never take assignments or source facts from chat text.
    path = settings.data_dir / "day-facts.json"
    now = datetime.now(MSK)
    pilot = not path.exists() and os.getenv("QS_DAY_MODE") == "read"
    if pilot:
        path = settings.data_dir / "day-profiles.json"
    raw = path.read_bytes()
    facts = json.loads(raw)
    if pilot:
        valid_until = instant(facts.get("valid_until"))
        if (facts.get("schema") != 1 or not valid_until or valid_until <= now or
                not facts.get("profiles") or not os.getenv("QS_DAY_BITRIX_WEBHOOK_FILE")):
            raise ValueError("Справочник пилотной проверки недоступен")
        # Only identities. A static file must never assert completed checks or enable a send.
        facts = {"schema":1,"complete":True,"checked_at":now.isoformat(),
                 "valid_until":valid_until.isoformat(),"profiles":facts["profiles"],"roster":facts["roster"]}
    if facts.get("schema") != 1 or not fresh(facts, now):
        raise ValueError("Нет актуальной сверки назначений")
    erp = {}
    password = os.getenv("ERP_PASSWORD")
    if password:
        try:
            async with ERPClient(ERPSettings(login_name=os.getenv("ERP_LOGIN_NAME", "Quattro Assistant"),
                                             username=os.getenv("ERP_USERNAME", ""), password=password)) as client:
                erp = await collect_review(client, now.date())
                facts = await cross_check(client, erp, facts)
        except ERPError as error:
            erp = {}
            logger.warning("Day ERP read unavailable: %s", error.code)
    if not erp and facts.get("crm") and os.getenv("QS_DAY_BITRIX_WEBHOOK_FILE"):
        facts = await cross_check(None,{},facts)
    now = datetime.now(MSK)
    if (erp and instant(erp["checked_at"]).date() != now.date()) or path.read_bytes() != raw or not fresh(facts, now) or (pilot and (
            (settings.data_dir / "day-facts.json").exists() or now >= valid_until)):
        raise ValueError("Сверка обновилась во время чтения")
    if journal:
        facts = journal.receipts(facts)
    return build(erp, facts, now), facts


async def day_worker(application):
    settings = application.bot_data["settings"]
    mode = os.getenv("QS_DAY_MODE", "")
    journal = Journal(settings.data_dir / "day-notices.sqlite3") if mode == "notify" else None
    while True:
        try:
            if PAUSE_FROM <= datetime.now(MSK) < RESUME:
                application.bot_data.pop("day_view", None)
                await asyncio.sleep(300)
                continue
            board, facts = await refresh(settings, journal)
            application.bot_data["day_view"] = (board, facts)
            if journal:
                await notify(board, facts, settings, application.bot, journal, datetime.now(MSK))
        except Exception as error:
            application.bot_data.pop("day_view", None)
            logger.warning("Day refresh incomplete: %s", type(error).__name__)
        await asyncio.sleep(300)


def private_day(application, uid, now):
    settings = application.bot_data["settings"]
    if uid not in settings.allowed_user_ids:
        return None
    latest = application.bot_data.get("day_view")
    if not latest:
        return "Актуальная сверка пока недоступна. Проверьте ERP и Битрикс24."
    board, facts = latest
    expires = instant(facts.get("valid_until"))
    if (not fresh(facts, now) or not fresh({**board, "complete": True}, now)
            or (expires and now >= expires)):
        return "Сверка устарела. Дождитесь обновления."
    if uid != settings.owner_id and str(uid) not in facts.get("roster", {}):
        return "Личная привязка пока не подтверждена."
    return digest(personal(board, uid, owner=uid == settings.owner_id))
