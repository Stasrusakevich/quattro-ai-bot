"""Telegram rendering only. Text versions retain the original verified destinations."""
import re

from telegram import MessageEntity
from database.db import split_text

RECORD=re.compile(r"https://quattrospace\.bitrix24\.ru/crm/(deal|lead)/details/([1-9][0-9]*)/")
TASK=re.compile(r"https://quattrospace\.bitrix24\.ru/company/personal/user/[1-9][0-9]*/tasks/task/view/([1-9][0-9]*)/")
EVENT=re.compile(r"https://erp\.quattro\.space/events/[\w%.-]+/(checklist|estimate)")
SHEET=re.compile(r"https://docs\.google\.com/spreadsheets/d/17J2pu-YrzaI5wYhBqlJg97SX9Y4qEYPO_cKzNcI_LcM/edit#gid=[0-9]+")


def label(url):
    if m:=RECORD.fullmatch(url):
        return "Открыть сделку" if m[1]=="deal" else "Открыть лид"
    if m:=TASK.fullmatch(url):
        return f"К задаче №{m[1]}"
    if m:=EVENT.fullmatch(url):
        return "Чек-лист ERP" if m[1]=="checklist" else "Смета ERP"
    if SHEET.fullmatch(url):
        return "Чек-лист"
    return None


def units(s):
    return len(s.encode("utf-16-le"))//2


def telegram_body(text):
    parts, entities = [], []
    linked=False
    offset=0
    for raw in text.split("\n"):
        name=label(raw)
        separator=("   ·   " if linked and name else "\n") if parts else ""
        offset+=units(separator)
        if name:
            entities.append(MessageEntity(type=MessageEntity.TEXT_LINK,offset=offset,length=units(name),url=raw))
        linked=bool(name)
        parts.append(separator+(name or raw))
        offset+=units(name or raw)
    return {"text":"".join(parts),"entities":entities,"disable_web_page_preview":True}


def day_messages(text, limit=3500):
    """Keep each card together where possible, and never split a generated link."""
    chunk=""
    for block in text.split("\n\n"):
        combined=chunk+"\n\n"+block if chunk else block
        if units(combined)<=limit:
            chunk=combined
            continue
        if chunk:
            yield telegram_body(chunk)
        chunk=""
        for row in block.splitlines():
            for piece in split_text(row,limit):
                if units(chunk)+1+units(piece)>limit and chunk:
                    yield telegram_body(chunk)
                    chunk=""
                chunk=(chunk+"\n" if chunk else "")+piece
    if chunk:
        yield telegram_body(chunk)
