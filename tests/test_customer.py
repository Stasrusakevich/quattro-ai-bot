"""Operational scenarios with synthetic ids, dates and no live credentials."""
from datetime import timedelta
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
import unittest

from checks.customer import clock, instant, PAUSE_FROM, RESUME
from checks.day_preview import at, DAY, OWNER, SALES, OPS, scenario
from checks.first_line import build, personal
from checks.day_service import notices, digest, Journal, notify


def hours(start, end, day=DAY):
    return [f"{day}T{t}:00+03:00" for t in (start,end)]


def event(eid, kind, t, **data):
    return dict(id=eid,kind=kind,at=at(t),**data)


def customer(*events, **data):
    base = dict(type="lead", id=700, manager=SALES, assigned=True, primary=True, active=True,
                assigned_since=at("09:50"), coverage="verified", events=list(events))
    return {**base,**data}


DUTY = {DAY:[hours("10:00","13:00"),hours("14:00","19:00")]}
IN = event("i1","inbound","10:00")
PROMISE = event("p1","promise","10:10",action="quote",due=at("11:30"))
CFG = SimpleNamespace(owner_id=OWNER,allowed_user_ids={SALES,OPS,OWNER})


def board(case,t="17:00",duty=DUTY,**extra):
    report,facts,_ = scenario(1)
    report.update(events=[],checked_at=at(t))
    facts.update(checked_at=at(t),corrections={})
    facts.update(extra)
    facts["crm"].update(checked_at=at(t),cases=[case],shifts={str(SALES):duty})
    facts["delivery"].update(checked_at=at(t))
    facts["handoff"].update(checked_at=at(t))
    return build(report,facts,instant(at(t))),facts


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def test_grouped_reminders_keep_independent_receipts(self):
        case=customer(PROMISE,IN,primary=False,reply_by=at("10:15"))
        b,f=board(case)
        now=instant(at("17:00"))
        bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(
            chat_id=SALES,message_id=123,date=now)))
        with TemporaryDirectory() as folder:
            db=Path(folder)/"test.db"
            await notify(b,f,CFG,bot,Journal(db),now)
            first=bot.send_message.await_args.kwargs["text"]
            self.assertEqual(first.count("Открыть лид"),1)
            self.assertEqual([e.url for e in bot.send_message.await_args.kwargs["entities"]],
                             ["https://quattrospace.bitrix24.ru/crm/lead/details/700/"])
            self.assertIn("Отправить КП",first)
            self.assertIn("Ответить клиенту",first)
            await notify(b,f,CFG,bot,Journal(db),now)
            bot.send_message.assert_awaited_once()
            case["events"].append(event("second","promise","15:55",action="estimate",due=at("16:10")))
            b,f=board(case)
            await notify(b,f,CFG,bot,Journal(db),now)
            last=bot.send_message.await_args.kwargs["text"]
            self.assertIn("Отправить смету",last)
            self.assertNotIn("Отправить КП",last)


class WorkingTime(unittest.TestCase):
    def test_shift_end_and_weekend(self):
        friday="2027-01-15"
        duty={friday:[hours("10:00","19:00",friday)],"2027-01-16":[],"2027-01-17":[],**DUTY}
        start=instant(friday+"T18:55:00+03:00")
        for moment,expected in [(start,0),(instant(at("10:04")),9),(instant(at("10:10")),15)]:
            due,elapsed=clock(duty,start,moment)
            self.assertEqual(due,instant(at("10:10")))
            self.assertEqual(elapsed,timedelta(minutes=expected))
        del duty["2027-01-16"]
        self.assertEqual(clock(duty,start,instant(at("10:10"))),(None,None))

    def test_holiday_does_not_consume_budget_even_with_a_duty(self):
        a,b="2026-12-28","2027-01-11"
        duty={a:[hours("10:00","19:00",a)],b:[hours("10:00","19:00",b)],
              "2026-12-30":[hours("10:00","19:00","2026-12-30")]}
        due,elapsed=clock(duty,instant(a+"T18:55:00+03:00"),RESUME+timedelta(hours=10,minutes=4))
        self.assertEqual(due,RESUME+timedelta(hours=10,minutes=10))
        self.assertEqual(elapsed,timedelta(minutes=9))
        b,f=board(customer(IN))
        for moment in (PAUSE_FROM,RESUME-timedelta(seconds=1)):
            b["checked_at"]=f["delivery"]["checked_at"]=moment.isoformat()
            f["delivery"]["windows"]={str(uid):dict(start=moment.isoformat(),end=RESUME.isoformat())
                                      for uid in (SALES,OWNER)}
            self.assertFalse(list(notices(b,f,CFG)))

    def test_breaks_and_overlaps(self):
        start=instant(at("12:55"))
        self.assertEqual(clock(DUTY,start,start)[0],instant(at("14:10")))
        self.assertEqual(clock(DUTY,start,instant(at("14:03")))[1],timedelta(minutes=8))
        overlap={DAY:[hours("10:00","13:30"),hours("13:00","18:30")]}
        self.assertEqual(clock(overlap,start,instant(at("15:30"))),(None,None))

    def test_strict_four_hours_and_no_automatic_transfer(self):
        lead=customer(IN,event("i2","missed","14:58"))
        for t,expected in [("10:09",None),("10:10","remind"),("10:15","check"),
                           ("14:59","check"),("15:00","check"),("15:01","alarm")]:
            b,f=board(lead if t>="14:58" else customer(IN),t)
            items=personal(b,SALES)["cards"]
            self.assertEqual(items[0]["stage"] if items else None,expected)
            self.assertEqual(len(personal(b,OWNER,owner=True)["cards"]),int(expected=="alarm"))
            if items:
                self.assertEqual(items[0]["due"],at("10:15"))
            if expected=="alarm":
                sends=list(notices(b,f,CFG))
                self.assertEqual([s[0] for s in sends],[OWNER])
                self.assertIn("автоматически не менялся",sends[0][2])
        self.assertEqual(lead["manager"],SALES)

    def test_no_escalation_without_proof_or_with_prior_response(self):
        for lead in [customer(IN,assigned_since=at("12:15")),customer(IN,assigned=False),
                     customer(IN,primary=False),customer(IN,event("a","attempt","11:01")),
                     customer(IN,event("a","contact","11:01")),customer(IN,coverage="partial"),
                     customer(IN,event("r","reply","10:02"),event("i2","inbound","10:32"))]:
            b,_=board(lead)
            self.assertFalse(any(c["stage"]=="alarm" for c in b["cards"]))
        b,f=board(customer(IN),duty={})
        self.assertEqual(b["cards"][0]["stage"],"unknown")
        self.assertFalse(list(notices(b,f,CFG)))


