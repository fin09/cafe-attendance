"""Monthly accountant sheet. Fixed columns, numeric cells, RTL, 3 sheets.

Time, not money: regular and approved overtime are separate columns that sum
to the payable total. Pending overtime is shown but never added.
"""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import engine, services
from .models import CAIRO, Correction, DailyResult, Employee

BRANCH = "فرع مدينة نصر"
SUMMARY_COLS = [
    "كود الموظف", "الاسم", "الوظيفة", "أيام حضور", "ساعات عادية", "ساعات عادية (س:د)", "أوفرتايم معتمد",
    "إجمالي قابل للصرف", "أوفرتايم بانتظار الاعتماد", "دقائق تأخير", "مرات تأخير", "مرات خروج مبكر",
    "غياب", "إجازة مدفوعة", "إجازة غير مدفوعة", "أيام بيانات ناقصة",
]
DAILY_COLS = ["كود الموظف", "الاسم", "التاريخ", "الشيفت", "دخول فعلي", "خروج فعلي", "ساعات حضور فعلية",
              "ساعات عادية", "تأخير (د)", "خروج مبكر (د)", "أوفرتايم محسوب (د)", "أوفرتايم معتمد (د)", "الحالة", "ملحوظة"]
CORR_COLS = ["التاريخ", "الموظف", "القرار", "السبب", "بواسطة", "وقت القرار"]

STATUS_AR = {engine.OK: "حضر", engine.LATE: "متأخر", engine.ABSENT: "غياب", engine.INCOMPLETE: "ناقص",
             engine.PENDING_DATA: "بيانات ناقصة"}


