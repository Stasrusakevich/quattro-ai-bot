"""Read-only Bitrix work references. Results live only during the current review."""
import re
import httpx

from checks.customer import instant

TASK_FIELDS = ["ID","RESPONSIBLE_ID","UF_CRM_TASK","REAL_STATUS","DEADLINE","XML_ID"]
ACTIVITY_FIELDS = ["ID","RESPONSIBLE_ID","OWNER_ID","OWNER_TYPE_ID","BINDINGS","TYPE_ID",
                   "ASSOCIATED_ENTITY_ID","DEADLINE","COMPLETED"]


def identifier(raw):
    value = str(raw)
    if not re.fullmatch(r"[1-9][0-9]{0,15}", value):
        raise ValueError("invalid_id")
    return value


def deadline(raw):
    if raw in ("",None,False):
        return None
    dt = instant(raw)
    if not dt:
        raise ValueError("invalid_deadline")
    return dt.isoformat() if dt.year < 9999 else None


async def pages(http, hook, sleep, *, task, deal, owner):
    """Sorted pagination with drift detection. Never trust a missing last page."""
    if task:
        endpoint = "tasks.task.list"
        filters = {"UF_CRM_TASK":"D_"+deal, "RESPONSIBLE_ID":owner}
    else:
        endpoint = "crm.activity.list"
        filters = {"BINDINGS":[{"OWNER_TYPE_ID":2,"OWNER_ID":deal}],
                   "RESPONSIBLE_ID":owner,"COMPLETED":"N"}
    query = {"order":{"ID":"ASC"},"filter":filters,
             "select":TASK_FIELDS if task else ACTIVITY_FIELDS}
    rows = []
    total = None
    previous = 0
    for _ in range(10):
        await sleep(.55)
        response = await http.post(hook.rstrip("/")+"/"+endpoint+".json",
                                   json={**query,"start":len(rows)})
        response.raise_for_status()
        body = response.json()
        if not isinstance(body,dict) or body.get("error"):
            raise ValueError("source_error")
        batch = body["result"]["tasks"] if task else body["result"]
        if not isinstance(batch,list) or len(batch)>50:
            raise ValueError("invalid_page")
        if "total" in body:
            count = int(body["total"])
            if total is not None and total != count:
                raise ValueError("source_changed")
            total = count
        for item in batch:
            if not isinstance(item,dict):
                raise ValueError("invalid_item")
            rid = int(identifier(item.get("id",item.get("ID"))))
            if rid<=previous:
                raise ValueError("order_changed")
            previous = rid
            rows.append(item)
        cursor = body.get("next")
        if cursor is None:
            if (total is not None and total!=len(rows)) or (total is None and len(batch)==50):
                raise ValueError("partial_list")
            return rows
        if not batch or int(cursor)!=len(rows) or (total is not None and total<=len(rows)):
            raise ValueError("invalid_cursor")
    raise ValueError("page_limit")


def task_ref(item, deal, owner):
    bindings = item.get("ufCrmTask",item.get("UF_CRM_TASK"))
    uid = identifier(item.get("responsibleId",item.get("RESPONSIBLE_ID")))
    if not isinstance(bindings,list) or "D_"+deal not in bindings or owner!=uid:
        raise ValueError("unverified_task")
    # STATUS can be a sorting pseudo-status. Only REAL_STATUS / status is reliable.
    status = str(item.get("status",item.get("REAL_STATUS")))
    if status not in {"2","3","4","5","6","7"}:
        raise ValueError("invalid_status")
    marker = str(item.get("xmlId",item.get("XML_ID")))
    if not re.fullmatch(r"qs-prebooking:[0-9a-f]{24}:[0-9]{4}-[0-9]{2}-[0-9]{2}", marker):
        marker = ""
    return dict(task=identifier(item.get("id",item.get("ID"))), owner=uid, status=status,
                due=deadline(item.get("deadline",item.get("DEADLINE"))), marker=marker)


def activity_ref(item, deal, owner):
    def bound(obj):
        return (isinstance(obj,dict) and str(obj.get("OWNER_TYPE_ID"))=="2"
                and str(obj.get("OWNER_ID"))==deal)
    if not (bound(item) or any(bound(b) for b in item.get("BINDINGS",[]))):
        raise ValueError("unverified_activity")
    if identifier(item["RESPONSIBLE_ID"])!=owner or item["COMPLETED"]!="N":
        raise ValueError("activity_changed")
    linked = identifier(item.get("ASSOCIATED_ENTITY_ID")) if str(item.get("TYPE_ID"))=="3" else None
    return dict(activity=identifier(item["ID"]), due=deadline(item.get("DEADLINE")), task=linked)


async def read_work(http, hook, sleep, deal, owner, manager):
    """Do not keep raw task bodies, customer data or file fields."""
    failures = (httpx.HTTPError,ValueError,TypeError,KeyError,OverflowError)
    attached = {}
    incomplete = False
    activities = []
    try:
        raw = await pages(http,hook,sleep,task=False,deal=deal,owner=owner)
        activities = [activity_ref(x,deal,owner) for x in raw]
    except failures as exc:
        if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code==429:
            raise
        incomplete = True
    try:
        raw = await pages(http,hook,sleep,task=True,deal=deal,owner=owner)
        tasks = [task_ref(x,deal,owner) for x in raw]
        attached = {t["task"]:dict(t,deal=deal,manager=manager) for t in tasks}
    except failures as exc:
        if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code==429:
            raise
        incomplete = True
    separate = []
    for activity in activities:
        tid = activity["task"]
        if tid:
            if tid not in attached:
                incomplete = True
                continue
            task = attached[tid]
            task.setdefault("activities",[]).append(activity["activity"])
            if task["status"] in {"5","7"} or (activity["due"] and task["due"]!=activity["due"]):
                task["conflict"] = True
        elif activity["due"]:
            separate.append(dict(activity,deal=deal,manager=manager))
        else:
            incomplete = True
    return list(attached.values()), separate, incomplete
