import re
import secrets
import tempfile
from datetime import date, datetime, timedelta, timezone as dt_tz
from functools import wraps
from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import engine, exporter, importer, services
from .forms import EmployeeForm, LeaveForm, LinkForm, ManualPunchForm, PolicyForm, ShiftForm
from .models import (CAIRO, AuditLog, Correction, DailyResult, Device, DeviceUser, Employee, PolicyVersion,
                     RawPunch, Shift, ShiftTemplate)

IMPORT_DIR = Path(tempfile.gettempdir()) / "cafe-imports"
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")
DAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]  # indexed by weekday()
MONTHS_AR = ["", "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def supervisor(view):
    @wraps(view)
    @login_required
    def inner(request, *a, **kw):
        if not request.user.is_staff:
            raise PermissionDenied
        return view(request, *a, **kw)
    return inner


def admin_only(view):
    @wraps(view)
    @login_required
    def inner(request, *a, **kw):
        if not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *a, **kw)
    return inner


def parse_date(s, default=None):
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        return default


def parse_month(request):
    today = timezone.localdate()
    try:
        y, m = (int(x) for x in request.GET.get("m", "").split("-"))
        date(y, m, 1)
        return y, m
    except ValueError:
        return today.year, today.month


def default_device():
    return Device.objects.first() or Device.objects.create(serial="FILE-1", name="جهاز البصمة", method="file")


def week_start(d: date) -> date:
    return d - timedelta(days=(d.weekday() - 5) % 7)  # weeks run Saturday to Friday


# ---------------------------------------------------------------- S02 live
def live_status(shift, result, now):
    start, end = shift.start_at, shift.end_at
    if result is None:
        if now < start:
            return "upcoming"
        return "not_arrived" if now < start + timedelta(minutes=30) else "probable_absence"
    if result.excused:
        return "excused"
    s = result.status
    if s == engine.PENDING_DATA:
        if now < start:
            return "upcoming"
        return "not_arrived" if now < start + timedelta(minutes=30) else "pending_data"
    if s == engine.ABSENT:
        if now < start:
            return "upcoming"
        return "probable_absence" if now < end else "absent"
    if s in (engine.OK, engine.LATE):
        if result.out_at:
            return "left"
        return "late" if s == engine.LATE else "present"
    if s == engine.INCOMPLETE:
        if result.in_at and now < end:
            return "late" if result.late_min else "present"
        return "incomplete"
    return s


@supervisor
def live(request):
    now = timezone.now()
    today = timezone.localdate()
    shifts = list(Shift.objects.select_related("employee", "result").filter(status=Shift.PUBLISHED, work_date=today))
    shifts += list(Shift.objects.select_related("employee", "result").filter(
        status=Shift.PUBLISHED, work_date=today - timedelta(days=1), end_at__gt=now))
    shifts.sort(key=lambda s: s.start_at)
    rows = []
    for s in shifts:
        res = getattr(s, "result", None)
        rows.append({"shift": s, "result": res, "key": live_status(s, res, now)})
    counts = {
        "present": sum(1 for r in rows if r["key"] in ("present", "late")),
        "late": sum(1 for r in rows if r["result"] and r["result"].late_min),
        "missing": sum(1 for r in rows if r["key"] in ("not_arrived", "probable_absence")),
    }
    dev = Device.objects.order_by("last_sync_at").last()
    stale = False
    if dev:
        active = any(s.start_at <= now <= s.end_at for s in shifts)
        stale = active and (not dev.last_sync_at or now - dev.last_sync_at > timedelta(minutes=30))
    return render(request, "attendance/live.html", {
        "nav": "live", "rows": rows, "counts": counts, "device": dev, "stale": stale, "today": today,
        "announce": f"{counts['present']} موجودين، {counts['missing']} لم يصلوا",
    })