class Contacts(unittest.TestCase):
    def test_new_question_coexists_with_promise(self):
        lead=customer(PROMISE,IN,event("r","reply","10:02"),event("i2","inbound","11:00"),
                      reply_by=at("11:15"))
        b,f=board(lead)
        self.assertEqual({c["key"] for c in b["cards"]},{"lead/700/reply/i2","lead/700/promise/p1"})
        message=digest(personal(b,SALES))
        self.assertEqual(message.count("Лид №700"),1)
        self.assertEqual(message.count("/crm/lead/details/700/"),1)
        self.assertIn("Отправить КП",message)
        self.assertIn("Ответить клиенту",message)
        self.assertNotIn("Лид №700",digest(personal(b,OPS)))
        self.assertFalse(any(c["stage"]=="alarm" for c in b["cards"]))
        old=customer(promise="pending",promise_by=at("10:00"),inbound=at("11:00"),reply_by=at("11:15"))
        del old["events"]
        self.assertEqual(len(board(old)[0]["cards"]),2)

    def test_internal_activity_does_not_extend_last_contact(self):
        call=event("call","contact","10:02")
        lead=customer(call,dict(call),event("note","internal","16:30"),next_missing=True)
        b,_=board(lead)
        self.assertIn("10:02",b["cards"][0]["items"][0])
        self.assertNotIn("16:30",str(b["cards"]))
        lead["next_at"]=at("18:00")
        self.assertFalse(board(lead)[0]["cards"])
        lead["next_at"]=at("10:00")
        self.assertEqual(board(lead)[0]["cards"][0]["stage"],"unknown")

    def test_older_activity_does_not_reopen_and_internal_does_not_resolve(self):
        lead=customer(event("r","reply","10:21"),event("i2","missed","10:20"),IN)
        self.assertFalse(board(lead)[0]["cards"])
        lead=customer(IN,event("n","internal","10:07"))
        self.assertEqual(board(lead,"10:25")[0]["cards"][0]["stage"],"check")

    def test_promises_close_individually(self):
        p2=event("p2","promise","10:11",action="callback",due=at("12:30"))
        lead=customer(PROMISE,p2,event("r","reply","11:01"),event("contact","contact","11:20"))
        self.assertEqual(len(board(lead)[0]["cards"]),2)
        lead["events"].append(event("x","fulfilled","11:24",action="quote",ref="p1",verified=True))
        self.assertEqual([c["title"] for c in board(lead)[0]["cards"]],["Перезвонить по договорённости"])
        lead["events"].append(event("y","cancelled","11:29",ref="p2",verified=True))
        self.assertFalse(board(lead)[0]["cards"])

    def test_rescheduled_never_reuses_old_deadline(self):
        lead=customer(PROMISE,event("new","rescheduled","11:00",ref="p1",verified=True,due=at("18:00")))
        corrections={"lead/700/promise/p1":dict(due=at("11:30"),recipient=SALES,delivered_at=at("12:00"),
                                               fix_by=at("14:00"))}
        b,_=board(lead,corrections=corrections)
        self.assertEqual(b["cards"][0]["stage"],"remind")
        self.assertEqual(b["cards"][0]["due"],at("18:00"))

    def test_ambiguous_and_unverified_evidence_do_not_generate_sends(self):
        for ev in [event("p1","reply","10:19"),event("r","fulfilled","12:00",ref="p1"),
                   event("r","fulfilled","12:00",ref="p1",action="callback",verified=True),
                   event("r","cancelled","12:00",ref="bad",verified=True), event("r","reply","18:00"),
                   event("r","unknown","10:22")]:
            b,f=board(customer(PROMISE,ev))
            self.assertTrue(b["gaps"])
            self.assertFalse(list(notices(b,f,CFG)))

    def test_existing_task_and_closed_card(self):
        scheduled=dict(complete=True,checked_at=at("17:00"),
                       actions=[dict(deal="700",activity="200",manager=SALES,due=at("18:00"))])
        lead=customer(type="deal",next_missing=True)
        self.assertFalse(board(lead,scheduled=scheduled)[0]["cards"])
        scheduled["actions"][0]["due"]=at("16:50")
        b,_=board(lead,scheduled=scheduled)
        self.assertEqual([c["category"] for c in b["cards"]],["Дела"])
        self.assertFalse(board(customer(IN,active=False))[0]["cards"])
        for case in [dict(lead,active=False),dict(lead,manager=OPS)]:
            b,f=board(case,scheduled=scheduled)
            self.assertTrue(b["gaps"])
            self.assertFalse(b["cards"])
            self.assertFalse(list(notices(b,f,CFG)))
