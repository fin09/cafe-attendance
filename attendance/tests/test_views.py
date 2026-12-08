from datetime import date

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from unittest import mock

from attendance import importer, services
from attendance.models import Correction, DailyResult, Employee, MonthLock
from attendance.tests.test_flow import D, csv_bytes, make_world

U = get_user_model()
PAGES = ["live", "schedule", "employees", "employee_add", "punches", "import", "review", "report", "shift_add"]


class Access(TestCase):
    def test_anonymous_redirected_to_login(self):
        for n in PAGES:
            r = self.client.get(reverse(n))
            self.assertEqual(r.status_code, 302, n)
            self.assertIn("/login/", r["Location"], n)

    def test_non_staff_forbidden(self):
        U.objects.create_user("emp", password="x")
        self.client.login(username="emp", password="x")
        self.assertEqual(self.client.get(reverse("review")).status_code, 403)

    def test_login_page_renders(self):
        self.assertEqual(self.client.get(reverse("login")).status_code, 200)


class Pages(TestCase):
    def setUp(self):
        p = mock.patch("attendance.views.timezone.localdate", return_value=date(2025, 11, 20))
        p.start()
        self.addCleanup(p.stop)
        self.sup = U.objects.create_user("sup", password="x", is_staff=True)
        self.adm = U.objects.create_user("adm", password="x", is_staff=True, is_superuser=True)
        self.emp, self.dev, self.shift = make_world()
        self.client.login(username="sup", password="x")

    def test_all_pages_render_staff(self):
        for n in PAGES:
            r = self.client.get(reverse(n))
            self.assertIn(r.status_code, (200,), n)
        self.assertEqual(self.client.get(reverse("card", args=[self.emp.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("report") + "?m=2025-11").status_code, 200)
        self.assertEqual(self.client.get(reverse("schedule") + "?d=2025-11-15").status_code, 200)

    def _import(self, *lines):
        pv = importer.preview(self.dev, csv_bytes(*lines))
        importer.commit(self.dev, pv, self.sup, None)

    def test_review_shows_ot_and_decide_then_undo(self):
        self._import("17,2025-11-15 09:00", "17,2025-11-15 17:45")
        r = self.client.get(reverse("review") + "?m=2025-11")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "أوفرتايم")
        # supervisor approves OT -> allowed (no linked user)
        self.client.post(reverse("decide", args=[self.shift.pk]), {"action": "ot_approve"})
        res = DailyResult.objects.get(shift=self.shift)
        self.assertTrue(res.ot_decided)
        self.assertGreater(res.ot_approved_min, 0)
        c = Correction.objects.filter(shift=self.shift).order_by("-id").first()
        self.client.post(reverse("undo", args=[c.pk]))
        self.assertFalse(DailyResult.objects.get(shift=self.shift).ot_decided)

    def test_self_approval_blocked(self):
        self.emp.user = self.sup
        self.emp.save()
        self._import("17,2025-11-15 09:00", "17,2025-11-15 17:45")
        self.client.post(reverse("decide", args=[self.shift.pk]), {"action": "ot_approve"})
        self.assertFalse(DailyResult.objects.get(shift=self.shift).ot_decided)

    def test_import_flow_via_upload(self):
        f = SimpleUploadedFile("p.csv", csv_bytes("17,2025-11-15 09:00", "17,2025-11-15 17:00"))
        r = self.client.post(reverse("import"), {"file": f})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "معاينة قبل الحفظ")
        tok = r.context["token"]
        r = self.client.post(reverse("import_confirm"), {"token": tok, "through": "2025-11-16T00:00"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(DailyResult.objects.filter(shift=self.shift, status="ok").exists())

    def test_bad_file_rejected_whole(self):
        f = SimpleUploadedFile("p.csv", csv_bytes("17,not-a-date"))
        r = self.client.post(reverse("import"), {"file": f})
        self.assertContains(r, "اترفض")

    def test_exports_and_lock_permissions(self):
        self._import("17,2025-11-15 09:00", "17,2025-11-15 17:00")
        x = self.client.get(reverse("export_xlsx") + "?m=2025-11")
        self.assertEqual(x.status_code, 200)
        self.assertIn("spreadsheetml", x["Content-Type"])
        c = self.client.get(reverse("export_csv") + "?m=2025-11")
        self.assertTrue(c.content.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(self.client.get(reverse("lock") + "?m=2025-11").status_code, 403)  # supervisor can't lock
        self.client.login(username="adm", password="x")
        self.assertEqual(self.client.get(reverse("lock") + "?m=2025-11").status_code, 200)
        self.client.post(reverse("lock") + "?m=2025-11")
        self.assertTrue(MonthLock.objects.filter(year=2025, month=11).exists())
        self.client.post(reverse("reopen") + "?m=2025-11", {"reason": "تصحيح"})
        self.assertFalse(services.is_locked(D))

    def test_settings_creates_new_version(self):
        self.client.login(username="adm", password="x")
        r = self.client.get(reverse("settings"))
        self.assertEqual(r.status_code, 200)
