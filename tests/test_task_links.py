"""End-to-end synthetic Bitrix requests → read-only day output. No real network."""
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from checks.day_preview import SALES,OWNER,OPS,at,scenario
from checks.day_service import Journal,digest,notify
from checks.first_line import build,personal,CRM,MSK
from checks.day_message import telegram_body,day_messages,units
from checks.task_links import marker
from integrations.day_assignments import verify_deals


def task(i=75,**edits):
    return {"id":str(i),"status":"3","responsibleId":"77","deadline":at("10:15"),
            "ufCrmTask":["D_702"],"title":"private text","description":"private text",**edits}


def activity(i=20,**edits):
    return {"ID":str(i),"OWNER_ID":"702","OWNER_TYPE_ID":"2","RESPONSIBLE_ID":"77",
            "TYPE_ID":"3","ASSOCIATED_ENTITY_ID":"75","COMPLETED":"N","DEADLINE":at("10:15"),**edits}


class TaskLinks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report,self.facts,self.now=scenario(0)
        self.report["events"]=self.report["events"][:1]
        self.event=self.report["events"][0]
        self.event["project"]["event"]["bitrixUrl"]=CRM+"deal/details/702/"
        self.event["bookings"][0]["optionExpiresAt"]="2027-01-27"
        self.case=self.facts["crm"]["cases"][1]
        self.case.pop("promise")
        self.case.pop("promise_by")
        self.case["next_missing"]=True
        self.facts["crm"]["cases"]=[self.case]
        self.facts["profiles"]=[dict(verified=True,bitrix_id=77,telegram_id=SALES,erp_names=["Пример"])]
        self.tasks=[task()]
        self.activities=[activity()]
        self.calls=[]
        self.reassigned=False
        self.error=False
        self.repeat_page=False

    def reply(self,req):
        self.assertEqual(req.url.host,"quattrospace.bitrix24.ru")
        method=req.url.path.split("/")[-1].removesuffix(".json")
        query=json.loads(req.content)
        self.calls.append(method)
        if method=="crm.deal.get":
            shift=self.reassigned and self.calls.count(method)>1
            return httpx.Response(200,json={"result":dict(ID="702",ASSIGNED_BY_ID="99" if shift else "77",CLOSED="N")})
        self.assertEqual(query["filter"]["RESPONSIBLE_ID"],"77")
        self.assertFalse({"TITLE","DESCRIPTION","SUBJECT","COMMENTS"}.intersection(query["select"]))
        self.assertIn(method,{"tasks.task.list","crm.activity.list"})
        is_task=method=="tasks.task.list"
        if is_task:
            self.assertEqual(query["filter"]["UF_CRM_TASK"],"D_702")
            if self.error:
                return httpx.Response(403,json={"error":"no permission"})
        else:
            self.assertEqual(query["filter"]["BINDINGS"],[{"OWNER_TYPE_ID":2,"OWNER_ID":"702"}])
        items=self.tasks if is_task else self.activities
        offset=0 if self.repeat_page else query["start"]
        part=items[offset:offset+50]
        payload={"result":{"tasks":part} if is_task else part,"total":len(items)}
        if len(items)>offset+50:
            payload["next"]=offset+50
        return httpx.Response(200,json=payload)

    async def inspect(self):
        self.calls.clear()
        source=await verify_deals(self.report,self.facts,"https://quattrospace.bitrix24.ru/rest/12/offline/",
                     read_actions=True,transport=httpx.MockTransport(self.reply),sleep=AsyncMock())
        source["scheduled"]["checked_at"]=self.now.isoformat()
        self.assertNotIn("private text",str(source))
        b=build(self.report,source,self.now)
        self.assertNotIn("tasks/task/view",digest(personal(b,OPS)))
        self.assertNotIn("private text",str(b))
        return b,source,digest(personal(b,SALES))

    async def test_one_original_multiple_representations(self):
        b,src,msg=await self.inspect()
        self.assertEqual(len(b["cards"]),1)
        self.assertEqual(len(src["scheduled"]["actions"]),0)
        self.assertEqual(len(src["scheduled"]["tasks"]),1)
        self.assertEqual(msg.count("Задача №75"),1)
        self.assertIn("https://quattrospace.bitrix24.ru/company/personal/user/77/tasks/task/view/75/",msg)
        self.assertEqual(msg.count("/crm/deal/details/702/"),1)
        self.assertNotIn("Нет следующего",msg)
        self.assertFalse(b["gaps"])
        self.assertEqual(self.calls.count("crm.deal.get"),2)

    async def test_two_independent_tasks_and_another_activity_same_deadline(self):
        self.tasks.append(task(76))
        self.activities.append(activity(21,TYPE_ID="2"))
        b,src,msg=await self.inspect()
        self.assertEqual(len(b["cards"]),3)
        self.assertIn("Дело №21",msg)
        self.assertEqual(msg.count("/tasks/task/view/"),2)
        self.assertEqual(msg.count("/crm/deal/details/702/"),1)
        sender=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(
            chat_id=SALES,message_id=44,date=self.now)))
        settings=SimpleNamespace(owner_id=OWNER,allowed_user_ids={OWNER,SALES})
        with TemporaryDirectory() as temp:
            for _ in range(2):
                await notify(b,src,settings,sender,Journal(Path(temp)/"state.db"),self.now)
        sender.send_message.assert_awaited_once()
        params=sender.send_message.await_args.kwargs
        self.assertEqual(params["text"].count("К задаче №"),2)
        self.assertEqual(sum("/tasks/task/view/" in e.url for e in params["entities"]),2)
        self.assertEqual(params["text"].count("Открыть сделку"),1)

    async def test_completed_task_and_open_activity_no_new_work(self):
        self.tasks=[task(status="5")]
        b,_,msg=await self.inspect()
        self.assertEqual(len(b["cards"]),1)
        self.assertIn("Сверить статус",msg)
        self.assertNotIn("Нет следующего шага",msg)
        self.assertFalse(personal(b,OWNER,owner=True)["cards"])
        self.activities=[]
        self.case["next_missing"]=False
        self.assertFalse((await self.inspect())[0]["cards"])

    async def test_hold_marker_and_direct_promise_are_not_guessed(self):
        self.event["bookings"][0]["optionExpiresAt"]="2027-01-18"
        self.tasks=[task(xmlId=marker("spring","702","2027-01-18"),status="5")]
        self.activities=[]
        self.case["next_missing"]=False
        b,_,msg=await self.inspect()
        self.assertEqual(len(b["cards"]),1)
        self.assertIn("Сверить результат",msg)
        self.assertIn("/tasks/task/view/75/",msg)
        self.assertIn("erp.quattro.space/events/spring/estimate",msg)
        self.tasks[0]["xmlId"]=marker("spring","702","2027-01-17")
        self.assertNotIn("/tasks/task/view", (await self.inspect())[2])
        self.case.update(promise="pending",promise_by=at("10:20"),task_id="75")
        b,_,msg=await self.inspect()
        self.assertEqual(msg.count("Сверить результат"),1)
        self.assertIn("выполнена ли договорённость",msg)
        self.assertEqual(len(b["cards"]),2)

    async def test_scheduled_or_pending_control_is_not_overdue(self):
        self.activities=[]
        for edit in [{"status":"4"},{"status":"6"},{"deadline":at("15:00")}]:
            self.tasks=[task(**edit)]
            b,_,msg=await self.inspect()
            self.assertFalse(b["cards"])
            self.assertNotIn("Нет следующего",msg)
        self.tasks=[task(deadline=None)]
        self.assertIn("Уточнить срок", (await self.inspect())[2])

    async def test_unauthorized_incomplete_and_ambiguous(self):
        for edit in [{"ufCrmTask":["D_700"]},{"responsibleId":"99"},{"status":"-1"},
                     {"id":"77/other"},{"deadline":"invalid"}]:
            self.tasks=[task(**edit)]
            b,_,msg=await self.inspect()
            self.assertTrue(b["gaps"])
            self.assertFalse(b["cards"])
            self.assertNotIn("tasks/task/view",msg)
        self.error=True
        self.activities=[]
        b,_,msg=await self.inspect()
        self.assertTrue(b["gaps"])
        self.assertNotIn("Нет следующего шага",msg)

    async def test_paginated_no_duplicate_and_no_partial(self):
        self.tasks=[task(i,status="5") for i in range(1,51)]+[task()]
        b,_,msg=await self.inspect()
        self.assertEqual(self.calls.count("tasks.task.list"),2)
        self.assertEqual(len(b["cards"]),1)
        self.assertIn("Задача №75",msg)
        self.repeat_page=True
        b,_,msg=await self.inspect()
        self.assertTrue(b["gaps"])
        self.assertNotIn("Нет следующего шага",msg)
        self.assertNotIn("tasks/task/view",msg)

    async def test_secondary_binding_and_correct_relation_type(self):
        self.activities=[activity(OWNER_ID="902",OWNER_TYPE_ID="3",
                                  BINDINGS=[dict(OWNER_ID="702",OWNER_TYPE_ID="2")])]
        b,_,msg=await self.inspect()
        self.assertFalse(b["gaps"])
        self.assertEqual(msg.count("Задача №75"),1)
        self.activities[0]["TYPE_ID"]="2"
        self.assertEqual(len((await self.inspect())[0]["cards"]),2)

    async def test_mid_read_reassignment(self):
        self.reassigned=True
        b,src,msg=await self.inspect()
        self.assertTrue(b["gaps"])
        self.assertFalse(src["scheduled"]["tasks"])
        self.assertNotIn("Задача №75",msg)
        self.assertNotIn("Нет следующего шага",msg)

    async def test_crm_only_authorized_deal_before_booking(self):
        self.report["events"]=[]
        self.facts["crm"]["checked_at"]=datetime.now(MSK).isoformat()
        src=await verify_deals({},self.facts,"https://quattrospace.bitrix24.ru/rest/12/offline/",
                     read_actions=True,transport=httpx.MockTransport(self.reply),sleep=AsyncMock())
        self.assertEqual(src["scheduled"]["tasks"][0]["task"],"75")
        self.assertEqual(src["scheduled"]["owners"],{"702":SALES})
        self.assertEqual(self.calls.count("tasks.task.list"),1)
        self.calls=[]
        self.case["manager"]=OPS
        src=await verify_deals({},self.facts,"https://quattrospace.bitrix24.ru/rest/12/offline/",
                     read_actions=True,transport=httpx.MockTransport(self.reply),sleep=AsyncMock())
        self.assertEqual(self.calls,["crm.deal.get"])
        self.assertFalse(src["scheduled"]["tasks"])
        self.assertFalse(src["crm"]["cases"][0]["assigned"])

    async def test_one_lookup_with_both_crm_and_booking(self):
        with patch("integrations.day_assignments.datetime") as tm:
            tm.now.return_value=self.now
            _,_,msg=await self.inspect()
        self.assertEqual(self.calls.count("tasks.task.list"),1)
        self.assertEqual(msg.count("/tasks/task/view/75/"),1)

    async def test_compact_links_resolve_on_actual_utf16_boundaries(self):
        b,_,msg=await self.inspect()
        text="🟠 Проверить\n"+msg
        result=telegram_body(text)
        self.assertNotIn("https://",result["text"])
        body=result["text"].encode("utf-16-le")
        for ent in result["entities"]:
            word=body[2*ent.offset:2*(ent.offset+ent.length)].decode("utf-16-le")
            self.assertEqual(word,"К задаче №75" if "tasks/task" in ent.url else "Открыть сделку")
        self.assertEqual(len(result["entities"]),2)
        self.assertEqual(telegram_body("https://foreign.example/test")["entities"],[])
        self.assertEqual(telegram_body(CRM+"deal/details/702/?other")["entities"],[])

    async def test_split_does_not_break_a_link(self):
        _,_,msg=await self.inspect()
        msgs=list(day_messages("\n\n".join([msg]*48)))
        self.assertGreater(len(msgs),1)
        self.assertTrue(all(units(m["text"])<=3500 and "https" not in m["text"] for m in msgs))
        self.assertEqual(sum(len(m["entities"]) for m in msgs),96)

    async def test_old_task_reply_not_reused_after_expiry(self):
        _,src,_=await self.inspect()
        src["scheduled"]["checked_at"]=at("10:00")
        msg=digest(personal(build(self.report,src,self.now),SALES))
        self.assertNotIn("/tasks/task/view/",msg)
        self.assertNotIn("Нет следующего",msg)

    async def test_unconfirmed_task_must_not_escalate_a_promise(self):
        self.case.update(promise="pending",promise_by=at("10:10"),task_id="75",next_missing=False)
        self.activities=[]
        self.facts["corrections"]={"deal/702/promise":dict(recipient=SALES,due=at("10:10"),
                                 delivered_at=at("10:15"),fix_by=at("10:25"))}
        for status in ["4","6"]:
            self.tasks=[task(status=status)]
            b,src,msg=await self.inspect()
            self.assertFalse(personal(b,OWNER,owner=True)["cards"])
            self.assertIn("Сверить статус задачи",msg)
            src["scheduled"]["checked_at"]=at("10:00")
            b=build(self.report,src,self.now)
            self.assertFalse(personal(b,OWNER,owner=True)["cards"])
            self.assertEqual(b["cards"][0]["stage"],"unknown")

    async def test_crossed_references_do_not_choose_a_random_task(self):
        self.case.update(promise="pending",promise_by=at("10:10"),task_id="76",activity_id="20")
        self.tasks.append(task(76))
        b,_,msg=await self.inspect()
        self.assertEqual(b["cards"][0]["stage"],"unknown")
        self.assertNotIn("/tasks/task/view",msg)
        self.assertTrue(b["gaps"])

    async def test_promise_ref_and_unknown_permissions(self):
        self.case.update(next_missing=False,events=[dict(id="quote",kind="promise",at=at("10:03"),
                         action="quote",due=at("10:15"),task_id="75")])
        b,_,msg=await self.inspect()
        self.assertEqual(len(b["cards"]),1)
        self.assertIn("Отправить КП",msg)
        self.assertIn("/tasks/task/view/75/",msg)
        self.assertEqual(msg.count("10:15"),1)
        self.tasks[0]["status"]="5"
        self.activities=[]
        b,_,msg=await self.inspect()
        self.assertIn("Отправка КП не подтверждена",msg)
        self.assertNotIn("Отправить КП",msg)
        self.error=True
        b,_,msg=await self.inspect()
        self.assertEqual(b["cards"][0]["stage"],"unknown")
        self.assertNotIn("/tasks/task/view/",msg)
        self.assertIn("Откройте сделку",msg)