# ---------------------------------------------------------------- S03/S04 schedule
@supervisor
def schedule(request):
    start = week_start(parse_date(request.GET.get("w"), timezone.localdate()))
    days = [start + timedelta(days=i) for i in range(7)]
    emps = list(Employee.objects.filter(active=True))
    shifts = Shift.objects.filter(work_date__range=(days[0], days[-1])).select_related("employee")
    cells: dict = {}
    cover = {d: 0 for d in days}
    for s in shifts:
        cells.setdefault((s.employee_id, s.work_date), []).append(s)
        cover[s.work_date] += 1
    grid = []
    for e in emps:
        mins = sum((s.end_at - s.start_at).total_seconds() / 60 - s.break_min for d in days for s in cells.get((e.pk, d), []))
        grid.append({"emp": e, "hours": round(mins / 60, 1), "over": mins / 60 > e.weekly_hours,
                     "cells": [{"day": d, "shifts": cells.get((e.pk, d), [])} for d in days]})
    return render(request, "attendance/schedule.html", {
        "nav": "schedule", "days": [{"d": d, "name": DAYS_AR[d.weekday()], "cover": cover[d]} for d in days],
        "grid": grid, "start": start, "prev": start - timedelta(days=7), "next": start + timedelta(days=7),
        "drafts": sum(1 for s in shifts if s.status == Shift.DRAFT), "total": len(shifts),
        "locked": services.is_locked(start) or services.is_locked(days[-1]),
    })


def _plan(d):
    base = d["work_date"]
    if d["repeat"] == "day":
        return [base]
    end_of_week = week_start(base) + timedelta(days=6)
    return [base + timedelta(days=i) for i in range((end_of_week - base).days + 1)]


@supervisor
def shift_edit(request, pk=None):
    shift = get_object_or_404(Shift, pk=pk) if pk else None
    if shift and services.is_locked(shift.work_date):
        messages.error(request, "الشهر مقفول. الشيفت ده للقراءة فقط.")
        return redirect("schedule")
    form = ShiftForm(request.POST or None, initial=_initial(request, shift))
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        problems = []
        for day in _plan(d):
            if services.is_locked(day):
                problems.append(f"{day:%Y-%m-%d}: الشهر مقفول")
                continue
            p = services.shift_problems(d["employee"], day, d["start"], d["end"], d["break_min"],
                                        exclude_pk=shift.pk if shift and not d["copy"] else None)
            if p:
                problems.append(f"{day:%Y-%m-%d}: " + "، ".join(p))
        if problems:
            for p in problems:
                form.add_error(None, p)
        else:
            saved = []
            with transaction.atomic():
                for i, day in enumerate(_plan(d)):
                    s = services.make_shift(d["employee"], day, d["start"], d["end"], d["break_min"],
                                            d["template"].name if d["template"] else "")
                    if shift and not d["copy"] and i == 0:
                        s.pk, s.status = shift.pk, shift.status
                    elif shift and shift.status == Shift.PUBLISHED:
                        s.status = Shift.PUBLISHED
                    s.save()
                    saved.append(s)
                AuditLog.objects.create(actor=request.user, action="shift_save", detail={"employee": d["employee"].pk, "days": len(saved)})
            for s in saved:
                if s.status == Shift.PUBLISHED:
                    services.recompute_shift(s)
            messages.success(request, f"اتحفظ {len(saved)} شيفت")
            return redirect(f"/schedule/?w={week_start(saved[0].work_date)}")
    return render(request, "attendance/shift_form.html", {"nav": "schedule", "form": form, "shift": shift, "templates": ShiftTemplate.objects.all()})


def _initial(request, shift):
    if shift:
        a, b = shift.start_at.astimezone(CAIRO), shift.end_at.astimezone(CAIRO)
        return {"employee": shift.employee, "work_date": shift.work_date, "start": a.time(), "end": b.time(), "break_min": shift.break_min}
    return {"employee": request.GET.get("employee"), "work_date": parse_date(request.GET.get("date"), timezone.localdate())}


@supervisor
@require_POST
def shift_delete(request, pk):
    shift = get_object_or_404(Shift, pk=pk)
    if services.is_locked(shift.work_date):
        raise PermissionDenied
    if shift.status == Shift.PUBLISHED:
        reason = request.POST.get("reason", "").strip()
        if len(reason) < 3:
            messages.error(request, "حذف شيفت منشور محتاج سبب.")
            return redirect("shift_edit", pk=pk)
        AuditLog.objects.create(actor=request.user, action="shift_delete", detail={"shift": pk, "reason": reason})
    if shift.corrections.exists():
        messages.error(request, "الشيفت عليه قرارات مسجلة ومينفعش يتحذف.")
        return redirect("shift_edit", pk=pk)
    wk = week_start(shift.work_date)
    shift.delete()
    messages.success(request, "اتحذف الشيفت")
    return redirect(f"/schedule/?w={wk}")


