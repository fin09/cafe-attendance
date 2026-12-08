"""Orchestration: policy lookup, recompute, month lock.

recompute_shift is the single place that turns raw punches + plan + corrections
into a DailyResult. Every trigger (import, correction, schedule change, policy
change) calls it, and it refuses to touch a locked month.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from . import engine
from .models import (
    AuditLog, Correction, DailyResult, DeviceUser, MonthLock, PolicyVersion, RawPunch, Shift, CAIRO,
)

SYNC_BUFFER_MIN = 30  # a day is "complete" only after a sync later than shift end + this


class MonthLocked(Exception):
    pass


def policy_for(day: date) -> tuple[engine.Policy, PolicyVersion | None]:
    pv = PolicyVersion.objects.filter(effective_from__lte=day).order_by("-effective_from", "-id").first()
    if not pv:
        return engine.Policy(), None
    return engine.Policy(
        late_grace_min=pv.late_grace_min, early_grace_min=pv.early_grace_min,
        ot_threshold_min=pv.ot_threshold_min, ot_round_min=pv.ot_round_min,
        merge_window_min=pv.merge_window_min, grace_forgives_payable=pv.grace_forgives_payable,
    ), pv


def active_lock(year: int, month: int) -> MonthLock | None:
    lock = MonthLock.objects.filter(year=year, month=month).order_by("-version").first()
    return lock if lock and lock.reopened_at is None else None


def is_locked(day: date) -> bool:
    return active_lock(day.year, day.month) is not None


def _links_for(shift: Shift):
    from django.db.models import Q
    return list(DeviceUser.objects.select_related("device").filter(
        Q(end_date__isnull=True) | Q(end_date__gte=shift.work_date), employee=shift.employee,
        start_date__lte=shift.work_date))


def _planned(s: Shift) -> engine.PlannedShift:
    return engine.PlannedShift(s.start_at, s.end_at, s.break_min)


def recompute_shift(shift: Shift) -> DailyResult:
    if is_locked(shift.work_date):
        raise MonthLocked(f"{shift.work_date:%Y-%m} is locked")
    policy, pv = policy_for(shift.work_date)
    links = _links_for(shift)

    # all of this employee's nearby shifts, so a punch is never counted twice
    near = list(Shift.objects.filter(employee=shift.employee,
                                     work_date__range=(shift.work_date - timedelta(days=1), shift.work_date + timedelta(days=1)),
                                     status=Shift.PUBLISHED).order_by("start_at"))
    if shift.pk not in [s.pk for s in near]:
        near.append(shift)
        near.sort(key=lambda s: s.start_at)

    punches: list[datetime] = []
    if links:
        lo = min(s.start_at for s in near) - timedelta(minutes=policy.window_before_min + 60)
        hi = max(s.end_at for s in near) + timedelta(minutes=policy.window_after_min + 60)
        for link in links:
            punches += list(RawPunch.objects.filter(device=link.device, user_id=link.user_id,
                                                     occurred_at__range=(lo, hi)).values_list("occurred_at", flat=True))
    buckets = engine.assign_to_shifts([_planned(s) for s in near], punches, policy)
    mine = buckets[[s.pk for s in near].index(shift.pk)]

    # replay decisions in order; a "revoke" cancels the most recent active one
    active: list[Correction] = []
    for c in shift.corrections.order_by("decided_at", "id"):
        if c.kind == Correction.REVOKE:
            if active:
                active.pop()
        else:
            active.append(c)
    corrected = False
    for c in active:
        if c.kind in (Correction.MANUAL_IN, Correction.MANUAL_OUT) and c.at:
            mine.append(c.at)
            corrected = True
        elif c.kind == Correction.CONFIRM:
            corrected = True

    end_plus = shift.end_at + timedelta(minutes=SYNC_BUFFER_MIN)
    data_complete = any(l.device.data_through and l.device.data_through >= end_plus for l in links)
    if corrected:
        data_complete = True

    r = engine.compute_day(_planned(shift), mine, policy, data_complete=data_complete)

    excused = ""
    for c in active:
        if c.kind == Correction.EXCUSE:
            excused = c.leave_type or "paid"
    ot_decided, ot_approved = False, 0
    for c in active:  # last decision wins
        if c.kind == Correction.OT_APPROVE:
            ot_decided, ot_approved = True, r.ot_calc_min
        elif c.kind == Correction.OT_REJECT:
            ot_decided, ot_approved = True, 0

    obj, _ = DailyResult.objects.update_or_create(shift=shift, defaults=dict(
        status=r.status, in_at=r.in_at, out_at=r.out_at, scheduled_min=r.scheduled_min, worked_min=r.worked_min,
        payable_regular_min=r.payable_regular_min, late_min=r.late_min, early_leave_min=r.early_leave_min,
        ot_calc_min=r.ot_calc_min, ot_approved_min=ot_approved, ot_decided=ot_decided,
        flags=",".join(r.flags), excused=excused, corrected=corrected, policy_version=pv,
        engine_version=engine.ENGINE_VERSION,
    ))
    return obj


def recompute_range(start: date, end: date) -> dict:
    done = held = 0
    for s in Shift.objects.filter(work_date__range=(start, end), status=Shift.PUBLISHED).select_related("employee"):
        try:
            recompute_shift(s)
            done += 1
        except MonthLocked:
            held += 1
    return {"recomputed": done, "held_locked": held}


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    a = datetime(day.year, day.month, day.day, tzinfo=CAIRO).astimezone(dt_timezone.utc)
    b = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=CAIRO).astimezone(dt_timezone.utc)
    return a, b


def make_shift(employee, day: date, start_t, end_t, break_min: int, label: str = "", status: str = Shift.DRAFT) -> Shift:
    """Build a shift from wall-clock times in Cairo; end <= start means it crosses midnight."""
    start = datetime.combine(day, start_t, tzinfo=CAIRO)
    end_day = day if end_t > start_t else day + timedelta(days=1)
    end = datetime.combine(end_day, end_t, tzinfo=CAIRO)
    return Shift(employee=employee, work_date=day, start_at=start.astimezone(dt_timezone.utc),
                 end_at=end.astimezone(dt_timezone.utc), break_min=break_min, label=label, status=status)


def shift_problems(employee, day: date, start_t, end_t, break_min: int, min_rest_h: int = 10, exclude_pk=None) -> list[str]:
    """Hard conflicts that must block saving."""
    cand = make_shift(employee, day, start_t, end_t, break_min)
    problems = []
    dur = (cand.end_at - cand.start_at).total_seconds() / 3600
    if dur > 16:
        problems.append("مدة الشيفت أطول من 16 ساعة")
    if break_min * 60 >= dur * 3600:
        problems.append("البريك أكبر من الشيفت")
    others = Shift.objects.filter(employee=employee, work_date__range=(day - timedelta(days=1), day + timedelta(days=1)))
    if exclude_pk:
        others = others.exclude(pk=exclude_pk)
    for o in others:
        if o.start_at < cand.end_at and cand.start_at < o.end_at:
            problems.append("الشيفت بيتداخل مع شيفت تاني للموظف")
        else:
            gap = (cand.start_at - o.end_at) if cand.start_at >= o.end_at else (o.start_at - cand.end_at)
            if gap < timedelta(hours=min_rest_h) and gap >= timedelta(0):
                problems.append(f"الراحة بين الشيفتين أقل من {min_rest_h} ساعات")
    return list(dict.fromkeys(problems))


def open_exceptions(start: date, end: date):
    """Results that need a supervisor decision (S08)."""
    qs = DailyResult.objects.select_related("shift__employee").filter(shift__work_date__range=(start, end))
    items = []
    now = timezone.now()
    for r in qs:
        if r.shift.end_at > now:  # shift hasn't finished: nothing to decide yet
            continue
        flags = r.flags.split(",") if r.flags else []
        if r.status == engine.INCOMPLETE and not r.corrected:
            items.append((r, "incomplete"))
        elif r.status == engine.PENDING_DATA:
            items.append((r, "pending_data"))
        elif r.status == engine.ABSENT and not r.excused and not r.corrected:
            items.append((r, "absent"))
        elif r.ot_calc_min and not r.ot_decided:
            items.append((r, "ot"))
        elif "odd_punches" in flags and not r.corrected:
            items.append((r, "odd"))
    items.sort(key=lambda t: t[0].shift.start_at)
    return items


def lock_month(year: int, month: int, user, rows: list[dict]) -> MonthLock:
    first = date(year, month, 1)
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
    if active_lock(year, month):
        raise MonthLocked("already locked")
    blocking = [i for i in open_exceptions(first, last) if i[1] != "absent"]
    if blocking:
        raise ValueError(f"{len(blocking)} بند مفتوح لازم يتحسم قبل القفل")
    latest_end = Shift.objects.filter(work_date__range=(first, last), status=Shift.PUBLISHED).order_by("-end_at").first()
    policy, _ = policy_for(last)
    if latest_end and timezone.now() < latest_end.end_at + timedelta(minutes=policy.window_after_min):
        raise ValueError("آخر شيفت في الشهر لسه ما خلّصش نافذة البصمة بتاعته")
    prev = MonthLock.objects.filter(year=year, month=month).order_by("-version").first()
    with transaction.atomic():
        lock = MonthLock.objects.create(year=year, month=month, locked_by=user, snapshot=rows,
                                        version=(prev.version + 1) if prev else 1)
        AuditLog.objects.create(actor=user, action="month_lock", detail={"year": year, "month": month, "version": lock.version})
    return lock


def reopen_month(year: int, month: int, user, reason: str) -> MonthLock:
    lock = active_lock(year, month)
    if not lock:
        raise ValueError("الشهر مش مقفول")
    if not reason.strip():
        raise ValueError("لازم سبب لفتح الشهر")
    lock.reopened_at = timezone.now()
    lock.reopen_reason = reason[:200]
    lock.save(update_fields=["reopened_at", "reopen_reason"])
    AuditLog.objects.create(actor=user, action="month_reopen", detail={"year": year, "month": month, "reason": reason[:200]})
    return lock