def safe(v):
    """Neutralise spreadsheet formula injection in text cells."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def month_bounds(year: int, month: int):
    first = date(year, month, 1)
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return first, last


def collect(year: int, month: int):
    first, last = month_bounds(year, month)
    results = (DailyResult.objects.select_related("shift__employee")
               .filter(shift__work_date__range=(first, last), shift__status="published")
               .order_by("shift__employee__name", "shift__start_at"))
    by_emp: dict[int, dict] = {}
    daily = []
    for r in results:
        e = r.shift.employee
        row = by_emp.setdefault(e.pk, dict(code=e.code, name=e.name, role=e.role, days=0, regular=0, ot=0, ot_pending=0,
                                          late_min=0, late_n=0, early_n=0, absent=0, paid=0, unpaid=0, incomplete=0))
        if r.status in (engine.OK, engine.LATE) or (r.status == engine.INCOMPLETE and r.corrected):
            row["days"] += 1
        if r.status == engine.ABSENT or (r.status == engine.PENDING_DATA and not r.excused):
            pass
        if r.excused:
            row["paid" if r.excused in ("paid", "sick") else "unpaid"] += 1
        elif r.status == engine.ABSENT:
            row["absent"] += 1
        if r.status in (engine.INCOMPLETE, engine.PENDING_DATA) and not r.corrected and not r.excused \
                and r.shift.end_at <= timezone.now():  # shifts that haven't finished aren't "missing data"
            row["incomplete"] += 1
        row["regular"] += r.payable_regular_min
        row["ot"] += r.ot_approved_min
        row["ot_pending"] += r.ot_calc_min if (r.ot_calc_min and not r.ot_decided) else 0
        row["late_min"] += r.late_min
        row["late_n"] += 1 if r.late_min else 0
        row["early_n"] += 1 if r.early_leave_min else 0
        daily.append((e, r))
    summary = list(by_emp.values())
    return summary, daily


def summary_rows(summary):
    out = []
    for s in summary:
        total = s["regular"] + s["ot"]
        out.append([s["code"], s["name"], s["role"], s["days"], engine.to_decimal_hours(s["regular"]),
                    engine.fmt_hm(s["regular"]), engine.to_decimal_hours(s["ot"]), engine.to_decimal_hours(total),
                    engine.to_decimal_hours(s["ot_pending"]), s["late_min"], s["late_n"], s["early_n"],
                    s["absent"], s["paid"], s["unpaid"], s["incomplete"]])
    return out


def _local(dt):
    return dt.astimezone(CAIRO).strftime("%H:%M") if dt else ""


def build_workbook(year: int, month: int) -> Workbook:
    summary, daily = collect(year, month)
    lock = services.active_lock(year, month)
    open_n = len([i for i in services.open_exceptions(*month_bounds(year, month)) if i[1] != "absent"])
    state = "مقفول" if lock else "مبدئي"
    policy_v = ""
    if daily and daily[0][1].policy_version_id:
        policy_v = f"سياسة سارية من {daily[0][1].policy_version.effective_from:%Y-%m-%d}"

    wb = Workbook()

    def header(ws, title):
        ws.sheet_view.rightToLeft = True
        ws["A1"] = f"{BRANCH} — {title}"
        ws["A1"].font = Font(bold=True, size=13)
        ws["A2"] = f"الفترة: {year}-{month:02d}    حالة الشهر: {state}" + (f" (إصدار {lock.version})" if lock else f" — {open_n} بند مفتوح" if open_n else "")
        ws["A3"] = f"تاريخ التصدير: {timezone.localtime():%Y-%m-%d %H:%M}    {policy_v}    محرك {engine.ENGINE_VERSION}"
        if not lock:
            ws["A2"].fill = PatternFill("solid", fgColor="FFF3C4")

    def table(ws, cols, rows, widths=None):
        r0 = 5
        for i, c in enumerate(cols, 1):
            cell = ws.cell(row=r0, column=i, value=c)
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="E5E7EB")
            cell.alignment = Alignment(horizontal="center", wrap_text=True)
            ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, 14)
        for r, row in enumerate(rows, r0 + 1):
            for c, v in enumerate(row, 1):
                ws.cell(row=r, column=c, value=safe(v))
        ws.freeze_panes = ws.cell(row=r0 + 1, column=3)

    ws1 = wb.active
    ws1.title = "ملخص الشهر"
    header(ws1, "ملخص الشهر")
    table(ws1, SUMMARY_COLS, summary_rows(summary), {2: 22, 3: 14})

    ws2 = wb.create_sheet("تفاصيل الأيام")
    header(ws2, "تفاصيل الأيام")
    rows = []
    for e, r in daily:
        notes = []
        if r.corrected:
            notes.append("تصحيح يدوي")
        if r.excused:
            notes.append({"paid": "إجازة مدفوعة", "unpaid": "إجازة غير مدفوعة", "sick": "إجازة مرضي"}.get(r.excused, "إجازة"))
        if r.flags:
            notes.append(r.flags.replace("_", " "))
        rows.append([e.code, e.name, r.shift.work_date, f"{_local(r.shift.start_at)}–{_local(r.shift.end_at)}",
                     _local(r.in_at), _local(r.out_at), engine.to_decimal_hours(r.worked_min),
                     engine.to_decimal_hours(r.payable_regular_min), r.late_min, r.early_leave_min, r.ot_calc_min,
                     r.ot_approved_min, STATUS_AR.get(r.status, r.status), "، ".join(notes)])
    table(ws2, DAILY_COLS, rows, {2: 22, 4: 14, 14: 28})
    for row in ws2.iter_rows(min_row=6, min_col=3, max_col=3):
        for c in row:
            c.number_format = "yyyy-mm-dd"

    ws3 = wb.create_sheet("الاستثناءات والتصحيحات")
    header(ws3, "الاستثناءات والتصحيحات")
    first, last = month_bounds(year, month)
    corr = (Correction.objects.select_related("shift__employee", "decided_by")
            .filter(shift__work_date__range=(first, last)).order_by("shift__work_date", "decided_at"))
    table(ws3, CORR_COLS, [[c.shift.work_date, c.shift.employee.name, c.get_kind_display(), c.reason,
                            c.decided_by.get_username(), timezone.localtime(c.decided_at).strftime("%Y-%m-%d %H:%M")]
                           for c in corr], {2: 22, 3: 18, 4: 36, 6: 18})
    for row in ws3.iter_rows(min_row=6, min_col=1, max_col=1):
        for c in row:
            c.number_format = "yyyy-mm-dd"
    return wb


def workbook_bytes(year: int, month: int) -> bytes:
    buf = io.BytesIO()
    build_workbook(year, month).save(buf)
    return buf.getvalue()


def csv_bytes(year: int, month: int) -> bytes:
    """UTF-8 with BOM so Excel on Windows shows Arabic correctly."""
    summary, _ = collect(year, month)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(SUMMARY_COLS)
    for row in summary_rows(summary):
        w.writerow([safe(v) for v in row])
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def snapshot_rows(year: int, month: int) -> list[dict]:
    summary, _ = collect(year, month)
    return [dict(zip(SUMMARY_COLS, r)) for r in summary_rows(summary)]
