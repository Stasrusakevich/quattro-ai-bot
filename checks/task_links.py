"""Project links to Bitrix originals, never create or modify tasks."""
from datetime import timedelta
from hashlib import sha256
import json
import re

from checks.customer import instant

STATUS = {"2":"ждёт выполнения", "3":"в работе", "4":"ожидает контроля",
          "5":"завершена", "6":"отложена", "7":"отклонена"}
PORTAL = "https://quattrospace.bitrix24.ru"


def marker(project, deal, expiry):
    # Exact counterpart of prebookingTaskMarker in the existing ERP.
    key=json.dumps([project,deal],ensure_ascii=False,separators=(",",":"))
    return "qs-prebooking:"+sha256(key.encode()).hexdigest()[:24]+":"+expiry


def valid_id(value):
    return isinstance(value,str) and bool(re.fullmatch("[1-9][0-9]{0,15}", value))


def task_url(task):
    return f"{PORTAL}/company/personal/user/{task['owner']}/tasks/task/view/{task['task']}/"


def text(task, *, omit_due=False):
    due=instant(task.get("due"))
    stamp=due.strftime("%d.%m в %H:%M") if due else "не задан"
    return f"Задача №{task['task']} · {STATUS[task['status']]}" + ("" if omit_due else f" · срок {stamp}")


def discrepancy(card, task):
    title = card["title"]
    subject = {"Отправить КП":"Отправка КП", "Отправить смету":"Отправка сметы",
               "Отправить материалы":"Отправка материалов"}.get(title)
    if subject:
        note = f"{subject} не подтверждена. Сверьте переписку перед повторной отправкой."
    elif card["category"]=="Брони":
        note = "В ERP по-прежнему стоит предбронь. Сверьте решение клиента и статус брони."
    else:
        note = "Проверьте в карточке, выполнена ли договорённость. Повторно связываться пока не нужно."
    if task.get("conflict") and task["status"] not in {"5","7"}:
        note = "Сроки задачи и дела различаются. Сверьте их в Битрикс24."
    card["title"]="Сверить результат"
    card["items"]=[text(task,omit_due=bool(task["due"] and task["due"]==card["due"])),note]
    card["stage"]="check" if card["stage"]!="unknown" else "unknown"
    card["discrepancy"]=True


def project_tasks(cards, scheduled, blocked, refs, now, add, gaps):
    observed=instant(scheduled["checked_at"])
    tasks=scheduled.get("tasks",[])
    matched=set()
    seen=set()
    for task in tasks:
        deal,tid=task["deal"],task["task"]
        if deal in blocked:
            continue
        user=task["manager"]
        if (not all(valid_id(v) for v in (deal,tid,task["owner"])) or task["status"] not in STATUS
                or scheduled.get("owners",{}).get(deal)!=user):
            gaps.append("Не подтверждена связь задачи с менеджером")
            continue
        url=f"{PORTAL}/crm/deal/details/{deal}/"
        related=[]
        for card in cards:
            if card["crm_link"]!=url or card["recipient"]!=user or card["source"]=="Задачи Битрикс24":
                continue
            key=card["key"]
            ref=refs.get(key,{})
            direct = ref.get("task_id")
            activity = str(ref.get("activity_id"))
            via_activity = activity in task.get("activities",[])
            linked=(str(direct)==tid or via_activity)
            if card["category"]=="Брони" and "/hold/" in key:
                pid,_,_,expiry=key.split("/")
                linked=task.get("marker")==marker(pid,deal,expiry)
            if linked:
                related.append(card)
        conflict=task.get("conflict")
        status=task["status"]
        due=instant(task.get("due"))
        if related:
            for card in related:
                if card["key"] in matched:
                    card.pop("task_link",None)
                    card["stage"]="unknown"
                    gaps.append("К одному вопросу относятся несколько задач")
                    continue
                matched.add(card["key"])
                card["task_link"]=task_url(task)
                card["items"].append(text(task,omit_due=bool(due and due==instant(card["due"]))))
                if status in {"5","7"} or conflict:
                    discrepancy(card,task)
                elif status in {"4","6"}:
                    card["stage"]="unknown"
                    card["title"]="Сверить статус задачи"
                    card["items"]=[text(task),"Проверьте статус оригинала до повторного контакта."]
                if card["due"] and instant(card["due"])>observed:
                    if due and due<=observed and card["stage"]=="remind":
                        card["stage"]="check"
            continue
        if (user,tid) in seen:
            continue
        if not conflict and (status not in {"2","3"} or (due and due>now+timedelta(minutes=30))):
            continue
        seen.add((user,tid))
        title="Сверить статус задачи и дела" if conflict else (
              "Проверить задачу" if due else "Уточнить срок задачи")
        grade="check" if conflict or not due or due<=observed else "remind"
        items=[text(task,omit_due=bool(due))]
        if conflict:
            items.append("В CRM осталось открытое дело с другим сроком или статусом.")
        add(f"deal/{deal}/task/{tid}", "Задачи", title, "Сделка №"+deal,
            items, user, "Задачи Битрикс24", due, crm_link=url, stage=grade)
        cards[-1]["task_link"]=task_url(task)

    task_activities={(t["deal"],str(aid)):t["task"] for t in tasks for aid in t.get("activities",[])}
    for card in cards:
        ref=refs.get(card["key"],{})
        record=card["crm_link"].rstrip("/").split("/")[-1]
        tid=task_activities.get((record,str(ref.get("activity_id"))))
        if ref.get("task_id") and (card["key"] not in matched or (tid and str(ref["task_id"])!=tid)):
            card.pop("task_link",None)
            gaps.append("Связь с исходной задачей требует сверки")
            card["stage"]="unknown"
            card["title"]="Уточнить связь с задачей"
            card["items"]=["Откройте сделку для проверки задачи."]
