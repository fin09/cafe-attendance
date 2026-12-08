import io
from datetime import date, datetime, time, timedelta, timezone as tz

from django.contrib.auth import get_user_model
from django.test import TestCase
from openpyxl import load_workbook

from attendance import exporter, importer, services
from attendance.models import (CAIRO, Correction, DailyResult, Device, DeviceUser, Employee, ImmutableError,
                               PolicyVersion, RawPunch, Shift)

D = date(2025, 11, 15)  # a past Saturday


def make_world():
    emp = Employee.objects.create(code="EMP-017", name="أحمد سامي", role="باريستا")
    dev = Device.objects.create(serial="SN1", name="المدخل")
    DeviceUser.objects.create(device=dev, user_id=17, employee=emp, start_date=date(2025, 1, 1))
    PolicyVersion.objects.create(effective_from=date(2025, 1, 1))
    s = services.make_shift(emp, D, time(9), time(17), 30, "صباحي", Shift.PUBLISHED)
    s.save()
    return emp, dev, s


def csv_bytes(*lines, header="User ID,Time"):
    return ("\n".join([header, *lines])).encode("utf-8")


class ImportAndCompute(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("sup", password="x", is_staff=True)
        self.emp, self.dev, self.shift = make_world()

    def run_import(self, raw, through=None):
        pv = importer.preview(self.dev, raw)
        self.assertTrue(pv.ok, pv.errors)
        return pv, importer.commit(self.dev, pv, self.user, through)

    def test_worked_example_end_to_end(self):
        pv, stats = self.run_import(csv_bytes("17,2025-11-15 09:24:03", "17,2025-11-15 17:52:10"))
        r = DailyResult.objects.get(shift=self.shift)
        self.assertEqual((r.late_min, r.ot_calc_min, r.worked_min, r.payable_regular_min), (24, 45, 478, 426))
        self.assertEqual(r.status, "late")
        self.assertFalse(r.ot_decided)  # pending approval, not paid yet

    def test_reimport_creates_no_duplicates(self):
        raw = csv_bytes("17,2025-11-15 09:00", "17,2025-11-15 17:00")
        self.run_import(raw)
        pv = importer.preview(self.dev, raw)
        self.assertEqual((pv.new, pv.duplicates), (0, 2))
        self.assertEqual(RawPunch.objects.count(), 2)

    def test_second_vs_minute_precision_is_one_row(self):
        self.run_import(csv_bytes("17,2025-11-15 09:00:12", "17,2025-11-15 17:00:00"))
        pv = importer.preview(self.dev, csv_bytes("17,2025-11-15 09:00"))
        self.assertEqual(pv.duplicates, 1)

    def test_unlinked_id_queued_then_linked_retroactively(self):
        raw = csv_bytes("31,2025-11-15 09:00", "31,2025-11-15 17:00")
        pv, _ = self.run_import(raw)
        self.assertEqual(pv.unlinked, {31: 2})
        emp2 = Employee.objects.create(code="EMP-031", name="عمر فؤاد")
        s2 = services.make_shift(emp2, D, time(9), time(17), 30, "صباحي", Shift.PUBLISHED); s2.save()
        DeviceUser.objects.create(device=self.dev, user_id=31, employee=emp2, start_date=date(2025, 1, 1))
        services.recompute_shift(s2)
        self.assertEqual(DailyResult.objects.get(shift=s2).payable_regular_min, 450)

    def test_bad_file_rejected_whole(self):
        pv = importer.preview(self.dev, csv_bytes("17,2025-11-15 09:00", "x,not a time"))
        self.assertFalse(pv.ok)
        self.assertEqual(RawPunch.objects.count(), 0)

    def test_future_punch_rejected(self):
        pv = importer.preview(self.dev, csv_bytes("17,2999-01-01 09:00"))
        self.assertFalse(pv.ok)

    def test_dst_gap_time_rejected(self):
        # Egypt: 2025-04-25 00:00-00:59 does not exist
        pv = importer.preview(self.dev, csv_bytes("17,2025-04-25 00:30"))
        self.assertFalse(pv.ok)

    def test_raw_punches_are_immutable(self):
        self.run_import(csv_bytes("17,2025-11-15 09:00"))
        p = RawPunch.objects.first()
        with self.assertRaises(ImmutableError):
            p.delete()
        p.user_id = 99
        with self.assertRaises(ImmutableError):
            p.save()

    def test_offline_device_gives_pending_not_absent(self):
        self.run_import(csv_bytes("17,2025-11-14 09:00"))  # data only through the day before
        services.recompute_shift(self.shift)
        self.assertEqual(DailyResult.objects.get(shift=self.shift).status, "pending_data")
        self.run_import(csv_bytes("17,2025-11-16 10:00"))  # later data arrives, no punch on the 15th
        self.assertEqual(DailyResult.objects.get(shift=self.shift).status, "absent")

    def test_manual_exit_and_ot_approval_recompute(self):
        self.run_import(csv_bytes("17,2025-11-15 09:00", "17,2025-11-15 18:00", "17,2025-11-16 10:00"))
        Correction.objects.create(shift=self.shift, kind="ot_approve", reason="طلب المدير", decided_by=self.user)
        services.recompute_shift(self.shift)
        r = DailyResult.objects.get(shift=self.shift)
        self.assertEqual((r.ot_calc_min, r.ot_approved_min, r.ot_decided), (60, 60, True))

    def test_locked_month_refuses_recompute(self):
        self.run_import(csv_bytes("17,2025-11-15 09:00", "17,2025-11-15 17:00", "17,2025-12-01 09:00"))
        rows = exporter.snapshot_rows(2025, 11)
        services.lock_month(2025, 11, self.user, rows)
        with self.assertRaises(services.MonthLocked):
            services.recompute_shift(self.shift)
        services.reopen_month(2025, 11, self.user, "تصحيح بصمة")
        services.recompute_shift(self.shift)

    def test_lock_blocked_by_open_exception(self):
        self.run_import(csv_bytes("17,2025-11-15 09:00", "17,2025-11-15 18:00", "17,2025-12-01 09:00"))
        with self.assertRaises(ValueError):
            services.lock_month(2025, 11, self.user, [])


class Export(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("acc", password="x", is_staff=True)
        self.emp, self.dev, self.shift = make_world()
        pv = importer.preview(self.dev, csv_bytes("17,2025-11-15 09:24", "17,2025-11-15 17:52", "17,2025-11-16 10:00"))
        importer.commit(self.dev, pv, self.user)
        Correction.objects.create(shift=self.shift, kind="ot_approve", reason="ok", decided_by=self.user)
        services.recompute_shift(self.shift)

    def test_sheet_totals_match_results_and_ot_is_separate(self):
        wb = load_workbook(io.BytesIO(exporter.workbook_bytes(2025, 11)))
        self.assertEqual(wb.sheetnames, ["ملخص الشهر", "تفاصيل الأيام", "الاستثناءات والتصحيحات"])
        ws = wb["ملخص الشهر"]
        row = [c.value for c in ws[6]]
        cols = exporter.SUMMARY_COLS
        get = lambda name: row[cols.index(name)]
        self.assertEqual(get("ساعات عادية"), 7.1)       # 7:06
        self.assertEqual(get("أوفرتايم معتمد"), 0.75)    # 0:45
        self.assertEqual(get("إجمالي قابل للصرف"), 7.85)  # regular + OT = 7:51
        self.assertIsInstance(get("ساعات عادية"), float)  # real numbers, not text
        self.assertTrue(ws.sheet_view.rightToLeft)
        self.assertIn("مبدئي", ws["A2"].value)

    def test_formula_injection_neutralised(self):
        self.emp.name = "=HYPERLINK(\"http://x\")"
        self.emp.save()
        ws = load_workbook(io.BytesIO(exporter.workbook_bytes(2025, 11)))["ملخص الشهر"]
        self.assertTrue(str(ws["B6"].value).startswith("'"))

    def test_csv_has_bom(self):
        self.assertTrue(exporter.csv_bytes(2025, 11).startswith(b"\xef\xbb\xbf"))


class ShiftRules(TestCase):
    def setUp(self):
        self.emp = Employee.objects.create(code="E1", name="x")

    def test_overlap_and_rest_blocked(self):
        s = services.make_shift(self.emp, D, time(15), time(23), 30, status="published"); s.save()
        self.assertTrue(services.shift_problems(self.emp, D, time(20), time(23, 59), 30))
        self.assertTrue(any("الراحة" in p for p in services.shift_problems(self.emp, D + timedelta(days=1), time(7), time(15), 30)))
        self.assertEqual(services.shift_problems(self.emp, D + timedelta(days=1), time(9), time(17), 30), [])

    def test_night_shift_ends_next_day(self):
        s = services.make_shift(self.emp, D, time(22), time(6), 45)
        self.assertEqual((s.end_at - s.start_at), timedelta(hours=8))
        self.assertEqual(s.work_date, D)
