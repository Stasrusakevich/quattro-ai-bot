"""Rules for a verified CRM event stream. Does not read conversations or write to CRM."""
from datetime import datetime, timedelta, timezone
import re

MSK = timezone(timedelta(hours=3))
PAUSE_FROM = datetime(2026, 12, 29, tzinfo=MSK)
RESUME = datetime(2027, 1, 11, tzinfo=MSK)
TYPES = {"inbound", "missed", "reply", "attempt", "contact", "internal",
         "promise", "rescheduled", "fulfilled", "cancelled"}
TASKS = {"quote": "Отправить КП", "estimate": "Отправить смету",
         "callback": "Перезвонить по договорённости", "materials": "Отправить материалы"}


def instant(text):
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo:
            return dt.astimezone(MSK)
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def clock(schedule, start, observed):
    """Calendar coverage is explicit. An empty date is a day off, an absent date is unknown."""
    if not isinstance(schedule, dict) or not start or observed < start:
        return None, None
    due = None
    elapsed = timedelta()
    planned = timedelta()
    current = start.replace(hour=0, minute=0, second=0, microsecond=0)
    # A partial week must not silently become a full working calendar.
    for _ in range(370):
        if PAUSE_FROM <= current < RESUME:
            current = RESUME
            continue
        intervals = schedule.get(current.date().isoformat())
        if not isinstance(intervals, list):
            return (due, elapsed) if current > observed else (None, None)
        previous = current
        tomorrow = current + timedelta(days=1)
        for entry in intervals:
            if not isinstance(entry, list) or len(entry) != 2:
                return None, None
            a, b = map(instant, entry)
            if not a or not b or not previous <= a < b <= tomorrow:
                return None, None
            previous = b
            left = max(a, start)
            if left >= b:
                continue
            remaining = timedelta(minutes=15) - planned
            if due is None and b-left >= remaining:
                due = left + remaining
            planned += b-left
            elapsed += max(timedelta(), min(observed, b)-left)
        if observed < tomorrow and due:
            return due, elapsed
        current = tomorrow
    return None, None


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,64}",value):
        raise ValueError("invalid_reference")
    return value


def review(case, observed, shifts):
    """Normalize only explicit, ordered customer facts. Never equate an outgoing attempt with a reply."""
    events = case["events"]
    if any(case.get(k) for k in ("inbound","reply","dialogue","mail","message","promise","promise_by")):
        raise ValueError("ambiguous_stream")
    if not isinstance(events, list) or len(events) > 10000:
        raise ValueError("invalid_events")
    unique = {}
    timeline = []
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("invalid_event")
        eid = identifier(event.get("id"))
        when = instant(event.get("at"))
        kind = event.get("kind")
        if not when or when > observed or not isinstance(kind,str) or kind not in TYPES:
            raise ValueError("unknown_event")
        if eid in unique:
            if event != unique[eid]:
                raise ValueError("conflicting_id")
            continue
        unique[eid] = event
        timeline.append((when, eid, event))
    timeline.sort()
    incoming = last = last_reply = None
    attempted = unclear = missed = False
    last_incoming = None
    promises = {}
    for when,eid,event in timeline:
        kind = event["kind"]
        if kind == "internal":
            continue
        if kind in {"inbound","missed","reply","contact","fulfilled"}:
            last = when
        if kind in {"inbound","missed"}:
            if when == last_reply:
                raise ValueError("ambiguous_order")
            if not incoming:
                incoming = (when,eid)
            last_incoming = when
            missed |= kind=="missed"
        elif kind == "reply":
            if incoming and last_incoming == when:
                raise ValueError("ambiguous_order")
            last_reply = when
            incoming = None
            missed = attempted = unclear = False
        elif kind == "attempt":
            attempted |= bool(incoming)
        elif kind in {"contact","fulfilled"} and incoming:
            unclear = True
        if kind == "promise":
            due = instant(event.get("due"))
            action = event.get("action")
            if not isinstance(action,str) or action not in TASKS or not due or due < when:
                raise ValueError("invalid_promise")
            promises[eid] = (action, due, when, False)
        elif kind in {"rescheduled","fulfilled","cancelled"}:
            ref = identifier(event.get("ref"))
            if ref not in promises or event.get("verified") is not True:
                raise ValueError("missing_proof")
            action, due, changed, closed = promises[ref]
            if closed or when <= changed:
                raise ValueError("invalid_sequence")
            if kind == "rescheduled":
                due = instant(event.get("due"))
                if not due or due < when:
                    raise ValueError("invalid_reschedule")
            elif kind == "fulfilled" and event.get("action") != action:
                raise ValueError("mismatched_proof")
            promises[ref] = (action,due,when,kind!="rescheduled")

    result = {"last":last, "reply":None, "promises":[]}
    for ref,(action,due,_,closed) in promises.items():
        if not closed:
            result["promises"].append((ref,TASKS[action],due))
    if incoming:
        when,eid = incoming
        assigned_since = instant(case.get("assigned_since"))
        primary = (case["type"]=="lead" and case.get("primary") is True and last_reply is None
                   and not any(row[2]["kind"] in {"contact","attempt","fulfilled"} and row[0]<when
                               for row in timeline))
        due,elapsed = clock(shifts,when,observed) if primary else (instant(case.get("reply_by")),None)
        # The current assignee cannot be held responsible for a prior assignee's elapsed time.
        if (not assigned_since or assigned_since > when or (due and due < when)
                or case.get("assigned") is not True):
            due = elapsed = None
        transfer = bool(primary and not unclear and not attempted and elapsed and elapsed>timedelta(hours=4))
        result["reply"] = dict(id=eid,when=when,due=due,missed=missed,unclear=unclear,
                               attempted=attempted,transfer=transfer)
    return result