@supervisor
@require_POST
def publish_week(request):
    start = week_start(parse_date(request.POST.get("w"), timezone.localdate()))
    end = start + timedelta(days=6)
    if services.is_locked(start) or services.is_locked(end):
        raise PermissionDenied
    qs = Shift.objects.filter(work_date__range=(start, end), status=Shift.DRAFT)
    ids = list(qs.values_list("pk", flat=True))
    qs.update(status=Shift.PUBLISHED)
    for s in Shift.objects.filter(pk__in=ids).select_related("employee"):
        services.recompute_shift(s)
    AuditLog.objects.create(actor=request.user, action="publish_week", detail={"week": str(start), "shifts": len(ids)})
    messages.success(request, f"اتنشر الجدول ({len(ids)} شيفت)")
    return redirect(f"/schedule/?w={start}")


@supervisor
@require_POST
def copy_week(request):
    start = week_start(parse_date(request.POST.get("w"), timezone.localdate()))
    prev = start - timedelta(days=7)
    if Shift.objects.filter(work_date__range=(start, start + timedelta(days=6))).exists():
        messages.error(request, "الأسبوع ده فيه شيفتات بالفعل. امسحها الأول أو ضيف يدوي.")
        return redirect(f"/schedule/?w={start}")
    made = skipped = 0
    for s in Shift.objects.filter(work_date__range=(prev, prev + timedelta(days=6))).select_related("employee"):
        a, b = s.start_at.astimezone(CAIRO), s.end_at.astimezone(CAIRO)
        day = s.work_date + timedelta(days=7)
        if services.is_locked(day) or services.shift_problems(s.employee, day, a.time(), b.time(), s.break_min):
            skipped += 1
            continue
        services.make_shift(s.employee, day, a.time(), b.time(), s.break_min, s.label).save()
        made += 1
    messages.success(request, f"اتنسخ {made} شيفت" + (f" وتخطينا {skipped} بسبب تعارض" if skipped else ""))
    return redirect(f"/schedule/?w={start}")


# ---------------------------------------------------------------- S05 employees
@supervisor
def employees(request):
    links = {}
    for l in DeviceUser.objects.filter(end_date__isnull=True):
        links.setdefault(l.employee_id, []).append(l)
    rows = [{"emp": e, "links": links.get(e.pk, [])} for e in Employee.objects.filter(active=True)]
    linked = set(DeviceUser.objects.filter(end_date__isnull=True).values_list("device_id", "user_id"))
    unlinked = {}
    for did, uid, at in RawPunch.objects.values_list("device_id", "user_id", "occurred_at").order_by("occurred_at"):
        if (did, uid) not in linked:
            e = unlinked.setdefault((did, uid), {"user_id": uid, "n": 0, "last": at})
            e["n"] += 1
            e["last"] = at
    return render(request, "attendance/employees.html", {
        "nav": "employees", "rows": rows, "unlinked": sorted(unlinked.values(), key=lambda x: -x["n"]),
        "link_form": LinkForm(), "no_id": sum(1 for r in rows if not r["links"]),
    })


@supervisor
def employee_add(request):
    form = EmployeeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "اتضاف الموظف")
        return redirect("employees")
    return render(request, "attendance/simple_form.html", {"nav": "employees", "form": form, "title": "موظف جديد", "cta": "حفظ الموظف", "back": "employees"})


