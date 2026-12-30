"""Check the current owner of linked deals. Never send updates to the portal."""
import asyncio
import re

import httpx
from datetime import datetime

from checks.first_line import MSK, deal_link, valid_id, fresh
from integrations.day_work import read_work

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

    now=datetime.now(MSK)
    crm=facts.get("crm",{})
    expected={}
    if read_actions and fresh(crm,now):
        for case in crm.get("cases",[]):
            did=str(case.get("id"))
            if (case.get("type")!="deal" or not re.fullmatch("[1-9][0-9]{0,15}",did)
                    or case.get("active") is not True or case.get("assigned") is not True
                    or case.get("coverage")!="verified" or case.get("duplicate_of")
                    or not valid_id(case.get("manager"))):
                continue
            if did in expected and expected[did] != case["manager"]:
                expected[did]=None
            else:
                expected[did]=case["manager"]
            lookup.setdefault(did,[])
    available=bool(HOOK.fullmatch(hook))
    checked={}
    at=now.isoformat()
    actions=[]
    work=[]
    incomplete=set()
    checked_owners={}
    async with httpx.AsyncClient(timeout=8,transport=transport,follow_redirects=False,trust_env=False) as http:
        for index,(deal_id,entries) in enumerate(lookup.items()):
            # Keep a hard ceiling on requests per cycle, including CRM-only deals.
            if index >= 100:
                available=False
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
            if not read_actions:
                continue
            manager=verify_profile(owner,{},facts)
            if (not active or not manager or expected.get(deal_id,manager)!=manager
                    or any(p in conflicts for p,_,_,_ in entries)):
                incomplete.add(deal_id)
                if not active or not manager or expected.get(deal_id,manager)!=manager:
                    checked[deal_id]=""
                    conflicts.update(pid for pid,_,_,_ in entries)
                continue
            try:
                tasks,activities,failed=await read_work(http,hook,sleep,deal_id,owner,manager)
                # Do not expose another owner's records if the deal changed mid-read.
                await sleep(.55)
                check=await http.post(hook.rstrip("/")+"/crm.deal.get.json",json={"id":deal_id})
                check.raise_for_status()
                current=check.json()["result"]
                if (str(current["ID"])!=deal_id or str(current["ASSIGNED_BY_ID"])!=owner
                        or current.get("CLOSED")!="N"):
                    raise ValueError("changed_assignment")
                checked_owners[deal_id]=manager
                work.extend(tasks)
                actions.extend(activities)
                if failed:
                    incomplete.add(deal_id)
            except (httpx.HTTPError,ValueError,KeyError,TypeError):
                incomplete.add(deal_id)
                conflicts.update(pid for pid,_,_,_ in entries)
                checked[deal_id]=""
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
                    case={**case,"assigned":False,"coverage":"unverified"}
            cases.append(case)
        crm={**crm,"cases":cases}
    result={**facts,"routes":routes,"crm":crm,"assignment_gaps":len(conflicts)}
    if read_actions:
        result["scheduled"]={"complete":True,"partial":bool(incomplete or conflicts),
                             "checked_at":at,"actions":actions,"tasks":work,
                             "unverified":sorted(incomplete),"owners":checked_owners}
    return result
