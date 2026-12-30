"""Offline contract tests. No bot token, external calls or personal data."""
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock

from checks.day_preview import DAY, OPS, OWNER, SALES, at, compile_demo, scenario
from checks.day_service import Journal, digest, notify, notices, private_day
from checks.first_line import build, collect_review, deal_link, personal
from integrations.erp import ERPClient, ERPError


def by_key(board):
    return {c["key"]:c for c in board["cards"]}


def settings():
    return Obj(owner_id=OWNER, allowed_user_ids={SALES,OPS,OWNER})


class Rules(unittest.TestCase):
    def test_day_and_decisions(self):
        for phase, counts in enumerate([(8,0,0),(2,1,0),(2,1,2),(0,0,0)]):
            board = build(*scenario(phase))
            self.assertEqual(tuple(len(personal(board,uid,owner=uid==OWNER)["cards"])
                                   for uid in (SALES,OPS,OWNER)), counts)
            self.assertEqual(bool(board["gaps"]), phase==3)
        self.assertNotIn("вопросов нет", digest(personal(board,OWNER,owner=True)))
        self.assertNotIn("№702", digest(personal(build(*scenario(2)),OPS)))
        self.assertNotIn("№701", digest(personal(build(*scenario(0)),OWNER,owner=True)))

    def test_hold_expiry_inclusive_and_invalid(self):
        report,facts,now = scenario(0)
        row=report["events"][0]["bookings"][0]
        for exp, expected in [(DAY,"до конца дня"),("2027-01-19","до завтра"),("2027-01-17","прошёл"),
                              (None,"Уточнить"),("2027-03-04","Уточнить"),("bad","Уточнить")]:
            row["optionExpiresAt"]=exp
            item=next(c for c in build(report,facts,now)["cards"] if c["key"].startswith("spring/"))
            self.assertIn(expected,item["title"])
            self.assertNotEqual(item["stage"],"alarm")
        for status in ["inquiry","cancelled","blocked"]:
            row.update(status=status,optionExpiresAt=DAY)
            self.assertFalse(any(r["key"].startswith("spring/") for r in build(report,facts,now)["cards"]))

    def test_merged_halls_and_transfer(self):
        report,facts,now=scenario(1)
        rec=facts["handoff"]["days"]["conference/2027-01-19"]
        rec.update(payment="due",payment_by=at("16:00"))
        board=build(report,facts,now)
        self.assertEqual(len(personal(board,OPS)["cards"]),1)
        self.assertIn("Гримёрная",personal(board,OPS)["cards"][0]["subject"])
        payment=by_key(board)["conference/2027-01-19/payment"]
        self.assertEqual(payment["recipient"],SALES)
        self.assertEqual(payment["stage"],"check")
        for changes in [{"revision":1},{"group_revision":2},{"accepted_by":SALES}]:
            modified=deepcopy(facts)
            modified["handoff"]["days"]["conference/2027-01-19"].update(changes)
            board=build(report,modified,now)
            self.assertFalse(personal(board,OPS)["cards"])
            self.assertEqual(by_key(board)["conference/2027-01-19/handoff"]["stage"],"unknown")

    def test_no_guess_from_free_text_or_old_route(self):
        report,facts,now=scenario(0)
        facts["routes"]["spring"]["revision"]=999
        report["events"][0]["project"]["event"].update(responsible="Анна",salesManager="Анна")
        b=build(report,facts,now)
        c=personal(b,OWNER,owner=True)["cards"][0]
        self.assertEqual(c["stage"],"unknown")
        self.assertIsNone(c["recipient"])
        self.assertNotIn("Шале",digest(personal(b,SALES)))
        self.assertTrue(all("Шале" not in body for _,_,body in notices(b,facts,settings())))

    def test_missing_source_and_missing_document_differ(self):
        report,facts,now=scenario(0)
        key="fora/2027-01-21/handoff"
        self.assertEqual(by_key(build(report,facts,now))[key]["stage"],"check")
        facts["handoff"]["complete"]=False
        b=build(report,facts,now)
        self.assertEqual(by_key(b)[key]["stage"],"unknown")
        self.assertFalse(any("Заведите" in item for c in b["cards"] for item in c["items"]))
        self.assertIn("lead/701/reply",by_key(b))
        facts["checked_at"]=at("10:14")
        self.assertFalse(build(report,facts,now)["cards"])

    def test_evidence_and_card_overlaps(self):
        report,facts,now=scenario(0)
        case=facts["crm"]["cases"][0]
        case.update(mail=at("10:25"))
        self.assertEqual(by_key(build(report,facts,now))["lead/701/outcome"]["stage"],"unknown")
        case.update(reply=at("10:27"))
        self.assertFalse(any(c["key"].startswith("lead/") for c in build(report,facts,now)["cards"]))
        case.update(reply=None,mail=None)
        facts["crm"]["cases"].append(dict(case))
        self.assertEqual(sum(c["key"]=="lead/701/reply" for c in build(report,facts,now)["cards"]),1)
        facts["crm"]["cases"][-1]["assigned"]=False
        self.assertNotIn("lead/701/reply",by_key(build(report,facts,now)))
        self.assertIn("Разные сведения об одном обращении",build(report,facts,now)["gaps"])

    def test_no_alarm_old_receipt_wrong_person_or_coverage(self):
        report,facts,now=scenario(2)
        key="deal/702/promise"
        for change in [{"delivered_at":None},{"delivered_at":at("12:30")},{"due":at("10:00")},
                       {"recipient":OPS},{"fix_by":at("20:00")}]:
            f=deepcopy(facts)
            f["corrections"][key].update(change)
            self.assertNotEqual(by_key(build(report,f,now))[key]["stage"],"alarm")
        facts["crm"]["cases"][1].update(coverage="incomplete")
        self.assertNotIn(key,by_key(build(report,facts,now)))

    def test_minute_before_deadline_is_not_proof(self):
        report,facts,now=scenario(2)
        facts["crm"]["checked_at"]=at("18:59")
        facts["corrections"]["deal/702/promise"]["fix_by"]=at("19:00")
        facts["handoff"]["checked_at"]=at("18:57")
        self.assertEqual(len(personal(build(report,facts,now),OWNER,owner=True)["cards"]),0)
        report,facts,now=scenario(0)
        facts["crm"]["checked_at"]=at("10:21")
        self.assertEqual(by_key(build(report,facts,now))["lead/701/reply"]["stage"],"unknown")

    def test_safe_links_and_export(self):
        good="https://quattrospace.bitrix24.ru/crm/deal/details/932/"
        self.assertEqual(deal_link(good+"?any=details"),good)
        for raw in ["https://foreign.com/",good+"\\n",None,good.replace(".ru/",".ru.foo/")]:
            self.assertEqual(deal_link(raw),"")
        page=compile_demo()
        self.assertNotIn("/*DEMO_ONLY*/null",page)
        self.assertNotIn("fetch(",page)
        self.assertIn("default-src 'none'",page)

    def test_optional_detail_is_not_an_emergency_at_1900(self):
        report,facts,now=scenario(2)
        facts["handoff"]["days"]["conference/2027-01-19"]["open"]=["extras"]
        board=build(report,facts,now)
        self.assertEqual(personal(board,OPS)["cards"][0]["stage"],"check")
        self.assertEqual(len(personal(board,OWNER,owner=True)["cards"]),1)

    def test_no_naive_local_time(self):
        report,facts,now=scenario(0)
        with self.assertRaises(ValueError):
            build(report,facts,now.replace(tzinfo=None))
        facts["crm"]["cases"][0]["inbound"]="2027-01-18T07:07:00Z"
        self.assertIn("10:07",by_key(build(report,facts,now))["lead/701/reply"]["items"][0])