@supervisor
@require_POST
def link_device(request):
    form = LinkForm(request.POST)
    if not form.is_valid():
        messages.error(request, "راجع بيانات الربط: " + "؛ ".join(str(e) for errs in form.errors.values() for e in errs))
        return redirect("employees")
    dev = default_device()
    emp, uid = form.cleaned_data["employee"], form.cleaned_data["user_id"]
    owner = DeviceUser.objects.filter(device=dev, user_id=uid, end_date__isnull=True).select_related("employee").first()
    if owner:
        messages.error(request, f"الرقم {uid} مربوط بالفعل بـ {owner.employee.name}.")
        return redirect("employees")
    if DeviceUser.objects.filter(device=dev, user_id=uid, end_date__gte=timezone.localdate() - timedelta(days=90)).exclude(employee=emp).exists():
        messages.error(request, f"الرقم {uid} اتحرر من أقل من 90 يوم ومينفعش يتعاد استخدامه دلوقتي.")
        return redirect("employees")
    DeviceUser.objects.create(device=dev, user_id=uid, employee=emp, start_date=date(2000, 1, 1))
    AuditLog.objects.create(actor=request.user, action="link_device_user", detail={"employee": emp.pk, "user_id": uid})
    today = timezone.localdate()
    stats = services.recompute_range(today - timedelta(days=62), today + timedelta(days=1))
    messages.success(request, f"اتربط الرقم {uid} بـ {emp.name} واتحسب {stats['recomputed']} يوم بأثر رجعي")
    return redirect("employees")


# ---------------------------------------------------------------- S06/S07 punches + import
@supervisor
def punches(request):
    day = parse_date(request.GET.get("d"), timezone.localdate())
    lo = datetime(day.year, day.month, day.day, tzinfo=CAIRO).astimezone(dt_tz.utc)
    qs = list(RawPunch.objects.filter(occurred_at__gte=lo, occurred_at__lt=lo + timedelta(days=1)).order_by("occurred_at"))
    names = {(l.device_id, l.user_id): l.employee.name for l in DeviceUser.objects.select_related("employee")}
    only = request.GET.get("f") == "unlinked"
    rows = [{"p": p, "name": names.get((p.device_id, p.user_id))} for p in qs if not (only and names.get((p.device_id, p.user_id)))]
    return render(request, "attendance/punches.html", {
        "nav": "punches", "rows": rows, "day": day, "only": only, "device": Device.objects.order_by("last_sync_at").last(),
        "total_unlinked": sum(1 for p in qs if (p.device_id, p.user_id) not in names),
        "prev": day - timedelta(days=1), "next": day + timedelta(days=1),
    })


@supervisor
def import_upload(request):
    dev = default_device()
    ctx = {"nav": "punches", "device": dev}
    if request.method == "POST":
        f = request.FILES.get("file")
        if not f:
            ctx["error"] = "اختار ملف الأول"
            return render(request, "attendance/import.html", ctx)
        raw = f.read(importer.MAX_BYTES + 1)
        pv = importer.preview(dev, raw)
        ctx["pv"] = pv
        if pv.ok:
            IMPORT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            token = secrets.token_hex(16)
            (IMPORT_DIR / token).write_bytes(raw)
            ctx.update(token=token, unlinked_sorted=sorted(pv.unlinked.items()),
                       through=pv.last.astimezone(CAIRO).strftime("%Y-%m-%dT%H:%M"))
    return render(request, "attendance/import.html", ctx)


@supervisor
@require_POST
def import_confirm(request):
    token = request.POST.get("token", "")
    if not TOKEN_RE.match(token) or not (IMPORT_DIR / token).exists():
        raise Http404
    raw = (IMPORT_DIR / token).read_bytes()
    dev = default_device()
    pv = importer.preview(dev, raw)
    if not pv.ok:
        messages.error(request, "الملف مبقاش صالح. ارفعه تاني.")
        return redirect("import")
    through = None
    try:
        through = datetime.strptime(request.POST.get("through", ""), "%Y-%m-%dT%H:%M").replace(tzinfo=CAIRO).astimezone(dt_tz.utc)
    except ValueError:
        pass
    stats = importer.commit(dev, pv, request.user, through)
    (IMPORT_DIR / token).unlink(missing_ok=True)
    msg = f"اتحفظ {stats['new']} بصمة جديدة ({stats['duplicates']} مكررة اتتجاهلت)"
    if stats["unlinked"]:
        msg += f" — {stats['unlinked']} رقم غير مربوط"
    if stats.get("held_locked"):
        msg += f" — {stats['held_locked']} يوم في شهر مقفول لم يتحسب"
    messages.success(request, msg)
    return redirect("punches")


