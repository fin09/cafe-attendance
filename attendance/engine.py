"""Attendance calculation engine.

Pure functions: (shift, punches, policy) -> DayResult. No database, no clock,
no Django. Everything is decided from the arguments, so a day can always be
recomputed and explained from raw punches + planned shift + policy version.

Rules (see the autoplan review, finding E-1):
  worked_min          exact presence between in and out, minus break (raw)
  payable_regular_min presence clipped to the planned shift (early arrival and
                      post-shift stay are not regular time), minus break
  ot_calc_min         post-shift stay, only if it exceeds the threshold, then
                      rounded to the nearest N minutes
  The sheet pays regular + approved overtime; overtime is never inside regular.

All durations are computed on UTC instants. Subtracting two datetimes that
share a zoneinfo tzinfo would ignore DST, so everything is converted first.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

ENGINE_VERSION = "1.0.0"

# statuses
OK = "ok"
LATE = "late"
ABSENT = "absent"
INCOMPLETE = "incomplete"
PENDING_DATA = "pending_data"


@dataclass(frozen=True)
class Policy:
    late_grace_min: int = 10
    early_grace_min: int = 10
    ot_threshold_min: int = 30
    ot_round_min: int = 15
    merge_window_min: int = 5
    window_before_min: int = 180
    window_after_min: int = 240
    break_min_span_min: int = 300  # no auto break on very short days
    grace_forgives_payable: bool = True

    def validate(self) -> None:
        for name in ("late_grace_min", "early_grace_min", "ot_threshold_min"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        for name in ("ot_round_min", "merge_window_min"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.window_before_min < 0 or self.window_after_min < 0:
            raise ValueError("window must be >= 0")


@dataclass(frozen=True)
class PlannedShift:
    start: datetime  # aware
    end: datetime  # aware, may fall on the next calendar day (night shift)
    break_min: int = 0

    def __post_init__(self):
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("shift times must be timezone-aware")
        if self.end <= self.start:
            raise ValueError("shift end must be after start")


@dataclass(frozen=True)
class DayResult:
    status: str
    in_at: datetime | None = None
    out_at: datetime | None = None
    scheduled_min: int = 0
    worked_min: int = 0
    payable_regular_min: int = 0
    late_min: int = 0
    early_leave_min: int = 0
    ot_calc_min: int = 0
    break_used_min: int = 0
    flags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def needs_review(self) -> bool:
        return self.status in (ABSENT, INCOMPLETE) or "odd_punches" in self.flags or self.ot_calc_min > 0


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("punch times must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _floor_minute(dt: datetime) -> datetime:
    """Punches are compared at minute precision, like the device screen and the
    dedup key, so 09:24:03 and 09:24:59 are both 09:24."""
    return _utc(dt).replace(second=0, microsecond=0)


def _minutes(delta: timedelta) -> int:
    """Whole minutes, seconds floored (09:24:03 after 09:00 is 24)."""
    return int(delta.total_seconds() // 60)


def round_to(value: int, step: int) -> int:
    """Round to the nearest multiple of step (halves round up)."""
    return ((value + step // 2) // step) * step


def merge_close(punches: list[datetime], window_min: int) -> list[datetime]:
    """Collapse punches closer than window_min to the first of the group."""
    out: list[datetime] = []
    for p in sorted(punches):
        if out and (p - out[-1]) < timedelta(minutes=window_min):
            continue
        out.append(p)
    return out


def compute_day(
    shift: PlannedShift,
    punches: list[datetime],
    policy: Policy = Policy(),
    data_complete: bool = True,
) -> DayResult:
    policy.validate()
    start, end = _utc(shift.start), _utc(shift.end)
    scheduled = max(0, _minutes(end - start) - shift.break_min)

    lo = start - timedelta(minutes=policy.window_before_min)
    hi = end + timedelta(minutes=policy.window_after_min)
    inside = merge_close([_floor_minute(p) for p in punches if lo <= _floor_minute(p) <= hi], policy.merge_window_min)

    if not inside:
        if not data_complete:
            return DayResult(PENDING_DATA, scheduled_min=scheduled, flags=("device_stale",))
        return DayResult(ABSENT, scheduled_min=scheduled)

    flags: list[str] = []

    if len(inside) == 1:
        p = inside[0]
        midpoint = start + (end - start) / 2
        if p > midpoint:
            # a lone punch after mid-shift is read as an exit, never a very late entry
            flags.append("missing_in")
            return DayResult(INCOMPLETE, out_at=p, scheduled_min=scheduled, flags=tuple(flags))
        flags.append("missing_out")
        d = _minutes(p - start)
        late = d if d > policy.late_grace_min else 0
        return DayResult(INCOMPLETE, in_at=p, scheduled_min=scheduled, late_min=late, flags=tuple(flags))

    in_at, out_at = inside[0], inside[-1]
    middle = inside[1:-1]

    span = _minutes(out_at - in_at)
    break_used = 0
    if span >= policy.break_min_span_min:
        if middle and len(middle) % 2 == 0:
            actual = sum(_minutes(middle[i + 1] - middle[i]) for i in range(0, len(middle), 2))
            break_used = actual
            flags.append("break_punched")
        else:
            break_used = shift.break_min
            if middle:
                flags.append("odd_punches")

    late_raw = max(0, _minutes(in_at - start))
    late = late_raw if late_raw > policy.late_grace_min else 0

    early_raw = max(0, _minutes(end - out_at))
    early = early_raw if early_raw > policy.early_grace_min else 0
    if early:
        flags.append("early_leave")

    stay = max(0, _minutes(out_at - end))
    ot_calc = round_to(stay, policy.ot_round_min) if stay > policy.ot_threshold_min else 0

    worked = max(0, span - break_used)

    eff_in = max(in_at, start)
    eff_out = min(out_at, end)
    if policy.grace_forgives_payable:
        if 0 < late_raw <= policy.late_grace_min:
            eff_in = start
        if 0 < early_raw <= policy.early_grace_min:
            eff_out = end
    regular = max(0, _minutes(eff_out - eff_in) - break_used)

    status = LATE if late else OK
    return DayResult(
        status=status,
        in_at=in_at,
        out_at=out_at,
        scheduled_min=scheduled,
        worked_min=worked,
        payable_regular_min=regular,
        late_min=late,
        early_leave_min=early,
        ot_calc_min=ot_calc,
        break_used_min=break_used,
        flags=tuple(flags),
    )


def with_manual_punch(punches: list[datetime], extra: datetime | None) -> list[datetime]:
    return punches + [extra] if extra else punches


def fmt_hm(minutes: int) -> str:
    sign = "-" if minutes < 0 else ""
    m = abs(minutes)
    return f"{sign}{m // 60}:{m % 60:02d}"


def to_decimal_hours(minutes: int) -> float:
    return round(minutes / 60, 2)


def assign_to_shifts(shifts: list[PlannedShift], punches: list[datetime], policy: Policy = Policy()) -> list[list[datetime]]:
    """Give every punch to at most one shift of the same employee.

    Windows are [start - before, end + after]. When two shifts' windows overlap
    (back-to-back or split shifts) the overlap is cut at the midpoint of the gap
    between them, so one punch never counts twice. A continuous double shift
    therefore surfaces as a missing-out exception the supervisor resolves once.
    """
    order = sorted(range(len(shifts)), key=lambda i: shifts[i].start)
    los = {i: _utc(shifts[i].start) - timedelta(minutes=policy.window_before_min) for i in order}
    his = {i: _utc(shifts[i].end) + timedelta(minutes=policy.window_after_min) for i in order}
    for a, b in zip(order, order[1:]):
        gap_mid = _utc(shifts[a].end) + (_utc(shifts[b].start) - _utc(shifts[a].end)) / 2
        if his[a] > gap_mid:
            his[a] = gap_mid
        if los[b] < gap_mid:
            los[b] = gap_mid
    buckets: list[list[datetime]] = [[] for _ in shifts]
    for p in punches:
        up = _floor_minute(p)
        for i in order:
            if los[i] <= up < his[i] or (los[i] <= up <= his[i] and i == order[-1]):
                buckets[i].append(p)
                break
    return buckets
