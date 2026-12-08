"""Punch file import (method C): preview first, then commit all-or-nothing.

Accepts CSV exported from BioTime/TimeMoto-style software. Times are read as
Cairo wall-clock time (day first: 13/12/2026) and stored as UTC instants plus
the original string. Dedup is per device + user id + minute, so the same punch
arriving by pull (with seconds) and by file (without) is one row.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from .models import CAIRO, AuditLog, Device, DeviceUser, RawPunch
from . import services

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 200_000

ID_NAMES = {"user id", "userid", "user_id", "id", "no", "no.", "badge", "employee id", "رقم البصمة", "رقم"}
TIME_NAMES = {"time", "datetime", "date time", "timestamp", "check time", "punch time", "date/time", "التاريخ والوقت", "الوقت"}
DATE_NAMES = {"date", "التاريخ"}
FORMATS = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
           "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"]


@dataclass
class Preview:
    ok: bool = False
    total: int = 0
    new: int = 0
    duplicates: int = 0
    unlinked: dict = field(default_factory=dict)  # user_id -> count
    errors: list = field(default_factory=list)  # (line, message)
    first: datetime | None = None
    last: datetime | None = None
    ambiguous: int = 0
    locked_month: int = 0
    rows: list = field(default_factory=list)


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1256"):
        try:
            return raw.decode(enc)
        except UnicodeError:
            continue
    raise ValueError("encoding not recognised")


def parse_time(text: str):
    text = text.strip()
    for f in FORMATS:
        try:
            naive = datetime.strptime(text, f)
        except ValueError:
            continue
        aware = naive.replace(tzinfo=CAIRO)
        back = aware.astimezone(dt_timezone.utc).astimezone(CAIRO).replace(tzinfo=None)
        if back != naive:
            raise ValueError("وقت مش موجود (فجوة التوقيت الصيفي)")
        ambiguous = naive.replace(tzinfo=CAIRO, fold=0).utcoffset() != naive.replace(tzinfo=CAIRO, fold=1).utcoffset()
        return aware.astimezone(dt_timezone.utc), ambiguous
    raise ValueError(f"صيغة وقت غير معروفة: {text[:30]}")


def preview(device: Device, raw: bytes) -> Preview:
    pv = Preview()
    if len(raw) > MAX_BYTES:
        pv.errors.append((0, "الملف أكبر من 5 ميجا"))
        return pv
    try:
        text = _decode(raw)
    except ValueError as e:
        pv.errors.append((0, str(e)))
        return pv
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        pv.errors.append((0, "الملف فاضي"))
        return pv
    if len(rows) > MAX_ROWS:
        pv.errors.append((0, "عدد الصفوف كبير جدًا"))
        return pv

    header = [c.strip().lower() for c in rows[0]]
    id_i = next((i for i, h in enumerate(header) if h in ID_NAMES), None)
    time_i = next((i for i, h in enumerate(header) if h in TIME_NAMES), None)
    date_i = next((i for i, h in enumerate(header) if h in DATE_NAMES), None)
    has_header = id_i is not None and (time_i is not None or date_i is not None)
    if has_header:
        body, start_line = rows[1:], 2
        if time_i is None:
            time_i = date_i + 1 if date_i is not None and date_i + 1 < len(header) else None
            if time_i is None:
                pv.errors.append((1, "مش لاقي عمود الوقت"))
                return pv
            date_only = True
        else:
            date_only = False
    else:
        if len(rows[0]) < 2:
            pv.errors.append((1, "الملف لازم يبقى فيه عمودين على الأقل: رقم البصمة والوقت"))
            return pv
        id_i, time_i, date_i, date_only = 0, 1, None, False
        body, start_line = rows, 1

    parsed = []
    for n, r in enumerate(body, start=start_line):
        try:
            uid_txt = r[id_i].strip()
            if not uid_txt.isdigit():
                raise ValueError("رقم البصمة لازم يبقى رقم")
            if date_only:
                t_txt = f"{r[date_i].strip()} {r[time_i].strip()}"
            else:
                t_txt = r[time_i].strip()
            when, amb = parse_time(t_txt)
            parsed.append((int(uid_txt), when, t_txt))
            pv.ambiguous += amb
        except (IndexError, ValueError) as e:
            pv.errors.append((n, str(e) if isinstance(e, ValueError) else "صف ناقص"))
            if len(pv.errors) >= 20:
                break
    pv.total = len(parsed)
    if pv.errors:
        return pv  # reject the whole file, never save half

    now = timezone.now()
    if any(w > now + timedelta(minutes=5) for _, w, _ in parsed):
        pv.errors.append((0, "فيه قراءات بوقت مستقبلي (ساعة الجهاز غلط؟)"))
        return pv

    keys = {(u, w.replace(second=0, microsecond=0)) for u, w, _ in parsed}
    existing = set(RawPunch.objects.filter(device=device, user_id__in={u for u, _ in keys},
                                           minute_key__gte=min(k[1] for k in keys),
                                           minute_key__lte=max(k[1] for k in keys)).values_list("user_id", "minute_key"))
    linked = set(DeviceUser.objects.filter(device=device, end_date__isnull=True).values_list("user_id", flat=True))
    seen = set()
    for u, w, orig in parsed:
        k = (u, w.replace(second=0, microsecond=0))
        if k in existing or k in seen:
            pv.duplicates += 1
            continue
        seen.add(k)
        pv.new += 1
        pv.rows.append((u, w, orig))
        if u not in linked:
            pv.unlinked[u] = pv.unlinked.get(u, 0) + 1
        if services.is_locked(w.astimezone(CAIRO).date()):
            pv.locked_month += 1
    pv.first = min(w for _, w, _ in parsed)
    pv.last = max(w for _, w, _ in parsed)
    pv.ok = True
    return pv


def commit(device: Device, pv: Preview, user, through: datetime | None = None) -> dict:
    if not pv.ok:
        raise ValueError("preview failed")
    with transaction.atomic():
        objs = [RawPunch(device=device, user_id=u, occurred_at=w, minute_key=w.replace(second=0, microsecond=0),
                         original=orig[:40], source="file") for u, w, orig in pv.rows]
        RawPunch.objects.bulk_create(objs, ignore_conflicts=True)
        new_through = through or pv.last
        if new_through and (not device.data_through or new_through > device.data_through):
            device.data_through = new_through
        device.last_sync_at = timezone.now()
        device.save(update_fields=["data_through", "last_sync_at"])
        AuditLog.objects.create(actor=user, action="import_punches", detail={
            "device": device.serial, "new": pv.new, "duplicates": pv.duplicates, "unlinked": len(pv.unlinked)})
    stats = {}
    if pv.first and pv.last:
        d0 = pv.first.astimezone(CAIRO).date() - timedelta(days=1)
        d1 = pv.last.astimezone(CAIRO).date() + timedelta(days=1)
        stats = services.recompute_range(d0, d1)
    stats.update(new=pv.new, duplicates=pv.duplicates, unlinked=len(pv.unlinked))
    return stats
