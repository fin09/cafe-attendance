from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from attendance import services
from attendance.models import Device, DeviceUser, Employee, PolicyVersion, Shift, ShiftTemplate


class Command(BaseCommand):
    help = "Create a demo device, policy, shift templates, employees, a week of shifts and two users (supervisor / admin)."

    def handle(self, *a, **kw):
        User = get_user_model()
        for name, staff, su in (("supervisor", True, False), ("accountant", True, True)):
            if not User.objects.filter(username=name).exists():
                User.objects.create_user(name, password="change-me-now", is_staff=staff, is_superuser=su)
        PolicyVersion.objects.get_or_create(effective_from=date(2025, 1, 1))
        dev, _ = Device.objects.get_or_create(serial="DEMO-001", defaults={"name": "جهاز المدخل"})
        for name, s, e, b in (("صباحي", time(9), time(17), 30), ("مسائي", time(16), time(0), 30)):
            ShiftTemplate.objects.get_or_create(name=name, defaults={"start": s, "end": e, "break_min": b})
        monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
        for i, (code, nm, role) in enumerate((("E-001", "أحمد سامي", "باريستا"), ("E-002", "منى خالد", "كاشير"), ("E-003", "يوسف عادل", "ويتر")), 1):
            emp, _ = Employee.objects.get_or_create(code=code, defaults={"name": nm, "role": role})
            DeviceUser.objects.get_or_create(device=dev, user_id=i, defaults={"employee": emp, "start_date": date(2025, 1, 1)})
            for d in range(6):
                day = monday + timedelta(days=d)
                if not Shift.objects.filter(employee=emp, work_date=day).exists():
                    services.make_shift(emp, day, time(9), time(17), 30, "صباحي", Shift.PUBLISHED).save()
        self.stdout.write(self.style.SUCCESS("Demo data ready. Users: supervisor / accountant, password: change-me-now (change it!)"))
