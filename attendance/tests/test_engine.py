from datetime import datetime, timedelta
from unittest import TestCase
from zoneinfo import ZoneInfo

from attendance.engine import (
    ABSENT, INCOMPLETE, LATE, OK, PENDING_DATA, PlannedShift, Policy,
    assign_to_shifts, compute_day, fmt_hm, merge_close, round_to,
)

CAIRO = ZoneInfo("Africa/Cairo")


def at(h, m=0, s=0, day=13, month=12):
    return datetime(2026, month, day, h, m, s, tzinfo=CAIRO)


DAY = PlannedShift(at(9), at(17), break_min=30)


class WorkedExample(TestCase):
    """SRS page 8 example, restated with the three-way hours definition."""

    def test_example_numbers(self):
        r = compute_day(DAY, [at(9, 24, 3), at(17, 52)])
        self.assertEqual(r.status, LATE)
        self.assertEqual(r.late_min, 24)
        self.assertEqual(r.ot_calc_min, 45)
        self.assertEqual(fmt_hm(r.worked_min), "7:58")  # raw presence
        self.assertEqual(fmt_hm(r.payable_regular_min), "7:06")  # clipped to shift
        # regular + approved OT is what gets paid; OT is never inside regular
        self.assertEqual(fmt_hm(r.payable_regular_min + r.ot_calc_min), "7:51")


class Boundaries(TestCase):
    def test_lateness_cliff(self):
        self.assertEqual(compute_day(DAY, [at(9, 10, 59), at(17)]).late_min, 0)
        self.assertEqual(compute_day(DAY, [at(9, 11), at(17)]).late_min, 11)

    def test_seconds_floored(self):
        self.assertEqual(compute_day(DAY, [at(9, 24, 59), at(17)]).late_min, 24)

    def test_overtime_threshold_and_rounding(self):
        def ot(stay):
            return compute_day(DAY, [at(9), at(17) + timedelta(minutes=stay)]).ot_calc_min
        self.assertEqual(ot(29), 0)
        self.assertEqual(ot(30), 0)  # the first 30 minutes do not count
        self.assertEqual(ot(31), 30)
        self.assertEqual(ot(52), 45)
        self.assertEqual(ot(53), 60)

    def test_round_to(self):
        self.assertEqual(round_to(52, 15), 45)
        self.assertEqual(round_to(53, 15), 60)
        self.assertEqual(round_to(0, 15), 0)

    def test_early_leave_grace(self):
        self.assertEqual(compute_day(DAY, [at(9), at(16, 51)]).early_leave_min, 0)
        r = compute_day(DAY, [at(9), at(16, 49)])
        self.assertEqual(r.early_leave_min, 11)
        self.assertIn("early_leave", r.flags)


class Payable(TestCase):
    def test_early_arrival_not_paid(self):
        r = compute_day(DAY, [at(8, 30), at(17)])
        self.assertEqual(fmt_hm(r.worked_min), "8:00")
        self.assertEqual(fmt_hm(r.payable_regular_min), "7:30")
        self.assertEqual(r.ot_calc_min, 0)

    def test_grace_forgives_payable(self):
        self.assertEqual(compute_day(DAY, [at(9, 8), at(17)]).payable_regular_min, 450)
        strict = Policy(grace_forgives_payable=False)
        self.assertEqual(compute_day(DAY, [at(9, 8), at(17)], strict).payable_regular_min, 442)

    def test_sum_rule_many_days(self):
        # payable_regular never exceeds the scheduled minutes
        for lateness in range(0, 90, 7):
            for stay in range(0, 120, 11):
                r = compute_day(DAY, [at(9) + timedelta(minutes=lateness), at(17) + timedelta(minutes=stay)])
                self.assertLessEqual(r.payable_regular_min, r.scheduled_min)
                self.assertGreaterEqual(r.payable_regular_min, 0)

    def test_short_day_no_auto_break(self):
        short = PlannedShift(at(9), at(12), break_min=30)
        self.assertEqual(compute_day(short, [at(9), at(12)]).payable_regular_min, 180)