# ---------------------------------------------------------------- S08 review
@supervisor
def review(request):
    today = timezone.localdate()
    items = services.open_exceptions(today - timedelta(days=35), today)
    return render(request, "attendance/review.html", {
        "nav": "review",
        "items": [{"r": r, "kind": k, "mp": ManualPunchForm(prefix=f"m{r.shift_id}"), "lv": LeaveForm(prefix=f"l{r.shift_id}")} for r, k in items],
    })


def _record(request, shift, kind, reason="", at=None, leave_type=""):
    if services.is_locked(shift.work_date):
        raise PermissionDenied
    # nobody decides their own overtime, corrections or leave
    if kind != Correction.REVOKE and shift.employee.user_id and shift.employee.user_id == request.user.pk:
        raise PermissionDenied
    c = Correction.objects.create(shift=shift, kind=kind, reason=reason or "—", at=at, leave_type=leave_type, decided_by=request.user)
    services.recompute_shift(shift)
    AuditLog.objects.create(actor=request.user, action=f"decision_{kind}", detail={"shift": shift.pk, "reason": reason})
    return c


@supervisor
@require_POST
def decide(request, pk):
    shift = get_object_or_404(Shift.objects.select_related("employee"), pk=pk)
    action = request.POST.get("action")
    if action in ("ot_approve", "ot_reject", "confirm", "confirm_absent"):
        kind = Correction.CONFIRM if action == "confirm_absent" else action
        c = _record(request, shift, kind, request.POST.get("reason", ""))
        text = {"ot_approve": "اتعتمد الأوفرتايم", "ot_reject": "اترفض الأوفرتايم", "confirm": "اتأكد اليوم زي ما هو",
                "confirm_absent": "اتأكد الغياب"}[action]
    elif action in ("manual_in", "manual_out"):
        form = ManualPunchForm(request.POST, prefix=f"m{pk}")
        if not form.is_valid():
            messages.error(request, "راجع الوقت والسبب (السبب إلزامي، 3 حروف على الأقل).")
            return redirect("review")
        at = datetime.combine(shift.work_date, form.cleaned_data["time"], tzinfo=CAIRO).astimezone(dt_tz.utc)
        if at < shift.start_at - timedelta(hours=3):  # a night shift's small-hours time belongs to the next day
            at = datetime.combine(shift.work_date + timedelta(days=1), form.cleaned_data["time"], tzinfo=CAIRO).astimezone(dt_tz.utc)
        c = _record(request, shift, action, form.cleaned_data["reason"], at=at)
        text = "اتضاف الخروج اليدوي" if action == "manual_out" else "اتضاف الدخول اليدوي"
    elif action == "excuse":
        form = LeaveForm(request.POST, prefix=f"l{pk}")
        if not form.is_valid():
            messages.error(request, "اختار نوع الإجازة واكتب السبب.")
            return redirect("review")
        c = _record(request, shift, Correction.EXCUSE, form.cleaned_data["reason"], leave_type=form.cleaned_data["leave_type"])
        text = "اتسجلت الإجازة"
    else:
        raise Http404
    messages.success(request, f"{text} — {shift.employee.name}", extra_tags=f"undo:{c.pk}")
    return redirect("review")


@supervisor
@require_POST
def undo(request, pk):
    c = get_object_or_404(Correction.objects.select_related("shift__employee"), pk=pk)
    _record(request, c.shift, Correction.REVOKE, "تراجع عن القرار الأخير")
    messages.info(request, "اتلغى القرار")
    return redirect("review")


