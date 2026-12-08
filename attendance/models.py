from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import models
from django.utils import timezone

CAIRO = ZoneInfo("Africa/Cairo")


class Employee(models.Model):
    PAY_TYPES = [("salary", "راتب"), ("hourly", "بالساعة")]
    code = models.CharField("الكود", max_length=20, unique=True)
    name = models.CharField("الاسم", max_length=120)
    phone = models.CharField("الموبايل", max_length=20, blank=True)
    role = models.CharField("الوظيفة", max_length=60, blank=True)
    pay_type = models.CharField(max_length=10, choices=PAY_TYPES, default="salary")
    weekly_hours = models.PositiveSmallIntegerField(default=48)
    active = models.BooleanField(default=True)
    hired_on = models.DateField(null=True, blank=True)
    left_on = models.DateField(null=True, blank=True)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="employee")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Device(models.Model):
    serial = models.CharField(max_length=60, unique=True)  # identity; the name can change
    name = models.CharField(max_length=80)
    method = models.CharField(max_length=20, default="file")
    data_through = models.DateTimeField(null=True, blank=True, help_text="Punches are complete up to this instant")
    last_sync_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.name


class DeviceUser(models.Model):
    """Bridge between a device User ID and an employee, with dates."""
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    user_id = models.PositiveIntegerField()
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="device_ids")
    start_date = models.DateField(default=timezone.localdate)
    end_date = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["device", "user_id"], condition=models.Q(end_date__isnull=True), name="one_open_link_per_device_user"
            )
        ]


class ImmutableError(Exception):
    pass


class RawPunch(models.Model):
    """Append-only. A punch is kept exactly as it arrived; corrections live elsewhere."""
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    user_id = models.PositiveIntegerField()
    occurred_at = models.DateTimeField()  # UTC instant
    minute_key = models.DateTimeField(editable=False)  # occurred_at floored to the minute (dedup)
    original = models.CharField(max_length=40)  # string exactly as the device/file gave it
    source = models.CharField(max_length=12, default="file")
    received_at = models.DateTimeField(auto_now_add=True)
    verify = models.CharField(max_length=16, blank=True)  # finger / card / pin when the device says so

    class Meta:
        constraints = [models.UniqueConstraint(fields=["device", "user_id", "minute_key"], name="uniq_punch_per_minute")]
        indexes = [models.Index(fields=["user_id", "occurred_at"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ImmutableError("raw punches are never edited")
        self.minute_key = self.occurred_at.replace(second=0, microsecond=0)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableError("raw punches are never deleted")


class ShiftTemplate(models.Model):
    name = models.CharField(max_length=40)
    start = models.TimeField()
    end = models.TimeField()
    break_min = models.PositiveSmallIntegerField(default=30)

    def __str__(self):
        return self.name


class Shift(models.Model):
    DRAFT, PUBLISHED = "draft", "published"
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT)
    work_date = models.DateField()  # attributed to the day the shift starts
    start_at = models.DateTimeField()  # UTC
    end_at = models.DateTimeField()  # UTC
    break_min = models.PositiveSmallIntegerField(default=30)
    label = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=10, default=DRAFT)

    class Meta:
        ordering = ["work_date", "start_at"]
        indexes = [models.Index(fields=["work_date"])]


class PolicyVersion(models.Model):
    effective_from = models.DateField()
    late_grace_min = models.PositiveSmallIntegerField(default=10)
    early_grace_min = models.PositiveSmallIntegerField(default=10)
    ot_threshold_min = models.PositiveSmallIntegerField(default=30)
    ot_round_min = models.PositiveSmallIntegerField(default=15)
    merge_window_min = models.PositiveSmallIntegerField(default=5)
    grace_forgives_payable = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-effective_from", "-id"]


class Correction(models.Model):
    MANUAL_IN, MANUAL_OUT, OT_APPROVE, OT_REJECT, EXCUSE = "manual_in", "manual_out", "ot_approve", "ot_reject", "excuse"
    CONFIRM, REVOKE = "confirm", "revoke"
    KINDS = [(MANUAL_IN, "دخول يدوي"), (MANUAL_OUT, "خروج يدوي"), (OT_APPROVE, "اعتماد أوفرتايم"),
             (OT_REJECT, "رفض أوفرتايم"), (EXCUSE, "تبرير غياب/إجازة"), (CONFIRM, "تأكيد كما هو"),
             (REVOKE, "تراجع عن قرار")]
    shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name="corrections")
    kind = models.CharField(max_length=12, choices=KINDS)
    at = models.DateTimeField(null=True, blank=True)  # for manual punches
    leave_type = models.CharField(max_length=10, blank=True)  # paid / unpaid / sick, for EXCUSE
    reason = models.CharField(max_length=200)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    decided_at = models.DateTimeField(auto_now_add=True)


class DailyResult(models.Model):
    shift = models.OneToOneField(Shift, on_delete=models.CASCADE, related_name="result")
    status = models.CharField(max_length=14)
    in_at = models.DateTimeField(null=True)
    out_at = models.DateTimeField(null=True)
    scheduled_min = models.IntegerField(default=0)
    worked_min = models.IntegerField(default=0)
    payable_regular_min = models.IntegerField(default=0)
    late_min = models.IntegerField(default=0)
    early_leave_min = models.IntegerField(default=0)
    ot_calc_min = models.IntegerField(default=0)
    ot_approved_min = models.IntegerField(default=0)
    ot_decided = models.BooleanField(default=False)
    flags = models.CharField(max_length=120, blank=True)
    excused = models.CharField(max_length=10, blank=True)
    corrected = models.BooleanField(default=False)
    policy_version = models.ForeignKey(PolicyVersion, null=True, on_delete=models.SET_NULL)
    engine_version = models.CharField(max_length=10)
    computed_at = models.DateTimeField(auto_now=True)

    @property
    def ot_pending(self):
        return self.ot_calc_min > 0 and not self.ot_decided


class MonthLock(models.Model):
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    locked_at = models.DateTimeField(auto_now_add=True)
    locked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    version = models.PositiveSmallIntegerField(default=1)
    snapshot = models.JSONField()  # the exact rows exported, kept for disputes
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopen_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["year", "month", "version"], name="one_lock_per_version")]


class AuditLog(models.Model):
    at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=40)
    detail = models.JSONField(default=dict)

    class Meta:
        ordering = ["-at"]