class Incomplete(TestCase):
    def test_no_punches_absent(self):
        self.assertEqual(compute_day(DAY, []).status, ABSENT)

    def test_offline_device_is_pending_not_absent(self):
        r = compute_day(DAY, [], data_complete=False)
        self.assertEqual(r.status, PENDING_DATA)

    def test_lone_morning_punch_is_entry(self):
        r = compute_day(DAY, [at(9, 2)])
        self.assertEqual((r.status, r.flags), (INCOMPLETE, ("missing_out",)))
        self.assertEqual(r.ot_calc_min, 0)

    def test_lone_evening_punch_is_exit_not_late_entry(self):
        r = compute_day(DAY, [at(16, 58)])
        self.assertEqual((r.status, r.flags), (INCOMPLETE, ("missing_in",)))
        self.assertIsNone(r.in_at)

    def test_duplicate_punch_merged(self):
        self.assertEqual(len(merge_close([at(8, 57, 12), at(8, 57, 40), at(17)], 5)), 2)
        r = compute_day(DAY, [at(8, 57, 12), at(8, 57, 40), at(17, 1)])
        self.assertEqual(r.status, OK)

    def test_punch_outside_window_ignored(self):
        self.assertEqual(compute_day(DAY, [at(2), at(23, 30)]).status, ABSENT)


class Breaks(TestCase):
    def test_break_punches_used(self):
        r = compute_day(DAY, [at(9), at(13), at(13, 20), at(17)])
        self.assertEqual(r.break_used_min, 20)
        self.assertEqual(r.payable_regular_min, 460)
        self.assertIn("break_punched", r.flags)

    def test_odd_middle_punches_flagged_and_template_break(self):
        r = compute_day(DAY, [at(9), at(13), at(17)])
        self.assertEqual(r.break_used_min, 30)
        self.assertIn("odd_punches", r.flags)
        self.assertTrue(r.needs_review)


class NightAndDst(TestCase):
    def test_night_shift_crossing_midnight(self):
        night = PlannedShift(at(22, day=13), at(6, day=14), break_min=45)
        r = compute_day(night, [at(21, 58, day=13), at(6, 10, day=14)])
        self.assertEqual((r.status, r.late_min, r.early_leave_min, r.ot_calc_min), (OK, 0, 0, 0))
        self.assertEqual(r.scheduled_min, 435)

    def test_dst_spring_forward_shift_is_7_hours(self):
        # Egypt clocks go 00:00 -> 01:00 on Fri 24 Apr 2026
        s = PlannedShift(datetime(2026, 4, 23, 22, tzinfo=CAIRO), datetime(2026, 4, 24, 6, tzinfo=CAIRO))
        self.assertEqual(compute_day(s, []).scheduled_min, 420)

    def test_dst_fall_back_shift_is_9_hours(self):
        # Clocks go 00:00 -> 23:00 on Fri 30 Oct 2026 (the hour repeats)
        s = PlannedShift(datetime(2026, 10, 29, 22, tzinfo=CAIRO), datetime(2026, 10, 30, 6, tzinfo=CAIRO))
        self.assertEqual(compute_day(s, []).scheduled_min, 540)

    def test_dst_night_hours_use_real_elapsed_time(self):
        s = PlannedShift(datetime(2026, 4, 23, 22, tzinfo=CAIRO), datetime(2026, 4, 24, 6, tzinfo=CAIRO))
        r = compute_day(s, [datetime(2026, 4, 23, 22, tzinfo=CAIRO), datetime(2026, 4, 24, 6, tzinfo=CAIRO)])
        self.assertEqual(r.worked_min, 0 + 420 - 0 - r.break_used_min)

    def test_naive_datetime_rejected(self):
        with self.assertRaises(ValueError):
            PlannedShift(datetime(2026, 1, 1, 9), datetime(2026, 1, 1, 17))


class Assignment(TestCase):
    def test_back_to_back_shifts_split_at_gap_midpoint(self):
        a = PlannedShift(at(7), at(15))
        b = PlannedShift(at(15), at(23))
        buckets = assign_to_shifts([a, b], [at(7), at(14, 59), at(15, 2), at(23)])
        self.assertEqual(len(buckets[0]), 2)
        self.assertEqual(len(buckets[1]), 2)
        self.assertEqual(sum(len(x) for x in buckets), 4)

    def test_split_shift_with_gap(self):
        a = PlannedShift(at(9), at(13))
        b = PlannedShift(at(18), at(22))
        buckets = assign_to_shifts([a, b], [at(9), at(13, 5), at(17, 55), at(22)])
        self.assertEqual([len(x) for x in buckets], [2, 2])


class PolicyBounds(TestCase):
    def test_bad_values_rejected(self):
        with self.assertRaises(ValueError):
            compute_day(DAY, [], Policy(late_grace_min=-1))
        with self.assertRaises(ValueError):
            compute_day(DAY, [], Policy(ot_round_min=0))