class Integration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/"test.db"
        self.j=Journal(self.path)
        self.s=settings()

    async def test_index_scope_and_conflicts(self):
        date0=date.fromisoformat(DAY)
        rows=[dict(id="a",projectId="far",date="2028-01-05",status="option",hall="Шале",client="private"),
              dict(id="b",date=DAY,status="confirmed",hall="Мансарда"),
              dict(id="c",projectId="late",date="2027-01-22",status="confirmed",hall="Компас")]
        response={"revision":1,"bookings":rows}
        api=Obj(_get_json=AsyncMock(return_value=response))
        rev,safe=await ERPClient.review_index(api)
        self.assertNotIn("client",safe[0])
        client=Obj(review_index=AsyncMock(return_value=(rev,safe)),event=AsyncMock(return_value={}))
        result=await collect_review(client,date0)
        client.event.assert_awaited_once_with("far")
        self.assertEqual(result["unlinked"],["b"])
        client.review_index.side_effect=[(rev,safe),(rev+1,safe)]
        with self.assertRaisesRegex(ERPError,"calendar_changed"):
            await collect_review(client,date0)

    async def test_batch_restart_and_no_blind_retry(self):
        report,facts,now=scenario(0)
        board=build(report,facts,now)
        bot=Obj(send_message=AsyncMock(side_effect=TimeoutError()))
        await notify(board,facts,self.s,bot,self.j,now)
        await notify(board,facts,self.s,bot,Journal(self.path),now)
        bot.send_message.assert_awaited_once()
        sent=bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"],SALES)
        self.assertIn("Шале",sent["text"])
        self.assertIn("Лид №701",sent["text"])
        self.assertLess(len(sent["text"]),4096)

    async def test_only_delivered_correction_can_escalate(self):
        report,facts,now=scenario(1)
        key="deal/702/promise"
        plan=facts["corrections"][key]
        del plan["delivered_at"]
        sender=Obj(send_message=AsyncMock(return_value=Obj(message_id=42,chat_id=SALES,date=now)))
        self.s.allowed_user_ids={SALES,OWNER}
        await notify(build(report,facts,now),facts,self.s,sender,self.j,now)
        self.assertIn("Исправьте до",sender.send_message.await_args.kwargs["text"])
        self.assertNotIn("delivered_at",plan)
        later,f2,time=scenario(2)
        f2["corrections"][key]=plan
        self.assertEqual(by_key(build(later,f2,time))[key]["stage"],"check")
        with_receipt=Journal(self.path).receipts(f2)
        after=build(later,with_receipt,time)
        self.assertEqual(by_key(after)[key]["stage"],"alarm")
        sender.send_message.return_value=Obj(message_id=55,chat_id=OWNER,date=time)
        await notify(after,with_receipt,self.s,sender,self.j,time)
        await notify(after,with_receipt,self.s,sender,Journal(self.path),time)
        self.assertEqual(sender.send_message.await_count,2)
        self.assertEqual(sender.send_message.await_args.kwargs["chat_id"],OWNER)
        self.assertIn("Максим",sender.send_message.await_args.kwargs["text"])
        plan["recipient"]=OPS
        self.assertNotIn("delivered_at",self.j.receipts(f2)["corrections"][key])
        f2["crm"]["cases"][1]["promise"]="done"
        self.assertNotIn(key,by_key(build(later,with_receipt,time)))

    async def test_delivery_windows_and_restricted_access(self):
        report,facts,now=scenario(0)
        board=build(report,facts,now)
        facts["delivery"]["windows"][str(SALES)]["end"]=at("10:30")
        self.assertFalse(list(notices(board,facts,self.s)))
        facts["delivery"]["windows"]={}
        self.assertFalse(list(notices(board,facts,self.s)))
        app=Obj(bot_data={"settings":self.s,"day_view":(board,facts)})
        self.assertIsNone(private_day(app,44,now))
        self.assertIn("Лид №701",private_day(app,SALES,now))
        self.assertNotIn("№701",private_day(app,OWNER,now))
        self.assertIn("устарела",private_day(app,SALES,now+timedelta(minutes=16)))

    async def test_group_and_foreign_chat_blocked(self):
        from bot import my_day
        message=Obj(reply_text=AsyncMock())
        ctx=Obj(application=Obj(bot_data={"settings":self.s}))
        for kind,uid in [("group",-100),("private",OPS),("private",SALES)]:
            await my_day(Obj(message=message,effective_user=Obj(id=SALES),
                             effective_chat=Obj(id=uid,type=kind)),ctx)
        message.reply_text.assert_awaited_once()
