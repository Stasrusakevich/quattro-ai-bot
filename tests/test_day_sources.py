from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace as Obj
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from checks.day_preview import SALES, OPS, OWNER, at, scenario
from checks.first_line import MSK, CRM, build, personal
from checks.day_service import Journal, notify, refresh, cross_check
from integrations.day_sheets import BOOK, TEMPLATE, TIMING, WORK, parse_checklist, reconcile
from integrations.day_assignments import verify_deals


def rows(n=3,pad=0):
    return ([[]]*pad+[["Статус чек-листа",WORK]]+[[s+":","10:00"] for s in TIMING]+
            [["Название специалиста","Время работы","Количество","","","","Статус"]]+
            [["Официант","12–16","1","Имя","Телефон","","Вызван, подтверждён"] for _ in range(n)]+
            [["Клининг","14–20","1"],["Хелпер"],["Мебель от нас: "],["Стул","10","50"]])


class Sheets(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report,self.facts,self.now=scenario(2)
        self.key="conference/2027-01-19"
        self.facts["sheets"]={self.key:dict(verified=True,sheet_id=9,revision=2,group_revision=1)}
        self.facts["handoff"]["days"][self.key]["open"]=[]
        self.calls=[]
        self.gid=9
        self.input=rows()

    def reply(self,req):
        self.assertEqual(req.method,"GET")
        self.assertEqual(req.url.host,"sheets.googleapis.com")
        self.calls.append(req.url.path)
        if req.url.path.endswith(BOOK):
            return httpx.Response(200,json={"sheets":[{"properties":{"sheetId":self.gid,"title":"Тест ' 1 "}}]})
        self.assertIn("'Тест '' 1 '!A1:C90",req.url.params.get_list("ranges"))
        return httpx.Response(200,json={"spreadsheetId":BOOK,"valueRanges":[
            {"range":"'Тест '' 1 '!A1:C90","values":[r[:3] for r in self.input]},
            {"range":"'Тест '' 1 '!G1:G90","values":[r[6:7] for r in self.input]}]})

    async def inspect(self,reply=None):
        return await reconcile(self.report,self.facts,self.now,"offline",transport=httpx.MockTransport(reply or self.reply))

    def test_variable_staff_sections(self):
        for n,pad in [(4,1),(6,2),(8,0),(3,7)]:
            parsed=parse_checklist(rows(n,pad))
            self.assertTrue(parsed["accepted"])
            self.assertEqual(parsed["open"],["staff"])
            self.assertEqual(parsed["details"]["staff"],f"Подтверждение выхода требует сверки, строки {9+n+pad}.")
            self.assertNotIn("Телефон",str(parsed))
        with self.assertRaises(ValueError):
            parse_checklist(rows()[:-2])

    async def test_read_with_stable_gid(self):
        src=await self.inspect()
        board=build(self.report,src,self.now)
        card=personal(board,OPS)["cards"][0]
        self.assertTrue(card["link"].endswith("#gid=9"))
        self.assertIn("строки 12",card["items"][0])
        self.assertNotIn("Телефон",str(board))
        self.assertEqual(len(self.calls),3)
        self.input[-4].extend(["","","","Вызван, подтвержден"])
        b=build(self.report,await self.inspect(),self.now)
        self.assertEqual(personal(b,OPS)["cards"],[])

    async def test_changed_tab_is_unknown(self):
        def move(req):
            response=self.reply(req)
            if len(self.calls)==2:
                self.gid=18
            return response
        src=await self.inspect(move)
        self.assertNotIn(self.key,src["handoff"]["days"])
        self.assertTrue(src["handoff"]["partial"])
        self.assertFalse(personal(build(self.report,src,self.now),OPS)["cards"])

    async def test_never_read_template_or_stale_map(self):
        for change in [{"sheet_id":TEMPLATE},{"verified":False},{"revision":0}]:
            before=deepcopy(self.facts)
            self.facts["sheets"][self.key].update(change)
            src=await self.inspect()
            self.assertNotIn(self.key,src["handoff"]["days"])
            self.assertEqual(self.calls,[])
            self.facts=before

    async def test_sheet_cannot_grant_ownership(self):
        self.facts["handoff"]["days"][self.key]["accepted_by"]=SALES
        board=build(self.report,await self.inspect(),self.now)
        self.assertFalse(personal(board,OPS)["cards"])
        self.assertFalse(any(c["stage"]=="alarm" and c["category"]=="Передача" for c in board["cards"]))


class Assignments(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report,self.facts,self.now=scenario(0)
        self.hook="https://quattrospace.bitrix24.ru/rest/100/offline/"
        self.event=self.report["events"][0]["project"]["event"]
        self.event.update(bitrixUrl=CRM+"deal/details/702/")
        self.facts["profiles"]=[{"verified":True,"bitrix_id":77,"telegram_id":SALES,"erp_names":["Пример"]},
                                {"verified":True,"bitrix_id":99,"telegram_id":OPS,"erp_names":["Другой"]}]
        self.uid="77"
        self.count=0

    def reply(self,r):
        self.count+=1
        self.assertEqual(r.method,"POST")
        self.assertEqual(str(r.url),self.hook+"crm.deal.get.json")
        return httpx.Response(200,json={"result":{"ID":"702","ASSIGNED_BY_ID":self.uid}})

    async def inspect(self,hook=None):
        src=await verify_deals(self.report,self.facts,hook or self.hook,transport=httpx.MockTransport(self.reply))
        return build(self.report,src,self.now)

    async def test_linked_deal_can_confirm_sales_without_prior_route(self):
        del self.facts["routes"]["spring"]
        board=await self.inspect()
        self.assertTrue(any("Шале" in b["label"] for b in personal(board,SALES)["bookings"]))
        self.assertEqual(self.count,1)

    async def test_reassignment_and_invalid_portal(self):
        self.uid="99"
        for hook in [self.hook,self.hook.replace(".ru/",".ru.example/")]:
            b=await self.inspect(hook)
            for uid in [SALES,OPS]:
                view=personal(b,uid)
                self.assertFalse(any("Шале" in r["label"] for r in view["bookings"]))
                self.assertFalse(any(r["key"]=="deal/702/promise" for r in view["cards"]))
            self.assertTrue(b["gaps"])
        self.assertEqual(self.count,1)

    async def test_dual_binding_or_changed_link_is_not_safe(self):
        self.facts["profiles"].append(dict(self.facts["profiles"][0]))
        self.assertTrue((await self.inspect())["gaps"])
        self.report["events"][0]["bookings"][0]["bitrixUrl"]=CRM+"deal/details/991/"
        self.assertTrue((await self.inspect())["gaps"])
        self.assertEqual(self.count,1)

    async def test_summary_gate_and_restart(self):
        cfg=Obj(owner_id=OWNER,allowed_user_ids={OWNER})
        bot=Obj(send_message=AsyncMock(return_value=Obj(message_id=1,chat_id=OWNER,date=self.now)))
        b=build(self.report,self.facts,self.now)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.sqlite3"
            for moment in ["19:00","10:30","10:30"]:
                self.facts["delivery"]["summary_at"]=at(moment)
                await notify(b,self.facts,cfg,bot,Journal(path),self.now)
        bot.send_message.assert_awaited_once()
        text=bot.send_message.await_args.kwargs["text"]
        self.assertIn("у команды 8",text)
        self.assertNotIn("№701",text)

    async def test_activity_is_an_existing_task_not_an_unanswered_client(self):
        entry={"OWNER_TYPE_ID":"2","ID":"901","OWNER_ID":"702","COMPLETED":"N",
               "RESPONSIBLE_ID":"77","DEADLINE":at("10:05")}
        result={"result":[entry],"total":1}
        deal={"ID":"702","ASSIGNED_BY_ID":"77","CLOSED":"N"}
        def reply(req):
            if req.url.path.endswith("crm.deal.get.json"):
                return httpx.Response(200,json={"result":deal})
            if req.url.path.endswith("tasks.task.list.json"):
                return httpx.Response(200,json={"result":{"tasks":[]},"total":0})
            self.assertTrue(req.url.path.endswith("crm.activity.list.json"))
            self.assertNotIn("DESCRIPTION",json.loads(req.content)["select"])
            return httpx.Response(200,json=result)
        async def cards():
            src=await verify_deals(self.report,self.facts,self.hook,transport=httpx.MockTransport(reply),
                                   sleep=AsyncMock(),read_actions=True)
            src["scheduled"]["checked_at"]=at("10:30")
            return [r for r in build(self.report,src,self.now)["cards"] if r["category"]=="Дела"]
        self.report["events"][0]["bookings"][0]["optionExpiresAt"]="2027-02-21"
        self.facts["crm"]["cases"]=self.facts["crm"]["cases"][:2]
        self.assertEqual(len(await cards()),1)  # shared deal alone is not proof of duplication
        self.facts["crm"]["cases"][1]["activity_id"]="901"
        self.assertFalse(await cards())  # explicit activity reference
        self.facts.pop("crm")
        self.assertEqual((await cards())[0]["title"],"Проверить открытое дело")
        for change in [{"RESPONSIBLE_ID":"1"},{"DEADLINE":""},{"COMPLETED":"Y"},
                       {"OWNER_ID":"222"},{"DEADLINE":at("13:00")}]:
            result["result"]=[{**entry,**change}]
            self.assertFalse(await cards())
        result.update(result=[entry],next=50)
        self.assertFalse(await cards())
        result.pop("next")
        deal["CLOSED"]="Y"
        self.assertFalse(await cards())

    async def test_read_pilot_never_enables_sending_or_claims_history(self):
        with TemporaryDirectory() as tmp:
            cfg=Obj(data_dir=Path(tmp))
            path=cfg.data_dir/"day-profiles.json"
            path.write_text(json.dumps({**self.facts,"valid_until":(datetime.now(MSK)+timedelta(hours=1)).isoformat()}))
            env={"QS_DAY_MODE":"read","QS_DAY_BITRIX_WEBHOOK_FILE":"offline"}
            with patch.dict(os.environ,env,clear=True):
                board,facts=await refresh(cfg)
                self.assertNotIn("delivery",facts)
                self.assertNotIn("crm",facts)
                self.assertIn("ERP",board["gaps"])
                os.environ["QS_DAY_MODE"]="notify"
                with self.assertRaises(FileNotFoundError):
                    await refresh(cfg)

    async def test_mid_review_calendar_change_blocks_delivery(self):
        client=Obj(review_index=AsyncMock(return_value=(4,[])))
        self.report["calendar_revision"]=3
        with patch.dict(os.environ,{"QS_DAY_BITRIX_WEBHOOK_FILE":"nonexistent"},clear=True):
            with self.assertRaisesRegex(ValueError,"Календарь изменился"):
                await cross_check(client,self.report,self.facts)
