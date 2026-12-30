"""Compile a self-contained demo from the real control rules. No network, no real records."""
import argparse
import json
from pathlib import Path
from datetime import datetime

from checks.first_line import MSK, STAGES, build, personal

SALES, OPS, OWNER = 11, 22, 33
DAY = "2027-01-18"


def at(clock):
    return f"{DAY}T{clock}:00+03:00"


def scenario(phase):
    moment = datetime.fromisoformat(at(["10:30","17:00","19:00","19:05"][phase]))
    verified = dict(checked_at=moment.isoformat(), complete=True)
    sample = {**verified, "events": []}
    facts = {**verified, "schema":1, "roster":{"11":"Анна","22":"Максим"},
             "routes":{}, "crm":{**verified,"cases":[]}, "handoff":{**verified,"days":{}},
             "delivery":{**verified,"windows":{str(k):dict(start=at("10:00"),end=at("20:00"))
                                             for k in (SALES,OPS,OWNER)}}}

    def booking(pid, d, hall, expires="", **receipt):
        revision = 2 if phase and pid in ("spring","conference") else 1
        sample["events"].append({
            "event_id":pid, "project_revision":revision, "reservation_group_revision":1,
            "project":{"projectId":pid, "event":{"bitrixUrl":"", "salesManager":"Пример"}},
            "bookings":[{"id":pid+str(i), "projectId":pid,"date":d,"hall":h,
                         "status":"tentative" if expires else "confirmed",
                         "optionExpiresAt":expires} for i,h in enumerate(hall.split("+"))]})
        facts["routes"][pid] = dict(verified=True, manager=SALES, realizer=OPS, revision=revision)
        if receipt:
            facts["handoff"]["days"][pid+"/"+d] = dict(revision=revision, group_revision=1, **receipt)

    booking("spring", "2027-03-03", "Шале", "2027-01-21" if phase else DAY)
    booking("training", "2027-02-09", "Компас", "2027-01-19")
    booking("conference", "2027-01-19", "Конференц-зал 2+Гримёрная",
            sheet="present",handoff="accepted" if phase else "review",
            accepted_by=OPS if phase else None, open=["staff","timing"] if not phase else ["staff"],
            payment="done" if phase else "due",payment_by=at("12:00"))
    booking("fora","2027-01-21","Мансарда",sheet="present" if phase else "missing")
    def case(i, **items):
        facts["crm"]["cases"].append(dict(type="lead" if i==701 else "deal",id=i,active=True,
            assigned=True,manager=SALES,coverage="verified",**items))
    case(701, inbound=at("10:07"), missed=True, reply_by=at("10:22"),
         reply=at("10:35") if phase else None, next_at=at("14:00") if not phase else "2027-01-19T11:00:00+03:00")
    case(702, promise="pending", promise_by=at("13:00"))
    case(703, message="2027-01-13T14:23:00+03:00",next_missing=not phase,
         next_at="2027-01-19T11:30:00+03:00" if phase else None)
    if phase:
        facts["corrections"] = {"deal/702/promise":dict(recipient=SALES,due=at("13:00"),
                                  delivered_at=at("13:05"),fix_by=at("18:00"))}
    if phase == 3:
        sample["complete"] = False
        facts["crm"]["complete"] = False
        facts["handoff"]["complete"] = False
    return sample,facts,moment


def compile_demo():
    states = []
    for phase in range(4):
        report, facts, moment = scenario(phase)
        board = build(report,facts,moment)
        states.append({name:personal(board,uid,owner=uid==OWNER)
                       for name,uid in (("sales",SALES),("ops",OPS),("owner",OWNER))})
    # No file/URL/CRM data is accepted by this exporter.
    raw = json.dumps({"states":states,"labels":STAGES}, ensure_ascii=False).replace("<", "\\u003c")
    html = Path(__file__).with_name("my_day.html").read_text(encoding="utf-8")
    return html.replace("/*DEMO_ONLY*/null",raw)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    args = parser.parse_args()
    args.output.write_text(compile_demo(),encoding="utf-8")
