"""Tests for dock-authorized vessel holds (留船) and their lifecycle."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import holds, journeys, workflow
from tests.ferry_fixture import FerryCase, PersistedCase, sailing


HOLD_DAY = [
    sailing("W01", "West", "Pier", 430, 460, "Coastal"),
    sailing("P21", "Pier", "Reef", 490, 520, "Harbor"),
    sailing("P22", "Pier", "Reef", 540, 570, "Harbor"),
    sailing("W19", "West", "Reef", 465, 600, "Coastal"),
]


class HoldPlanningTests(FerryCase):
    def load_hold_day(self, cap=520, now_rule=None, sailings=None, rule_extra=None):
        self.dispatch("create-schedule", {"label": "hold-day"})
        rows = list(HOLD_DAY)
        if sailings:
            rows.extend(sailings)
        self.dispatch("upload-schedule", {"release": 1, "sailings": rows})
        rule = {"port": "Pier", "minimum": 15, "carrier_extra": 5,
                "accessible_extra": 12, "dispersion": 8, "latest_departure": cap}
        if rule_extra:
            rule.update(rule_extra)
        self.dispatch("set-transfer-rule", rule)
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "departure_delay": 0, "arrival_delay": 35, "received": 412}]})

    def search(self, **overrides):
        payload = {"origin": "West", "destination": "Reef", "now": 420}
        payload.update(overrides)
        return self.dispatch("find-journeys", payload)

    def held_p21(self, result):
        for journey in result["journeys"]:
            if journey["key"] == "W01/P21":
                return journey
        return None

    def test_late_first_leg_surfaces_holdable_feeder_in_journeys(self):
        self.load_hold_day()
        result = self.search()
        self.assertEqual(result["keys"], ["W19", "W01/P22", "W01/P21"])
        journey = self.held_p21(result)
        self.assertIsNotNone(journey)
        self.assertTrue(journey["held"])
        hold = journey["hold"]
        self.assertEqual(hold["status"], "proposed")
        # W01 arrives 495; cross-carrier minimum at Pier is 15+5=20.
        # Earliest legal held departure is 495+20=515 -> wait 25.
        self.assertEqual(hold["wait"], 25)
        self.assertEqual(hold["departure"], 515)
        self.assertEqual(hold["held_departure"], 515)
        # Arrival slides by exactly the wait: 520 + 25 = 545.
        self.assertEqual(hold["arrival"], 545)
        self.assertEqual(hold["held_arrival"], 545)
        self.assertEqual(hold["latest_departure"], 520)
        self.assertEqual(hold["slack"], 0)
        self.assertEqual(hold["missed_risk"], 0.5)
        # The legs carry the confirmed-candidate times and original duration.
        self.assertEqual([leg["departure"] for leg in journey["legs"]], [430, 515])
        self.assertEqual([leg["arrival"] for leg in journey["legs"]], [495, 545])
        self.assertEqual(journey["legs"][1]["arrival"] - journey["legs"][1]["departure"], 30)
        self.assertEqual(journey["arrival"], 545)
        self.assertIn("hold_proposed", journey["legs"][1]["timing_reasons"])

    def test_hold_uses_the_existing_cost_and_risk_ordering(self):
        self.load_hold_day()
        result = self.search()
        ranked = result["journeys"]
        expected = sorted(
            ranked, key=lambda row: (row["cost"], row["arrival"], row["key"]))
        self.assertEqual([row["key"] for row in ranked],
                         [row["key"] for row in expected])
        held = self.held_p21(result)
        # duration 545-430=115 plus the unchanged risk weight 75*0.5.
        self.assertEqual(held["cost"], round(115 + 75 * 0.5, 5))
        self.assertEqual(held["transfer"]["missed_risk"], 0.5)

    def test_cap_boundary_is_inclusive(self):
        self.load_hold_day(cap=515)
        result = self.search()
        journey = self.held_p21(result)
        self.assertIsNotNone(journey)
        self.assertEqual(journey["hold"]["departure"], 515)

    def test_hold_beyond_dock_latest_departure_is_dropped_but_alternatives_remain(self):
        self.load_hold_day(cap=514)
        result = self.search()
        self.assertIsNone(self.held_p21(result))
        self.assertEqual(result["suppressed"].get("hold_beyond_latest_departure"), 1)
        # The other feeder P22 and the direct W19 are still recommended.
        self.assertIn("W01/P22", result["keys"])
        self.assertIn("W19", result["keys"])
        with self.assertRaises(ValueError) as caught:
            self.dispatch("confirm-hold", {"now": 420, "first": "W01", "second": "P21"})
        self.assertIn("hold_beyond_latest_departure", str(caught.exception))

    def test_sailing_row_cap_and_tightest_cap_apply(self):
        # The sailing row itself carries the terminal cutoff; no dock-rule cap.
        capped_p21 = dict(sailing("P21", "Pier", "Reef", 490, 520, "Harbor"),
                          latest_departure=520)
        rows = [sailing("W01", "West", "Pier", 430, 460, "Coastal"), capped_p21,
                sailing("P22", "Pier", "Reef", 540, 570, "Harbor"),
                sailing("W19", "West", "Reef", 465, 600, "Coastal")]
        self.dispatch("create-schedule", {"label": "sailing-cap"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": rows})
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                            "carrier_extra": 5, "dispersion": 8})
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})
        result = self.search()
        journey = self.held_p21(result)
        self.assertIsNotNone(journey)
        self.assertEqual(journey["hold"]["latest_departure"], 520)

        # A tighter dock-rule cap wins over the sailing cap.
        self.dispatch("set-transfer-rule", {"port": "Pier", "expected_version": 1,
                                            "minimum": 15, "carrier_extra": 5,
                                            "dispersion": 8, "latest_departure": 510})
        result = self.search()
        self.assertIsNone(self.held_p21(result))
        self.assertEqual(result["suppressed"].get("hold_beyond_latest_departure"), 1)

    def test_hold_policy_action_is_another_cap_source(self):
        self.dispatch("create-schedule", {"label": "policy"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": HOLD_DAY})
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                            "carrier_extra": 5, "dispersion": 8})
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})
        self.assertEqual(self.dispatch("set-hold-policy",
                                       {"port": "Pier", "latest_departure": 520})[
                             "latest_departure"], 520)
        result = self.search()
        self.assertIsNotNone(self.held_p21(result))

    def test_accessible_buffer_can_push_hold_past_cap(self):
        self.load_hold_day(cap=520)
        ordinary = self.search()
        self.assertIsNotNone(self.held_p21(ordinary))
        accessible = self.search(accessible=True)
        # Accessible cross-carrier minimum is 15 + 12 + 5 = 32 -> 495+32=527 > 520.
        self.assertIsNone(self.held_p21(accessible))
        self.assertEqual(
            accessible["suppressed"].get("hold_beyond_latest_departure"), 1)

    def test_no_cap_configured_keeps_legacy_recall_unchanged(self):
        self.dispatch("create-schedule", {"label": "nocap"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": HOLD_DAY})
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                            "carrier_extra": 5, "dispersion": 8})
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})
        result = self.search()
        # Without a dock cutoff the system does not invent hold offers.
        self.assertEqual(result["keys"], ["W19", "W01/P22"])
        self.assertEqual(result["suppressed"], {})


    def test_request_supplied_cap_allows_confirm_without_stored_dock_rule(self):
        self.dispatch("create-schedule", {"label": "request-cap"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": [
            sailing("W01", "West", "Pier", 430, 460, "Coastal"),
            sailing("P21", "Pier", "Reef", 490, 520, "Harbor")]})
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                            "carrier_extra": 5, "dispersion": 8})
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})
        # No latest_departure stored anywhere; the order carries the dock cutoff.
        outcome = self.dispatch("confirm-hold", {
            "now": 420, "first": "W01", "second": "P21", "latest_departure": 520})
        self.assertTrue(outcome["created"])
        self.assertEqual(outcome["hold"]["latest_departure"], 520)
        self.assertEqual(outcome["hold"]["departure"], 515)
        # The generic ``hold`` action alias reaches the same handler.
        again = self.dispatch("hold", {"now": 420, "first": "W01", "second": "P21",
                                        "latest_departure": 520})
        self.assertFalse(again["created"])
        self.assertEqual(again["hold"]["hold_id"], "H1")


class HoldConfirmationTests(FerryCase):
    def setUp(self):
        super().setUp()
        self.dispatch("create-schedule", {"label": "confirm-day"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": HOLD_DAY})
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                            "carrier_extra": 5, "dispersion": 8,
                                            "latest_departure": 560})
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})
        self.payload = {"now": 420, "origin": "West", "via": "Pier",
                         "first": "W01", "second": "P21"}

    def test_confirm_persists_confirmed_times_and_reads_use_them(self):
        outcome = self.dispatch("confirm-hold", self.payload)
        self.assertTrue(outcome["created"])
        hold = outcome["hold"]
        self.assertEqual(hold["status"], "confirmed")
        self.assertEqual(hold["hold_id"], "H1")
        self.assertEqual((hold["wait"], hold["departure"], hold["arrival"]), (25, 515, 545))
        self.assertEqual(outcome["connection"]["slack"], 0)
        # Alternatives (别班) are returned for the counter.
        self.assertIn("W01/P22", [item["key"] for item in outcome["alternatives"]])

        journeys = self.dispatch("find-journeys",
                                 {"origin": "West", "destination": "Reef", "now": 420})
        way = next(j for j in journeys["journeys"] if j["key"] == "W01/P21")
        self.assertEqual(way["hold"]["status"], "confirmed")
        self.assertEqual((way["legs"][1]["departure"], way["legs"][1]["arrival"]),
                         (515, 545))

        board = self.dispatch("departures", {"origin": "Pier", "now": 420, "window": 180})
        row = next(s for s in board["sailings"] if s["sailing"] == "P21")
        self.assertEqual((row["departure"], row["arrival"]), (515, 545))
        self.assertTrue(row["held"])
        self.assertEqual(row["hold"]["hold_id"], "H1")

        explained = self.dispatch("explain-connection", {
            "now": 420, "origin": "West", "via": "Pier", "first": "W01", "second": "P21"})
        self.assertTrue(explained["eligible"])
        self.assertEqual(explained["transfer"]["layover"], 20)
        self.assertEqual(explained["hold"]["hold_id"], "H1")

    def test_repeat_confirmation_returns_the_same_active_hold(self):
        first = self.dispatch("confirm-hold", self.payload)
        second = self.dispatch("confirm-hold", dict(self.payload))
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertTrue(second["already_confirmed"])
        self.assertEqual(first["hold"]["hold_id"], second["hold"]["hold_id"])
        listed = self.dispatch("list-holds", {"status": "confirmed"})
        self.assertEqual([h["hold_id"] for h in listed["holds"]], ["H1"])
        history = self.dispatch("hold-history", {"boat": "P21"})
        self.assertEqual([h["hold_id"] for h in history["holds"]], ["H1"])

    def test_bad_requests_are_rejected(self):
        with self.assertRaises((ValueError, KeyError)):
            self.dispatch("confirm-hold", {"first": "W01", "second": "P21"})
        with self.assertRaises(ValueError):
            self.dispatch("confirm-hold", dict(self.payload, now="420"))
        with self.assertRaises(ValueError):
            self.dispatch("confirm-hold", dict(self.payload, first="NOPE", second="P21"))
        with self.assertRaises(ValueError):
            self.dispatch("list-holds", {"status": "weird"})

    def test_cancellation_revokes_only_the_affected_holds_and_restore_needs_reconfirm(self):
        # Make W01 later so P22 also needs a real hold (W01 arr 540).
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 2, "state": "running",
             "arrival_delay": 80, "received": 420}]})
        p21 = self.dispatch("confirm-hold",
                            {"now": 420, "first": "W01", "second": "P21"})
        p22 = self.dispatch("confirm-hold",
                            {"now": 420, "first": "W01", "second": "P22"})
        self.assertEqual(p21["hold"]["hold_id"], "H1")
        self.assertEqual(p22["hold"]["hold_id"], "H2")
        self.assertEqual(p21["hold"]["departure"], 560)
        self.assertEqual(p22["hold"]["departure"], 560)

        receipt = self.dispatch("ingest-notices", {"notices": [
            {"boat": "P21", "sequence": 1, "state": "cancelled", "received": 500}]})
        self.assertEqual(receipt["receipts"][0]["revoked_holds"], 1)

        all_holds = self.dispatch("list-holds", {"status": "all"})
        by_boat = {h["boat"]: h for h in all_holds["holds"]}
        self.assertEqual(by_boat["P21"]["status"], "revoked")
        self.assertEqual(by_boat["P21"]["reason"], "cancelled")
        self.assertEqual(by_boat["P22"]["status"], "confirmed")

        active = self.dispatch("list-holds", {"status": "confirmed"})
        self.assertEqual([h["boat"] for h in active["holds"]], ["P22"])

        # The board blocks P21 and still shows P22's confirmed times.
        board = self.dispatch("departures", {"origin": "Pier", "now": 420, "window": 240})
        self.assertEqual(board["blocked"], [{"sailing": "P21", "reason": "cancelled"}])
        p22_row = next(s for s in board["sailings"] if s["sailing"] == "P22")
        self.assertEqual((p22_row["departure"], p22_row["arrival"]), (560, 590))

        # Re-planning no longer uses P21's hold; the cancelled leg is suppressed.
        result = self.dispatch("find-journeys",
                               {"origin": "West", "destination": "Reef", "now": 420})
        self.assertIn("cancelled", result["suppressed"])
        self.assertNotIn("W01/P21", result["keys"])
        self.assertIn("W01/P22", result["keys"])

        # Restoration does not resurrect the revoked hold.
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "P21", "sequence": 2, "state": "restored", "received": 510}]})
        self.assertEqual(self.dispatch("list-holds", {"status": "confirmed"})["count"], 1)

        # Re-confirmation creates a fresh hold record.
        again = self.dispatch("confirm-hold",
                              {"now": 510, "first": "W01", "second": "P21"})
        self.assertTrue(again["created"])
        self.assertEqual(again["hold"]["hold_id"], "H3")
        history = self.dispatch("hold-history", {"boat": "P21"})
        self.assertEqual([(h["hold_id"], h["status"]) for h in history["holds"]],
                         [("H3", "confirmed"), ("H1", "revoked")])


class DownstreamTests(FerryCase):
    def load_chain(self):
        self.dispatch("create-schedule", {"label": "chain"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": HOLD_DAY + [
            sailing("R09", "Reef", "Isle", 560, 600, "Harbor")]})
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                            "carrier_extra": 5, "dispersion": 8,
                                            "latest_departure": 520})
        self.dispatch("publish-schedule", {"release": 1})
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})

    def test_explicit_confirmed_next_transfer_blocks_hold_and_pushes_alternative(self):
        self.load_chain()
        with self.assertRaises(ValueError) as caught:
            self.dispatch("confirm-hold", {
                "now": 420, "first": "W01", "second": "P21",
                "confirmed_next": {"boat": "R09"}})
        self.assertIn("downstream_transfer_missed", str(caught.exception))

        result = self.dispatch("find-journeys", {
            "origin": "West", "destination": "Reef", "now": 420,
            "confirmed_next": {"boat": "R09"}})
        self.assertEqual(result["suppressed"].get("downstream_transfer_missed"), 1)
        self.assertNotIn("W01/P21", result["keys"])
        # Another feeder (别班) and the direct sailing are still recommended.
        self.assertEqual(result["keys"], ["W19", "W01/P22"])

        options = self.dispatch("hold-options", {
            "origin": "West", "destination": "Reef", "now": 420,
            "confirmed_next": {"boat": "R09"}})
        self.assertEqual(options["suppressed"]["downstream_transfer_missed"], 1)

    def test_persisted_confirmed_downstream_hold_protects_chain(self):
        self.load_chain()
        # Confirm the downstream Reef->Isle transfer first (P21 reaches Reef 520,
        # R09 departs 560: no wait needed, but it is now a confirmed hold).
        downstream = self.dispatch("confirm-hold",
                                   {"now": 420, "first": "P21", "second": "R09"})
        self.assertTrue(downstream["created"])
        self.assertEqual(downstream["hold"]["boat"], "R09")

        # Holding P21 to 515/545 leaves only 15 minutes at Reef; the default
        # same-carrier minimum there is 18 -> the confirmed R09 transfer is missed.
        with self.assertRaises(ValueError) as caught:
            self.dispatch("confirm-hold", {"now": 420, "first": "W01", "second": "P21"})
        self.assertIn("downstream_transfer_missed", str(caught.exception))

        result = self.dispatch("find-journeys",
                               {"origin": "West", "destination": "Reef", "now": 420})
        self.assertEqual(result["suppressed"].get("downstream_transfer_missed"), 1)
        self.assertNotIn("W01/P21", result["keys"])
        # The downstream confirmation itself is untouched.
        active = self.dispatch("list-holds", {"status": "confirmed"})
        self.assertEqual([h["boat"] for h in active["holds"]], ["R09"])


class HoldConcurrencyAndReplay(PersistedCase):
    def build_app(self, replay_actions=None):
        app = Application(self.path, workflow.configure, workflow.ACTIONS,
                          replay_actions=replay_actions)
        app.dispatch("create-schedule", {"label": "race"})
        app.dispatch("upload-schedule", {"release": 1, "sailings": [
            sailing("W01", "West", "Pier", 430, 460, "Coastal"),
            sailing("P21", "Pier", "Reef", 490, 520, "Harbor")]})
        app.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 15,
                                           "carrier_extra": 5, "dispersion": 8,
                                           "latest_departure": 560})
        app.dispatch("publish-schedule", {"release": 1})
        app.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "arrival_delay": 35, "received": 412}]})
        return app

    def test_parallel_confirmations_serialize_to_one_active_hold(self):
        app = self.build_app()
        payload = {"now": 420, "first": "W01", "second": "P21"}
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(
                lambda _: app.dispatch("confirm-hold", payload)[0], range(12)))
        created = [item["created"] for item in outcomes]
        self.assertEqual(sum(created), 1)
        self.assertEqual({item["hold"]["hold_id"] for item in outcomes}, {"H1"})
        with app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM hold WHERE status='confirmed'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM hold").fetchone()[0], 1)

    def test_idempotency_key_replays_one_confirmation(self):
        app = self.build_app(replay_actions={"confirm-hold"})
        payload = {"now": 420, "first": "W01", "second": "P21"}
        first, replayed_first = app.dispatch("confirm-hold", payload, "hold-key-1")
        second, replayed_second = app.dispatch("confirm-hold", payload, "hold-key-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["hold"]["hold_id"], second["hold"]["hold_id"])
        with app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hold").fetchone()[0], 1)


class HoldScenarioFixture(unittest.TestCase):
    def test_holds_demo_fixture_plays_through_actions(self):
        from service.scenario import load_steps, play

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "holds.sqlite3"
        app = Application(path, workflow.configure, workflow.ACTIONS)
        steps = load_steps("fixtures/holds-contract-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertGreaterEqual(result["passed"], 8)


class ModuleAliasTests(FerryCase):
    def test_domain_alias_modules_expose_hold_api(self):
        from service.domain import hold as hold_module
        from service.domain import holding as holding_module

        self.assertIs(hold_module.confirm, holds.confirm)
        self.assertIs(holding_module.list_holds, holds.list_holds)
        self.assertTrue(callable(holds.confirm_hold))
        self.assertTrue(callable(holds.revoke_hold))
        self.assertTrue(callable(holds.hold_options))


if __name__ == "__main__":
    unittest.main()
