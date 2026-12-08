from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from attendance.models import CAIRO

register = template.Library()

# key -> (label, tone, icon). Every status is icon + text + colour (never colour alone).
STATUS = {
    "present": ("موجود", "ok", "check"),
    "late": ("متأخر", "warn", "clock"),
    "left": ("انصرف", "muted", "check"),
    "not_arrived": ("لم يصل بعد", "info", "dot"),
    "upcoming": ("لسه ما بدأش", "muted", "dot"),
    "probable_absence": ("غياب محتمل", "danger", "alert"),
    "absent": ("غياب", "danger", "x"),
    "incomplete": ("بصمة ناقصة", "warn", "alert"),
    "pending_data": ("بيانات ناقصة", "info", "refresh"),
    "excused": ("إجازة", "info", "doc"),
    "ok": ("حضر", "ok", "check"),
    "draft": ("مسودة", "muted", "doc"),
    "published": ("منشور", "ok", "check"),
}


@register.simple_tag
def icon(name, size=20):
    return format_html('<svg class="ic" width="{0}" height="{0}" aria-hidden="true" focusable="false"><use href="#i-{1}"/></svg>', size, name)


@register.simple_tag
def status_chip(key):
    label, tone, ic = STATUS.get(key, (key, "muted", "dot"))
    return format_html('<span class="chip chip-{}">{}<span>{}</span></span>', tone, icon(ic, 16), label)


@register.filter
def t12(dt):
    """12-hour time with ص/م, isolated so RTL never reorders it."""
    if not dt:
        return mark_safe('<span class="muted" aria-label="لا يوجد">—</span>')
    l = dt.astimezone(CAIRO)
    h = l.hour % 12 or 12
    return format_html('<bdi dir="ltr" class="num">{}:{}</bdi> {}', h, f"{l.minute:02d}", "ص" if l.hour < 12 else "م")


@register.filter
def hm(minutes):
    if minutes in (None, ""):
        return ""
    m = abs(int(minutes))
    return format_html('<bdi dir="ltr" class="num">{}{}:{}</bdi>', "-" if int(minutes) < 0 else "", m // 60, f"{m % 60:02d}")


@register.filter
def mins(n):
    return format_html('<bdi dir="ltr" class="num">{}</bdi> د', int(n or 0))


@register.filter
def datefmt(d):
    return format_html('<bdi dir="ltr" class="num">{}</bdi>', d.strftime("%Y-%m-%d")) if d else ""


@register.filter
def short_range(shift):
    a, b = shift.start_at.astimezone(CAIRO), shift.end_at.astimezone(CAIRO)
    f = lambda x: f"{x.hour % 12 or 12}{':%02d' % x.minute if x.minute else ''}"
    sfx = lambda x: "ص" if x.hour < 12 else "م"
    # numbers isolated LTR, suffixes in the RTL flow: reads "9 ص – 5 م" for an Arabic reader
    return format_html('<span class="rng"><bdi dir="ltr" class="num">{}</bdi> {} – <bdi dir="ltr" class="num">{}</bdi> {}</span>',
                       f(a), sfx(a), f(b), sfx(b))


@register.filter
def getitem(d, k):
    return d.get(k, [])


@register.filter
def aria(field):
    """Render a bound field and wire its error to the control for screen readers."""
    attrs = {}
    if field.errors:
        attrs = {"aria-invalid": "true", "aria-describedby": f"{field.auto_id}-err"}
    elif field.help_text:
        attrs = {"aria-describedby": f"{field.auto_id}-help"}
    return field.as_widget(attrs=attrs)
