import unittest
from datetime import date, datetime, timedelta, timezone

from prime.calibrate import verify
from prime.history import collect_history, snapshot_from_history
from test_data import FakeEngine


def fake_history(first: date, last: date) -> dict:
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return {
        "first_day": first.isoformat(), "last_day": last.isoformat(),
        "payments_daily": [{"day": d.isoformat(), "status": "success", "payment_count": 10, "unique_ids": 10,
                            "amount": "100.00", "invalid_amounts": 0} for d in days],
        "payments_hourly": [{"day": d.isoformat(), "hour": h, "payment_count": 1} for d in days for h in range(24)],
        "payments_daily_keys": [{"day": d.isoformat(), "payment_count": 10, "unique_payment_ids": 10,
                                 "paying_subscriptions": 10} for d in days],
        "payment_links": [], "possible_duplicates": [], "source_counts": [],
        "ended_subscriptions": [{"day": d.isoformat(), "channel": "ads", "subscriptions": 3} for d in days],
        "paying_weekly_rolling": [{"week_end": d.isoformat(), "paying_subscriptions": d.day} for d in days[6:]],
    }


class HistoryTests(unittest.TestCase):
    def test_slice_matches_loader_periods(self):
        history = fake_history(date(2026, 6, 1), date(2026, 8, 30))
        snap = snapshot_from_history(history, date(2026, 8, 24))
        self.assertEqual(snap["days"][0], "2026-08-10")
        self.assertEqual(snap["days"][-1], "2026-08-23")
        self.assertEqual((snap["baseline_days"][0], snap["baseline_days"][-1]), ("2026-07-13", "2026-08-09"))
        self.assertEqual(len(snap["payments_daily"]), 14)
        self.assertEqual(len(snap["baseline_payments_hourly"]), 28 * 24)
        weekly = {r["period"]: r["paying_subscriptions"] for r in snap["paying_subscriptions_weekly"]}
        self.assertEqual(weekly, {"previous": 16, "current": 23})  # недели, заканчивающиеся 16 и 23 августа

    def test_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            snapshot_from_history(fake_history(date(2026, 8, 1), date(2026, 8, 30)), date(2026, 8, 10))

    def test_verify_detects_difference(self):
        history = fake_history(date(2026, 6, 1), date(2026, 8, 30))
        snap = snapshot_from_history(history, date(2026, 8, 24))
        self.assertTrue(all(verify(history, snap).values()))
        snap["payments_daily"][0]["payment_count"] = 11
        self.assertFalse(verify(history, snap)["payments_daily"])

    def test_collect_history_single_snapshot_and_bounds(self):
        engine = FakeEngine()
        result = collect_history(date(2025, 1, 6), date(2026, 8, 30), engine=engine)
        self.assertEqual(engine.connection.options["isolation_level"], "REPEATABLE READ")
        _, params = engine.connection.calls[0]
        self.assertEqual(params["end"], datetime(2026, 8, 31, tzinfo=timezone.utc))
        self.assertEqual(params["first_end"], date(2025, 1, 12))
        self.assertEqual(result["last_day"], "2026-08-30")


if __name__ == "__main__":
    unittest.main()
