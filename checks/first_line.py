"""One read-only projection for a manager, realizer and owner. No messaging here."""
from datetime import date, datetime, timedelta
from collections import defaultdict
import re
from urllib.parse import quote

from integrations.erp import ERPError
from checks.customer import MSK, instant, review
from checks.task_links import project_tasks

HOLD = {"tentative", "option"}
DAY = timedelta(days=1)
CRM = "https://quattrospace.bitrix24.ru/crm/"
ERP = "https://erp.quattro.space/events/"
STAGES = {"alarm": "Руководителю", "fix": "Исправить", "check": "Проверить",
          "remind": "Напоминание", "unknown": "Уточнить"}
DEAL = re.compile(r"https://quattrospace\.bitrix24\.ru/crm/deal/details/([1-9]\d*)/?(?:\?[^#]*)?")
FIELDS = {"staff": "Подтвердить состав и смены персонала",
          "timing": "Сверить время доступа и освобождения зала",
          "equipment": "Сверить мебель и технику со сметой",
          "delivery": "Уточнить завоз и ответственного за приёмку",
          "layout": "Сверить рассадку и число гостей",
          "extras": "Проверить допуслуги в согласованной смете"}


def day(text):
    try:
        dt = date.fromisoformat(text)
        if dt.isoformat() == text:
            return dt
    except (TypeError, ValueError):
        pass
    return None


def fresh(data, now):
    if not isinstance(data, dict) or data.get("complete") is not True:
        return False
    at = instant(data.get("checked_at"))
    return at is not None and timedelta(0) <= now - at <= timedelta(minutes=15)


def valid_id(value):
    return type(value) is int and value > 0


def deal_link(value):
    m = DEAL.fullmatch(value or "") if isinstance(value, str) else None
    return CRM + "deal/details/" + m.group(1) + "/" if m else ""


async def collect_review(client, today):
    """Read complete project groups only for imminent events and active holds."""
    first, rows = await client.review_index()
    ids = set()
    unlinked = set()
    for row in rows:
        event_date = day(row["date"])
        if not event_date or event_date < today:
            continue
        if row["status"] in HOLD or (row["status"] == "confirmed" and event_date <= today + 3*DAY):
            if row.get("projectId"):
                ids.add(row["projectId"])
            else:
                unlinked.add(row["id"])
    if len(ids) > 100:
        raise ERPError("review_too_many_projects")
    events = [await client.event(pid) for pid in sorted(ids)]
    last, _ = await client.review_index()
    if last != first:
        raise ERPError("calendar_changed_during_read")
    return {"checked_at": datetime.now(MSK).isoformat(), "complete": True,
            "calendar_revision":last,
            "events": events, "unlinked": sorted(unlinked)}


def stage_at(now, due, correction, critical=False):
    if critical:
        return "alarm"
    if not due:
        return "unknown"
    if now < due:
        return "remind"
    sent, fix = instant(correction.get("delivered_at")), instant(correction.get("fix_by"))
    if not sent or not fix or not due <= sent < fix or sent > now:
        return "check"
    return "alarm" if now >= fix else "fix"


