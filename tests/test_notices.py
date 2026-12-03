from service.domain import notices, timetable
from tests.ferry_fixture import FerryCase, sailing


def report(seq=1, state="running", received=410, **extra):
    return {"boat": "A", "sequence": seq, "state": state, "received": received, **extra}


class NoticesTests(FerryCase):
    def setUp(self):
        super().setUp()
        self.leg = timetable.Sailing.parse(sailing())

    def live(self, now):
        return notices.effective(self.leg, notices.snapshot(self.db), now, 30)

    def test_cancellations_hold_beyond_telemetry_age_until_restored(self):
        notices.put(self.db, report(state="cancelled"))
        self.assertEqual(self.live(1000), (None, "cancelled"))
        notices.put(self.db, report(2, "restored", 1001))
        current, reason = self.live(1001)
        self.assertIsNone(reason)
        self.assertEqual((current.sequence, current.dep), (2, self.leg.dep))

    def test_duplicate_event_does_not_extend_history(self):
        notice = report(departure_delay=4)
        self.assertTrue(notices.put(self.db, notice)["accepted"])
        result = notices.put(self.db, dict(notice))
        self.assertEqual(result["reason"], "duplicate")
        self.assertEqual(notices.feed_watermark(self.db), {"events": 1, "last_received": 410})

    def test_out_of_order_cancellation_does_not_erase_later_restore(self):
        notices.put(self.db, report(9, "restored"))
        result = notices.put(self.db, report(8, "cancelled", 401))
        self.assertEqual(result["reason"], "older_sequence")
        self.assertEqual(self.live(414)[0].sequence, 9)

    def test_sequence_reuse_requires_same_telemetry(self):
        notices.put(self.db, report())
        with self.assertRaisesRegex(ValueError, "cannot change"):
            notices.put(self.db, report(departure_delay=7))
        self.assertEqual(self.live(421)[0].dep, 430)

    def test_clock_regression_rejects_new_sequence(self):
        notices.put(self.db, report())
        with self.assertRaisesRegex(ValueError, "predate"):
            notices.put(self.db, report(2, received=400))
        self.assertEqual([event["sequence"] for event in notices.history(self.db, "A", 20)], [1])

    def test_future_and_stale_signals_use_promised_times(self):
        notices.put(self.db, report(departure_delay=12, arrival_delay=18))
        future, _ = self.live(399)
        fresh, _ = self.live(410)
        stale, _ = self.live(445)
        self.assertEqual((future.dep, future.reasons), (430, ("future_notice",)))
        self.assertEqual((fresh.dep, fresh.arr), (442, 478))
        self.assertEqual((stale.arr, stale.reasons), (460, ("stale_notice",)))

    def test_inverted_effective_trip_keeps_scheduled_times(self):
        notices.put(self.db, report(departure_delay=40, arrival_delay=0))
        current, _ = self.live(425)
        self.assertEqual((current.dep, current.arr, current.reasons),
                         (430, 460, ("invalid_timing",)))

    def test_bulletin_buckets_and_watermarks_are_consistent(self):
        notices.put(self.db, report(state="cancelled"))
        notices.put(self.db, {**report(received=200), "boat": "B"})
        notices.put(self.db, {**report(received=500), "boat": "C"})
        results = notices.timing_alerts(self.db, 420, 50)
        self.assertEqual(results["cancelled"][0]["boat"], "A")
        self.assertEqual(results["stale"][0]["age"], 220)
        self.assertEqual(results["future"][0]["age"], -80)
        self.assertEqual(notices.notice_versions(self.db, ["A", "D"]), {"A": 1, "D": None})

    def test_running_telemetry_cannot_clear_cancellation(self):
        notices.put(self.db, report(state="cancelled"))
        with self.assertRaisesRegex(ValueError, "restoration"):
            notices.put(self.db, report(2, received=411))
        self.assertEqual(self.live(420), (None, "cancelled"))
        self.assertEqual(notices.feed_watermark(self.db)["events"], 1)
