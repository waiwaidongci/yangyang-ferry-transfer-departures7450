from service.domain import notices, timetable, transfers
from tests.ferry_fixture import FerryCase, sailing


def live(value, reasons=()):
    leg = timetable.Sailing.parse(value)
    return notices.LiveSailing(leg, leg.dep, leg.arr, None, reasons)


class ConnectionsTests(FerryCase):
    def setUp(self):
        super().setUp()
        self.rule = transfers.register(self.db, {
            "port": "Pier", "minimum": 15, "carrier_extra": 5, "accessible_extra": 12,
            "maximum": 90, "dispersion": 10,
        })
        self.first = live(sailing())

    def second(self, departure=490, carrier="Harbor"):
        return live(sailing("B", "Pier", "Reef", departure, departure + 20, carrier))

    def test_exact_minimum_is_allowed_at_half_risk(self):
        connection, reason = transfers.estimate(self.first, self.second(480), self.rule, False)
        self.assertIsNone(reason)
        self.assertEqual(connection.missed_risk, 0.5)
        self.assertEqual(connection.slack, 0)

    def test_accessible_transfer_may_require_extra_minutes(self):
        ordinary, _ = transfers.estimate(self.first, self.second(), self.rule, False)
        accessible, reason = transfers.estimate(self.first, self.second(), self.rule, True)
        self.assertEqual(ordinary.minimum, 20)
        self.assertIsNone(accessible)
        self.assertEqual(reason, "insufficient_layover")

    def test_same_carrier_changes_accessible_boundary(self):
        accepted, reason = transfers.estimate(self.first, self.second(490, "Coastal"), self.rule, True)
        self.assertIsNone(reason)
        self.assertEqual(accepted.minimum, 27)
        self.assertEqual(accepted.slack, 3)

    def test_stale_telemetry_expands_risk_tail(self):
        stale_inbound = live(sailing(), ("stale_notice",))
        live_result, _ = transfers.estimate(self.first, self.second(), self.rule, False)
        stale_result, _ = transfers.estimate(stale_inbound, self.second(), self.rule, False)
        self.assertEqual(stale_result.confidence, "schedule_estimate")
        self.assertGreater(stale_result.missed_risk, live_result.missed_risk)

    def test_maximum_wait_is_inclusive(self):
        exact, reason = transfers.estimate(self.first, self.second(550), self.rule, False)
        self.assertIsNone(reason)
        self.assertEqual(exact.layover, 90)
        self.assertEqual(transfers.estimate(self.first, self.second(551), self.rule, False),
                         (None, "excessive_layover"))

    def test_policy_compare_and_swap(self):
        changed = transfers.register(self.db, {"port": "Pier", "expected_version": 1, "minimum": 17})
        self.assertEqual(changed.version, 2)
        with self.assertRaisesRegex(ValueError, "changed"):
            transfers.register(self.db, {"port": "Pier", "expected_version": 1})
        self.assertEqual([row["version"] for row in transfers.history(self.db, "Pier")], [2, 1])

    def test_delay_simulations_are_sorted_and_deduplicated(self):
        estimate, _ = transfers.estimate(self.first, self.second(), self.rule, False)
        choices = transfers.projected_windows(self.rule, estimate, False, False, [11, 0, 10, 11])
        self.assertEqual([x["slide"] for x in choices], [0, 10, 11])
        self.assertEqual([x["within_window"] for x in choices], [True, True, False])
        self.assertEqual([x["margin"] for x in choices], [10, 0, -1])