# ---------------------------------------------------------------- S09 card
@supervisor
def card(request, pk):
    emp = get_object_or_404(Employee, pk=pk)
    y, m = parse_month(request)
    first, last = exporter.month_bounds(y, m)
    results = list(DailyResult.objects.select_related("shift").filter(shift__employee=emp, shift__work_date__range=(first, last)).order_by("shift__start_at"))
    tot = {"regular": sum(r.payable_regular_min for r in results), "ot": sum(r.ot_approved_min for r in results),
           "late_n": sum(1 for r in results if r.late_min), "late_min": sum(r.late_min for r in results),
           "absent": sum(1 for r in results if r.status == engine.ABSENT and not r.excused)}
    return render(request, "attendance/card.html", {"nav": "employees", "emp": emp, "results": results, "tot": tot, "y": y, "m": m,
                                                    "mname": MONTHS_AR[m], "locked": services.active_lock(y, m) is not None})


# ---------------------------------------------------------------- S11 reports + lock
@supervisor
def report(request):
    y, m = parse_month(request)
    summary, _ = exporter.collect(y, m)
    first, last = exporter.month_bounds(y, m)
    open_n = len([i for i in services.open_exceptions(first, last) if i[1] != "absent"])
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return render(request, "attendance/report.html", {
        "nav": "report", "rows": [{"s": s, "total": s["regular"] + s["ot"]} for s in summary], "y": y, "m": m, "mname": MONTHS_AR[m],
        "lock": services.active_lock(y, m), "open_n": open_n, "prev": f"{py}-{pm:02d}", "next": f"{ny}-{nm:02d}", "ym": f"{y}-{m:02d}",
    })


@supervisor
def export_xlsx(request):
    y, m = parse_month(request)
    state = "locked" if services.active_lock(y, m) else "preliminary"
    resp = HttpResponse(exporter.workbook_bytes(y, m), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="attendance-{y}-{m:02d}-{state}.xlsx"'
    AuditLog.objects.create(actor=request.user, action="export_xlsx", detail={"year": y, "month": m, "state": state})
    return resp


@supervisor
def export_csv(request):
    y, m = parse_month(request)
    resp = HttpResponse(exporter.csv_bytes(y, m), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="attendance-{y}-{m:02d}.csv"'
    return resp


@admin_only
def lock_view(request):
    y, m = parse_month(request)
    first, last = exporter.month_bounds(y, m)
    open_n = len([i for i in services.open_exceptions(first, last) if i[1] != "absent"])
    if request.method == "POST":
        try:
            lock = services.lock_month(y, m, request.user, exporter.snapshot_rows(y, m))
            messages.success(request, f"اتقفل شهر {MONTHS_AR[m]} {y} (إصدار {lock.version})")
            return redirect(f"/reports/?m={y}-{m:02d}")
        except (ValueError, services.MonthLocked) as e:
            messages.error(request, str(e))
    return render(request, "attendance/lock.html", {"nav": "report", "y": y, "m": m, "mname": MONTHS_AR[m], "open_n": open_n, "ym": f"{y}-{m:02d}"})


@admin_only
@require_POST
def reopen_view(request):
    y, m = parse_month(request)
    try:
        services.reopen_month(y, m, request.user, request.POST.get("reason", ""))
        messages.success(request, "اتفتح الشهر. أي تصدير جديد هيبقى إصدار جديد.")
    except ValueError as e:
        messages.error(request, str(e))
    return redirect(f"/reports/?m={y}-{m:02d}")


# ---------------------------------------------------------------- S12 settings
@admin_only
def settings_view(request):
    cur = PolicyVersion.objects.first()
    initial = {"effective_from": timezone.localdate()}
    if cur:
        initial.update({k: getattr(cur, k) for k in ("late_grace_min", "early_grace_min", "ot_threshold_min", "ot_round_min", "merge_window_min", "grace_forgives_payable")})
    form = PolicyForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        pv = form.save()
        AuditLog.objects.create(actor=request.user, action="policy_version", detail={"id": pv.pk, "from": str(pv.effective_from)})
        stats = services.recompute_range(pv.effective_from, timezone.localdate() + timedelta(days=1))
        messages.success(request, f"اتحفظت السياسة كإصدار جديد واتعاد حساب {stats['recomputed']} يوم" +
                         (f" ({stats['held_locked']} في شهور مقفولة لم يتغير)" if stats["held_locked"] else ""))
        return redirect("settings")
    return render(request, "attendance/settings.html", {"nav": "settings", "form": form, "versions": PolicyVersion.objects.all()[:8]})