def build(report, facts, now):
    """facts are trusted, reconciled source observations, never Telegram input."""
    if not now.tzinfo:
        raise ValueError("Требуется часовой пояс")
    now = now.astimezone(MSK)
    today = now.date()
    cards, bookings, gaps = [], [], []
    seen = set()
    if not fresh(facts, now) or facts.get("schema", 1) != 1:
        return {"checked_at": now.isoformat(), "gaps": ["Назначения устарели"],
                "cards": [], "bookings": []}
    roster = facts.get("roster", {})
    routes = facts.get("routes", {})
    crm, handoff = facts.get("crm", {}), facts.get("handoff", {})
    crm_ok = fresh(crm, now) and isinstance(crm.get("cases"), list)
    handoff_ok = fresh(handoff, now) and isinstance(handoff.get("days"), dict)
    erp_ok = fresh(report, now) and isinstance(report.get("events"), list)
    crm_scope = "История ответов Битрикс24" if fresh(facts.get("scheduled"),now) else "Битрикс24"
    for ok, name in [(erp_ok, "ERP"), (crm_ok, crm_scope), (handoff_ok, "Передача и чек-листы")]:
        if not ok:
            gaps.append(name)
    if erp_ok and report.get("unlinked"):
        gaps.append(f"Без связи с мероприятием · {len(report['unlinked'])}")
    if handoff.get("partial"):
        gaps.append("Часть чек-листов не проверена")
    if facts.get("assignment_gaps"):
        gaps.append("Проверьте ответственных в ERP и Битрикс24")

    def assigned(uid):
        return uid if valid_id(uid) and str(uid) in roster else None

    def add(key, category, title, subject, items, uid, source, due=None, critical=False,
            link="", crm_link="", stage=None):
        if key in seen:
            raise ValueError("Повторный ключ контроля")
        seen.add(key)
        uid = assigned(uid)
        correction = facts.get("corrections", {}).get(key, {})
        if correction.get("recipient") != uid or instant(correction.get("due")) != due:
            correction = {}
        # A recent but pre-deadline snapshot cannot establish an overdue action.
        evidence = crm if source == "Битрикс24" else facts["scheduled"] if source in {
            "Дела Битрикс24","Задачи Битрикс24"} else report
        observed = instant(evidence["checked_at"])
        if category in {"Передача", "Реализация", "Оплата"} and handoff_ok:
            observed = min(observed, instant(handoff["checked_at"]))
        observed = min(observed, now)
        grade = stage or stage_at(observed, due, correction, critical)
        if due and observed < due <= now and not critical:
            grade = "unknown"
        if not uid:
            grade = "unknown"
            items = ["Уточнить, кто ведёт вопрос. Назначение не подтверждено.", *items]
        fix = instant(correction.get("fix_by")) if grade in {"fix", "alarm"} and not critical else None
        if grade == "fix" and fix and fix <= now:
            grade = "unknown"
            fix = None
        cards.append(dict(key=key, category=category, title=title, subject=subject,
                          items=items, recipient=uid, source=source, stage=grade,
                          due=(fix or due).isoformat() if fix or due else None,
                          link=link, crm_link=crm_link))

    for entry in report.get("events", []) if erp_ok else []:
        pid = entry["event_id"]
        project = entry["project"]
        if project.get("projectId") != pid or not re.fullmatch(r"[\w.:-]{1,200}", pid) or pid in {".", ".."}:
            gaps.append("Некорректная связь мероприятия")
            continue
        event = project["event"]
        route = routes.get(pid, {})
        # Author and responsible (realizer) are NOT proof of a sales assignment.
        verified = (route.get("verified") is True and route.get("revision") == entry["project_revision"]
                    and fresh(facts, now))
        manager = assigned(route.get("manager")) if verified else None
        realizer = assigned(route.get("realizer")) if verified else None
        crm_url = deal_link(event.get("bitrixUrl")) or deal_link(route.get("deal_url"))
        root = ERP + quote(pid, safe="") + "/"
        grouped = defaultdict(list)
        for b in entry["bookings"]:
            if b.get("projectId") != pid or b.get("status") not in HOLD | {"confirmed"}:
                continue
            d = day(b["date"])
            if not d or d < today:
                continue
            state = "hold" if b["status"] in HOLD else "confirmed"
            exp = b.get("optionExpiresAt")
            grouped[d, state, exp if state == "hold" and isinstance(exp, str) else ""].append(b)
        for (d, state, exp), group in grouped.items():
            halls = " + ".join(sorted({b["hall"] for b in group}))
            label = f"{halls} · {d:%d.%m.%Y}"
            stem = f"{pid}/{d.isoformat()}"
            rec = handoff.get("days", {}).get(stem, {}) if handoff_ok else {}
            current = (rec.get("revision") == entry["project_revision"] and
                       rec.get("group_revision") == entry["reservation_group_revision"])
            accepted = (verified and realizer and current and rec.get("sheet") == "present"
                        and rec.get("accepted_by") == realizer
                        and rec.get("handoff") == "accepted")
            if manager and (state == "hold" or d <= today + 3*DAY):
                bookings.append(dict(recipient=manager, label=label, date=d.isoformat(),
                                     expires=exp, state=state, link=root + "estimate", crm_link=crm_url))
            if state == "hold":
                expires = day(exp)
                if expires and expires > today + DAY and expires <= d:
                    continue
                key = stem + "/hold/" + (exp or "missing")
                if not expires or expires > d:
                    add(key, "Брони", "Уточнить срок предброни", label,
                        ["В ERP нет корректной даты окончания. Проверьте условие с клиентом."],
                        manager, "ERP", link=root+"estimate", crm_link=crm_url)
                    continue
                title = ("Срок предброни прошёл" if expires < today else
                         "Предбронь до конца дня" if expires == today else "Предбронь до завтра")
                due = datetime.combine(expires + DAY, datetime.min.time(), MSK)
                add(key, "Брони", title, label,
                    [f"Зал удерживается по {expires:%d.%m} включительно." if expires >= today else
                     f"Срок в ERP истёк {expires:%d.%m}. Уточните актуальный статус.",
                     "Узнайте решение клиента. В ERP подтвердите бронь, измените срок или снимите её."],
                    manager, "ERP", due=due, link=root+"estimate", crm_link=crm_url,
                    stage="check" if expires == today else None)
                continue
            if d > today + 3*DAY:
                continue
            # One combined question per event day and role. Absence of a related
            # document in ERP alone does not prove that a Google checklist is missing.
            near = d <= today + DAY
            verified_time = min(instant(report["checked_at"]), instant(handoff["checked_at"])) if handoff_ok else None
            urgent = bool(verified_time and (d == verified_time.date() or
                          (d == verified_time.date() + DAY and verified_time.hour >= 19)))
            tasks = []
            if not current:
                if rec:
                    tasks.append("После передачи данные изменились. Пересверьте изменения и приёмку.")
                else:
                    tasks.append("Связь с рабочим чек-листом не подтверждена. Проверьте документ.")
            elif rec.get("sheet") == "missing":
                tasks.append("Заведите рабочий чек-лист и привяжите его к мероприятию.")
            elif rec.get("sheet") != "present":
                tasks.append("Уточните, какой чек-лист относится к мероприятию.")
            if near:
                if not realizer:
                    tasks.append("Назначьте реализатора и получите подтверждение приёмки.")
                elif not accepted:
                    tasks.append("Подтвердите передачу актуальной версии реализатору.")
            operational = []
            gid = rec.get("sheet_id")
            sheet_link = root+"checklist"
            if current and rec.get("sheet") == "present" and type(gid) is int and gid >= 0 and gid != 1081802822:
                sheet_link = ("https://docs.google.com/spreadsheets/d/"
                              "17J2pu-YrzaI5wYhBqlJg97SX9Y4qEYPO_cKzNcI_LcM/edit#gid="+str(gid))
            if near and current and rec.get("sheet") == "present":
                outstanding = rec.get("open")
                if not isinstance(outstanding, list) or any(k not in FIELDS for k in outstanding):
                    gaps.append("Уточнить состав проверки готовности")
                if isinstance(outstanding, list):
                    operational.extend(rec.get("_row_checks", {}).get(k, FIELDS[k]) for k in FIELDS if k in outstanding)
            if not accepted:
                tasks += operational
            if tasks:
                gap = (not current or rec.get("sheet") not in {"present","missing"} or
                       (near and rec.get("sheet") == "present" and not accepted and
                        (rec.get("handoff") not in {"review", "pending", "rejected"} or not verified)))
                add(stem+"/handoff", "Передача", "Проверить передачу" if near else "Проверить чек-лист",
                    label, tasks, manager, "ERP и чек-лист", critical=urgent and not gap,
                    stage="unknown" if gap else ("check" if not urgent else None),
                    link=sheet_link, crm_link=crm_url)
            if accepted and operational:
                immediate = urgent and any(key in rec.get("open", []) for key in
                                           ("staff", "timing", "equipment", "delivery"))
                add(stem+"/staff", "Реализация", "Проверить готовность", label, operational, realizer,
                    "Чек-лист", critical=immediate, stage=None if immediate else "check", link=sheet_link)
            # Financial obligations never follow the handoff to production.
            if current and rec.get("payment") == "due" and instant(rec.get("payment_by")):
                add(stem+"/payment", "Оплата", "Сверить оплату", label,
                    ["Подтвердите поступление или согласуйте с клиентом следующий срок."],
                    manager, "Сверка оплаты", due=instant(rec["payment_by"]), link=root+"estimate", crm_link=crm_url)

    scheduled = facts.get("scheduled")
    references = {}
    current_work = fresh(scheduled,now)
    owners = scheduled.get("owners",{}) if current_work else {}
    unverified = set(scheduled.get("unverified",[])) if current_work else set()
    existing = {str(row["deal"]):row for row in scheduled.get("actions",[])
                if instant(row.get("due"))} if fresh(scheduled,now) else {}
    if current_work:
        for row in scheduled.get("tasks",[]):
            if row.get("status") not in {"5","7"} or row.get("conflict"):
                existing[row["deal"]]=row
    blocked_tasks = set()
    if crm_ok:
        unique = {}
        for case in crm.get("cases", []):
            ref = (case.get("type"), str(case.get("id")))
            if ref in unique and unique[ref] != case:
                unique[ref] = None
                if ref[0] == "deal":
                    blocked_tasks.add(ref[1])
                gaps.append("Разные сведения об одном обращении")
            else:
                unique[ref] = case
        for case in unique.values():
            if case is None:
                continue
            entity, xid = case.get("type"), str(case.get("id", ""))
            if entity not in {"deal", "lead"} or not re.fullmatch(r"[1-9]\d*", xid):
                gaps.append("Не удалось распознать карточку Битрикс24")
                continue
            who = case.get("manager") if case.get("assigned") is True else None
            if entity=="deal" and (xid in existing or xid in owners) and (
                    owners.get(xid,existing.get(xid,{}).get("manager")) != who or case.get("active") is not True):
                blocked_tasks.add(xid)
                gaps.append("Расхождение по ответственному или статусу сделки")
                continue
            if case.get("active") is not True:
                continue
            url = f"{CRM}{entity}/details/{xid}/"
            key = entity + "/" + xid
            title = f"{'Сделка' if entity == 'deal' else 'Лид'} №{xid}"
            if case.get("coverage") != "verified" or case.get("duplicate_of"):
                gaps.append("Неполная история обращения")
                continue
            references[key+"/next"]=dict(task_id=case.get("next_task_id"),activity_id=case.get("next_activity_id"))
            if "events" in case:
                try:
                    result = review(case, instant(crm["checked_at"]), crm.get("shifts",{}).get(str(who)))
                except (ValueError, OverflowError):
                    gaps.append("Не удалось сверить историю контакта")
                    continue
                for event in case["events"]:
                    if event["kind"]=="promise":
                        references[key+"/promise/"+event["id"]]=event
                for ref, action, due in result["promises"]:
                    add(key+"/promise/"+ref, "Клиенты", action, title,
                        ["Проверьте договорённость и результат в карточке перед повторной отправкой."],
                        who, "Битрикс24", due, crm_link=url)
                pending = result["reply"]
                if pending:
                    due = pending["due"]
                    info = [f"Первое входящее без подтверждённого ответа — {pending['when']:%d.%m в %H:%M}."]
                    action = "Перезвонить клиенту" if pending["missed"] else "Ответить клиенту"
                    stage = None
                    if pending["unclear"]:
                        action = "Сверить итог контакта"
                        info.append("После обращения есть касание. Проверьте результат до повторной связи.")
                        stage = "unknown"
                    elif pending["transfer"]:
                        action = "Проверить передачу лида"
                        info.append("Прошло более четырёх рабочих часов. Проверьте историю и доступность смены.")
                    elif pending["attempted"]:
                        action = "Сверить результат попытки связи"
                        info.append("Есть попытка связи. Проверьте, удалось ли дозвониться.")
                        stage = "check" if due else "unknown"
                    if not due:
                        info.append("Уточните график, назначение или срок ответа.")
                    if stage=="unknown" or not due or due <= now+timedelta(minutes=5):
                        add(key+"/reply/"+pending["id"], "Клиенты", action, title, info, who,
                            "Битрикс24", due, critical=pending["transfer"], crm_link=url, stage=stage)
                if pending or result["promises"]:
                    continue
                last_seen = result["last"]
                case = {**{k:case.get(k) for k in ("next_missing","next_at")},
                        "message":last_seen.isoformat() if last_seen else None}
            if any(case.get(k) and not instant(case[k]) for k in
                   ("inbound","reply","reply_by","dialogue","mail","message","next_at","promise_by")):
                gaps.append("Некорректная дата обращения")
                continue
            incoming, reply = instant(case.get("inbound")), instant(case.get("reply"))
            last = max([t for t in (incoming, reply, instant(case.get("dialogue")),
                                    instant(case.get("mail")), instant(case.get("message"))) if t], default=None)
            if last and last > instant(crm["checked_at"]):
                gaps.append("Некорректное время контакта")
                continue
            if case.get("promise") == "pending":
                references[key+"/promise"]=case
                add(key+"/promise", "Клиенты", "Выполнить обещание", title,
                    ["Проверьте договорённость в переписке и отправьте обещанные материалы."],
                    who, "Битрикс24", instant(case.get("promise_by")), crm_link=url)
            if incoming and (not reply or reply < incoming):
                if last and last > incoming:
                    add(key+"/outcome", "Клиенты", "Сверить итог контакта", title,
                        ["После обращения есть активность. Проверьте, был ли дан ответ."],
                        who, "Битрикс24", crm_link=url, stage="unknown")
                    continue
                due = instant(case.get("reply_by"))  # working calendar supplied by CRM
                if due and due < incoming:
                    gaps.append("Срок ответа раньше обращения")
                    continue
                if not due or due <= now + timedelta(minutes=5):
                    add(key+"/reply", "Клиенты", "Перезвонить клиенту" if case.get("missed") else "Ответить клиенту",
                        title, [f"Входящее {incoming:%d.%m в %H:%M}. Проверьте исходный канал и зафиксируйте ответ."],
                        who, "Битрикс24", due, crm_link=url)
                continue
            if case.get("promise") == "pending":
                continue
            follow = instant(case.get("next_at"))
            task = existing.get(xid) if entity == "deal" else None
            if entity=="deal" and not follow and case.get("next_missing") is True and (
                    task or xid in unverified or (scheduled is not None and not current_work)):
                # An actual dated activity contradicts the missing-step flag.
                # Let its own independent check below supply the reminder.
                continue
            if follow and follow > now + timedelta(minutes=30):
                continue
            if follow or case.get("next_missing") is True:
                if follow and last and last >= follow:
                    add(key+"/outcome", "Клиенты", "Сверить итог контакта", title,
                        [f"Есть касание {last:%d.%m в %H:%M}. Проверьте результат и договоритесь о новом сроке."],
                        who,"Битрикс24",crm_link=url,stage="unknown")
                    continue
                info = f"Последнее касание {last:%d.%m в %H:%M}." if last else "Последнее касание требует сверки."
                action = "Уточните итог и дату следующего контакта." if follow else "Назначьте следующее действие со сроком."
                add(key+"/next", "Клиенты", "Пора связаться" if follow else "Нет следующего шага",
                    title, [info, action], who, "Битрикс24", follow, crm_link=url,
                    stage=None if follow else "check")

    if scheduled and (not fresh(scheduled, now) or scheduled.get("partial")):
        gaps.append("Проверены не все задачи и дела Битрикс24")
    if not current_work:
        for card in cards:
            if references.get(card["key"],{}).get("task_id"):
                card["stage"]="unknown"
                card["title"]="Уточнить связь с задачей"
                card["items"]=["Проверьте исходную задачу в сделке. Свежих данных о ней нет."]
                gaps.append("Связь с исходной задачей требует сверки")
    if fresh(scheduled,now):
        project_tasks(cards,scheduled,blocked_tasks,references,now,add,gaps)
        handled = {(c["crm_link"],str(references[c["key"]].get("activity_id"))) for c in cards
                   if c["key"] in references}
        for row in scheduled["actions"]:
            did, aid = row["deal"],row["activity"]
            if did in blocked_tasks:
                continue
            if not all(re.fullmatch(r"[1-9][0-9]*",v) for v in (did,aid)):
                continue
            url=CRM+"deal/details/"+did+"/"
            due=instant(row["due"])
            if not due or due>now+timedelta(minutes=30) or (url,aid) in handled:
                continue
            handled.add((url,aid))
            observed=instant(scheduled["checked_at"])
            grade="check" if due<=observed else "remind" if due>now else "unknown"
            add(f"deal/{did}/activity/{aid}", "Дела", "Проверить открытое дело", "Сделка №"+did,
                [f"Дело №{aid}. Проверьте результат в карточке и зафиксируйте следующий шаг."],
                row["manager"],"Дела Битрикс24",due,crm_link=url,stage=grade)
    cards.sort(key=lambda c: (list(STAGES).index(c["stage"]), c["due"] or "9999", c["subject"]))
    return {"checked_at": now.isoformat(), "gaps": sorted(set(gaps)), "cards": cards,
            "bookings": sorted(bookings, key=lambda b: b["date"])}


def personal(day_view, uid, *, owner=False):
    if not valid_id(uid):
        raise ValueError("Проверьте личную учётную запись")
    cards = day_view["cards"]
    gaps = day_view["gaps"] if owner else [g for g in day_view["gaps"] if g in
            {"ERP", "Битрикс24", "История ответов Битрикс24", "Передача и чек-листы"}]
    if not owner and len(gaps) != len(day_view["gaps"]):
        gaps = [*gaps, "Часть данных требует сверки"]
    result = dict(checked_at=day_view["checked_at"], gaps=gaps)
    if owner:
        result.update(cards=[c for c in cards if c["stage"] == "alarm" or not c["recipient"]],
                      counts={stage: sum(c["stage"] == stage for c in cards) for stage in STAGES},
                      bookings=[])
    else:
        result.update(cards=[c for c in cards if c["recipient"] == uid],
                      bookings=[b for b in day_view["bookings"] if b["recipient"] == uid])
    return result
