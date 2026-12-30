"""Check the current owner of linked deals. Never send updates to the portal."""
import asyncio
import re

import httpx
from datetime import datetime

from checks.first_line import MSK, deal_link, valid_id, instant

HOOK = re.compile(r"https://quattrospace\.bitrix24\.ru/rest/[1-9][0-9]*/[A-Za-z0-9_-]+/?")


def verify_profile(owner, event, facts):
    """A name can veto an identity conflict but never grants access."""
    matches = [p for p in facts.get("profiles",[]) if p.get("verified") is True
               and owner and str(p.get("bitrix_id"))==owner]
    if len(matches)!=1:
        return None
    person=matches[0]
    uid=person.get("telegram_id")
    aliases=person.get("erp_names",[])
    name=str(event.get("salesManager") or "").strip().casefold()
    if name and name not in {str(alias).strip().casefold() for alias in aliases}:
        return None
    if (valid_id(uid) and str(uid) in facts.get("roster",{})
            and sum(p.get("telegram_id")==uid and p.get("verified") is True
                    for p in facts.get("profiles",[]))==1):
        return uid
    return None


async def next_activity(http, hook, deal_id, owner):
    # Only existing open activities. No timeline text or call contents.
    fields=["ID","OWNER_TYPE_ID","OWNER_ID","RESPONSIBLE_ID","COMPLETED","DEADLINE"]
    query={"filter":{"OWNER_TYPE_ID":2,"OWNER_ID":deal_id,"RESPONSIBLE_ID":owner,"COMPLETED":"N"},
           "order":{"DEADLINE":"ASC"},"select":fields,"start":0}
    response=await http.post(hook.rstrip("/")+"/crm.activity.list.json",json=query)
    response.raise_for_status()
    payload=response.json()
    rows=payload["result"]
    if (not isinstance(rows,list) or payload.get("next") is not None
            or int(payload.get("total",len(rows)))!=len(rows)):
        raise ValueError("partial_activities")
    scheduled=[]
    for row in rows:
        if (str(row["OWNER_ID"])!=deal_id or str(row["OWNER_TYPE_ID"])!="2" or
                str(row["RESPONSIBLE_ID"])!=owner or row["COMPLETED"]!="N" or
                not re.fullmatch("[1-9][0-9]*",str(row["ID"]))):
            raise ValueError("wrong_activity_scope")
        moment=instant(row.get("DEADLINE"))
        if moment and moment.year<9999:
            scheduled.append((moment,str(row["ID"])))
    return min(scheduled) if scheduled else None


async def verify_deals(report,facts,hook,*,transport=None,sleep=asyncio.sleep,read_actions=False):
    """Fixed host and read method. Do not retain or log URLs, returned deals, or secrets."""
    routes=dict(facts.get("routes",{}))
    lookup={}
    conflicts=set()
    for group in report.get("events",[]):
        pid=group["event_id"]
        event=group["project"]["event"]
        raw={v for v in [event.get("bitrixUrl"),*(row.get("bitrixUrl") for row in group["bookings"]
             if row.get("status") in {"option","confirmed","tentative"})] if v}
        if not raw:
            continue
        urls={deal_link(v) for v in raw}
        if "" in urls or len(urls)!=1:
            conflicts.add(pid)
            continue
        url=urls.pop()
        lookup.setdefault(url.rstrip("/").split("/")[-1],[]).append((pid,event,group["project_revision"],url))

    available=bool(HOOK.fullmatch(hook))
    checked={}
    at=datetime.now(MSK).isoformat()
    actions=[]
    partial=False
    async with httpx.AsyncClient(timeout=8,transport=transport,follow_redirects=False,trust_env=False) as http:
        for deal_id,entries in lookup.items():
            owner=""
            active=False
            if available:
                try:
                    if checked:
                        await sleep(.55)
                    response=await http.post(hook.rstrip("/")+"/crm.deal.get.json",json={"id":deal_id})
                    response.raise_for_status()
                    deal=response.json()["result"]
                    if str(deal["ID"])==deal_id and re.fullmatch(r"[1-9][0-9]*",str(deal["ASSIGNED_BY_ID"])):
                        owner=str(deal["ASSIGNED_BY_ID"])
                        active=deal.get("CLOSED")=="N"
                except (httpx.HTTPError,ValueError,KeyError,TypeError):
                    available=False
            checked[deal_id]=owner
            for pid,event,revision,url in entries:
                uid=verify_profile(owner,event,facts)
                prior=routes.get(pid,{})
                if (not uid or (prior and (prior.get("verified") is not True
                        or prior.get("manager") not in (None,uid) or prior.get("revision")!=revision))):
                    conflicts.add(pid)
                else:
                    routes[pid]={**prior,"verified":True,"revision":revision,"manager":uid,"deal_url":url}
            if read_actions and active and owner and not any(p in conflicts for p,_,_,_ in entries):
                try:
                    await sleep(.55)
                    action=await next_activity(http,hook,deal_id,owner)
                    if action:
                        deadline,aid=action
                        actions.append(dict(deal=deal_id,activity=aid,due=deadline.isoformat(),
                                            manager=routes[entries[0][0]]["manager"]))
                except (httpx.HTTPError,ValueError,KeyError,TypeError):
                    partial=True
                    available=False
    for pid in conflicts:
        routes[pid]={"verified":False}

    # Never send a CRM reminder to the old owner of a just-reassigned linked deal.
    crm=facts.get("crm",{})
    if isinstance(crm.get("cases"),list):
        cases=[]
        for case in crm["cases"]:
            ref=str(case.get("id"))
            if case.get("type")=="deal" and ref in checked:
                current=verify_profile(checked[ref],{},facts)
                if not current or current!=case.get("manager"):
                    case={**case,"assigned":False}
            cases.append(case)
        crm={**crm,"cases":cases}
    result={**facts,"routes":routes,"crm":crm,"assignment_gaps":len(conflicts)}
    if read_actions:
        result["scheduled"]={"complete":True,"partial":partial or bool(conflicts),"checked_at":at,"actions":actions}
    return result
