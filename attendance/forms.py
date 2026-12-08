from datetime import date, time

from django import forms

from .models import Employee, PolicyVersion, ShiftTemplate

LEAVE = [("paid", "إجازة مدفوعة"), ("sick", "إجازة مرضي"), ("unpaid", "إجازة غير مدفوعة")]


class EmployeeForm(forms.ModelForm):
    class Meta:
        model = Employee
        fields = ["code", "name", "phone", "role", "pay_type", "weekly_hours"]
        labels = {"code": "الكود", "name": "الاسم", "phone": "الموبايل", "role": "الوظيفة", "pay_type": "نوع الأجر", "weekly_hours": "ساعات الأسبوع المتفق عليها"}

    def clean_weekly_hours(self):
        v = self.cleaned_data["weekly_hours"]
        if not 1 <= v <= 84:
            raise forms.ValidationError("ساعات الأسبوع لازم تبقى بين 1 و 84")
        return v


class LinkForm(forms.Form):
    employee = forms.ModelChoiceField(Employee.objects.filter(active=True), label="الموظف")
    user_id = forms.IntegerField(min_value=1, max_value=999999, label="رقم البصمة على الجهاز")


class ShiftForm(forms.Form):
    employee = forms.ModelChoiceField(Employee.objects.filter(active=True), label="الموظف")
    work_date = forms.DateField(label="اليوم", widget=forms.DateInput(attrs={"type": "date"}))
    template = forms.ModelChoiceField(ShiftTemplate.objects.all(), required=False, label="قالب", empty_label="وقت مخصص")
    start = forms.TimeField(required=False, label="من", widget=forms.TimeInput(attrs={"type": "time"}))
    end = forms.TimeField(required=False, label="إلى", widget=forms.TimeInput(attrs={"type": "time"}))
    break_min = forms.IntegerField(required=False, min_value=0, max_value=240, label="البريك (دقيقة)")
    repeat = forms.ChoiceField(choices=[("day", "هذا اليوم فقط"), ("week", "باقي الأسبوع")], initial="day", label="تكرار")
    copy = forms.BooleanField(required=False, label="نسخ (يفضل الشيفت الأصلي مكانه)")

    def clean(self):
        d = super().clean()
        t = d.get("template")
        if t:
            d["start"], d["end"] = t.start, t.end
            d["break_min"] = t.break_min if d.get("break_min") in (None, "") else d["break_min"]
        if not d.get("start") or not d.get("end"):
            raise forms.ValidationError("اختار قالب أو حدد وقت البداية والنهاية")
        if d.get("break_min") is None:
            d["break_min"] = 30
        if d["start"] == d["end"]:
            raise forms.ValidationError("بداية الشيفت ونهايته نفس الوقت")
        return d


class ManualPunchForm(forms.Form):
    time = forms.TimeField(label="الوقت", widget=forms.TimeInput(attrs={"type": "time"}))
    reason = forms.CharField(min_length=3, max_length=200, label="السبب")


class PolicyForm(forms.ModelForm):
    class Meta:
        model = PolicyVersion
        fields = ["effective_from", "late_grace_min", "early_grace_min", "ot_threshold_min", "ot_round_min", "merge_window_min", "grace_forgives_payable"]
        labels = {"effective_from": "تسري من تاريخ", "late_grace_min": "سماح التأخير (دقيقة)", "early_grace_min": "سماح الخروج المبكر (دقيقة)",
                  "ot_threshold_min": "الأوفرتايم يبدأ بعد (دقيقة)", "ot_round_min": "تقريب الأوفرتايم لأقرب (دقيقة)",
                  "merge_window_min": "دمج البصمات المتقاربة خلال (دقيقة)", "grace_forgives_payable": "السماح لا يخصم من الساعات المدفوعة"}
        widgets = {"effective_from": forms.DateInput(attrs={"type": "date"})}

    def clean(self):
        d = super().clean()
        for k, lo, hi in (("late_grace_min", 0, 60), ("early_grace_min", 0, 60), ("ot_threshold_min", 0, 180), ("ot_round_min", 1, 60), ("merge_window_min", 1, 30)):
            v = d.get(k)
            if v is not None and not lo <= v <= hi:
                self.add_error(k, f"القيمة لازم تبقى بين {lo} و {hi}")
        return d


class LeaveForm(forms.Form):
    leave_type = forms.ChoiceField(choices=LEAVE, label="نوع الإجازة")
    reason = forms.CharField(min_length=3, max_length=200, label="السبب")
