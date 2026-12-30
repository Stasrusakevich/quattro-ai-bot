"""Optional read-only Google checklist verification. No sheet discovery by title alone."""
import re

import httpx

from checks.first_line import day, fresh

BOOK = "17J2pu-YrzaI5wYhBqlJg97SX9Y4qEYPO_cKzNcI_LcM"
BASE = "https://sheets.googleapis.com/v4/spreadsheets/" + BOOK
TEMPLATE = 1081802822
WORK = "Принят в работу реализатором"
TIMING = {"Время доступа организаторов": "доступ организаторов", "Готовность залов": "готовность залов",
          "Сбор гостей": "сбор гостей", "Начало мероприятия": "начало", "Окончание мероприятия": "окончание",
          "Демонтаж": "демонтаж"}


def normalize(s):
    return " ".join(str(s or "").casefold().replace("ё","е").split()).rstrip(" :")


def parse_checklist(rows):
    """Return only issues and row numbers, never client, staff names or phone numbers."""
    def value(i,j=0):
        return normalize(rows[i][j]) if i < len(rows) and j < len(rows[i]) else ""
    def find(label):
        matches = [i for i in range(len(rows)) if value(i)==normalize(label)]
        if len(matches)!=1:
            raise ValueError("unknown_layout")
        return matches[0]

    status = value(find("Статус чек-листа"),1)
    first,stop = find("Название специалиста"), find("Мебель от нас")
    if first >= stop or value(first,6)!="статус" or value(first,2)!="количество":
        raise ValueError("unverified_staff_section")
    unconfirmed, shifts = [], []
    for i in range(first+1,stop):
        role, shift, count, state = (value(i,j) for j in (0,1,2,6))
        if not role or role.startswith(("примечание","комментарий")):
            continue
        if state in {"не нужен","не требуется","нет"} or count=="0":
            continue
        if not (shift or count or state):
            continue  # an empty default row is not a staff order
        if not re.fullmatch(r"[1-9]\d*",count) or not shift or shift in {"-","?"}:
            shifts.append(i+1)
        if state!="вызван, подтвержден":
            unconfirmed.append(i+1)
    timing = [name for field,name in TIMING.items() if value(find(field),1) in {"","?","-"}]
    details = {}
    if unconfirmed or shifts:
        notes=[]
        if unconfirmed:
            notes.append("Подтверждение выхода требует сверки, строки " + ", ".join(map(str,unconfirmed)))
        if shifts:
            notes.append("Сверьте количество и время смены, строки " + ", ".join(map(str,shifts)))
        details["staff"] = ". ".join(notes) + "."
    if timing:
        details["timing"] = "Уточните тайминг — " + ", ".join(timing) + "."
    return {"accepted":status==normalize(WORK), "review":status.startswith("согласовываю, не передан"),
            "details":details, "open":list(details)}


async def load_rows(client, ids):
    """Pin both the document and each tab ID, including during a rename or copy."""
    if not ids or len(ids)>25 or TEMPLATE in ids or any(type(i) is not int or i<0 for i in ids):
        raise ValueError("invalid_tab_selection")
    metap = {"fields":"sheets(properties(sheetId,title))"}
    async def metadata():
        response = await client.get(BASE,params=metap)
        response.raise_for_status()
        tabs = [s["properties"] for s in response.json()["sheets"]]
        return {x["sheetId"]:x["title"] for x in tabs if x["sheetId"] in ids}
    titles = await metadata()
    if set(titles)!=set(ids) or any("шаблон" in normalize(t) for t in titles.values()):
        raise ValueError("sheet_not_verified")
    result = {}
    for gid,title in titles.items():
        # Narrow ranges deliberately omit columns D–F of the staff roster.
        prefix = "'" + title.replace("'","''") + "'!"
        query = [("ranges",prefix+r) for r in ("A1:C90","G1:G90")]
        response = await client.get(BASE+"/values:batchGet",params=query)
        response.raise_for_status()
        payload=response.json()
        if payload["spreadsheetId"]!=BOOK:
            raise ValueError("wrong_workbook")
        left,right=payload["valueRanges"]
        if not left["range"].endswith("!A1:C90") or not right["range"].endswith("!G1:G90"):
            raise ValueError("wrong_range")
        rows = [[*r[:3],*([""]*(6-len(r[:3])))] for r in left["values"]]
        for i,r in enumerate(right.get("values",[])):
            if i<len(rows):
                rows[i].append(r[0] if r else "")
        try:
            result[gid]=parse_checklist(rows)
        except ValueError:
            result[gid]=None
    if titles != await metadata():
        raise ValueError("changed_during_read")
    return result


async def reconcile(report,facts,now,token,*,transport=None):
    # An explicit server-confirmed mapping binds the event day to the tab.
    # No assignment by tab name, booking author, or a name in free text.
    bindings = facts.get("sheets",{})
    previous = facts.get("handoff",{})
    days = dict(previous["days"]) if fresh(previous,now) else {}
    selected = {}
    skipped = False
    for group in report.get("events",[]):
        for row in group["bookings"]:
            date = day(row["date"])
            if (row["status"]!="confirmed" or not date or not 0 <= (date-now.date()).days <= 3):
                continue
            key=group["event_id"]+"/"+row["date"]
            item=bindings.get(key,{})
            if not item:
                continue
            days.pop(key,None)
            gid=item.get("sheet_id")
            if (item.get("verified") is not True or type(gid) is not int or gid<0 or gid==TEMPLATE
                    or item.get("revision")!=group["project_revision"]
                    or item.get("group_revision")!=group["reservation_group_revision"]):
                skipped=True
                continue
            selected[key]=gid
    if not selected:
        return {**facts,"handoff":{**previous,"days":days,"partial":True}}
    try:
        if not token:
            raise ValueError("missing_read_authorization")
        async with httpx.AsyncClient(headers={"Authorization":"Bearer "+token},timeout=12,
                                     transport=transport,follow_redirects=False,trust_env=False) as client:
            parsed = await load_rows(client,set(selected.values()))
    except (httpx.HTTPError,ValueError,KeyError,TypeError,IndexError):
        return {**facts, "handoff":{**previous, "days":days, "partial":True}}
    for key,gid in selected.items():
        src=parsed[gid]
        if not src:
            skipped=True
            continue
        ref=bindings[key]
        # A checklist can cover several dates. Its shared header does not
        # prove that shifts or acceptance are the same on all of them.
        if list(selected.values()).count(gid)>1:
            skipped=True
            continue
        old=previous.get("days",{}).get(key,{}) if fresh(previous,now) else {}
        if any(old.get(k)!=ref[k] for k in ("revision","group_revision")):
            old={}
        stage="accepted" if src["accepted"] and old.get("handoff")=="accepted" else (
              "review" if src["review"] else "unknown")
        issues=list(dict.fromkeys([*old.get("open",[]),*src["open"]]))
        days[key]={**old, "revision":ref["revision"], "group_revision":ref["group_revision"],
                   "sheet":"present","sheet_id":gid, "handoff":stage, "open":issues,
                   "_row_checks":src["details"]}
    observed = previous["checked_at"] if fresh(previous,now) else now.isoformat()
    return {**facts,"handoff":{"days":days,"complete":True,"partial":skipped,"checked_at":observed}}
