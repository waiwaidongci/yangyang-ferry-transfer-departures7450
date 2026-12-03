from service.domain import journeys
from tests.ferry_fixture import FerryCase, sailing


class JourneyTests(FerryCase):
    query = {"origin": "West", "destination": "Reef", "now": 420}

    def test_empty_service_has_explicit_status(self):
        result = journeys.search(self.db, self.query)
        self.assertEqual(result["status"], "schedule_unavailable")
        self.assertIsNone(result["release"])
        self.assertEqual(result["keys"], [])

    def test_direct_and_transfer_passages_rank_together(self):
        self.load_minimal()
        result = journeys.search(self.db, self.query)
        self.assertEqual(result["keys"], ["A/B", "D"])
        way, direct = result["journeys"]
        self.assertEqual([x["sailing"] for x in way["legs"]], ["A", "B"])
        self.assertIsNone(direct["transfer"])
        self.assertLess(way["cost"], direct["cost"])

    def test_risk_ceiling_does_not_drop_direct_passage(self):
        self.load_minimal()
        result = journeys.search(self.db, dict(self.query, maximum_risk=0))
        self.assertEqual(result["keys"], ["D"])
        self.assertEqual(result["suppressed"].get("risk_ceiling"), 1)

    def test_delayed_past_departure_can_reenter_search_window(self):
        self.load_minimal()
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "A", "sequence": 1, "state": "running",
             "departure_delay": 20, "arrival_delay": 0, "received": 440},
        ]})
        result = journeys.search(self.db, dict(self.query, now=445))
        self.assertEqual(result["keys"], ["A/B", "D"])
        self.assertEqual(result["journeys"][0]["departure"], 450)
        self.assertEqual(result["journeys"][0]["legs"][0]["notice_sequence"], 1)

    def test_equal_cost_is_ranked_by_arrival_and_key(self):
        self.dispatch("create-schedule", {"label": "two direct"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": [
            sailing("Z", "West", "Reef", 450, 510),
            sailing("B", "West", "Reef", 440, 500),
            sailing("A", "West", "Reef", 440, 500),
        ]})
        self.dispatch("publish-schedule", {"release": 1})
        ranked = journeys.search(self.db, dict(self.query, limit=2))
        self.assertEqual(ranked["keys"], ["A", "B"])

    def test_first_per_corridor_ignores_cancelled_leg(self):
        self.load_minimal()
        first = journeys.first_departure_per_corridor(self.db, self.query)
        self.assertEqual(first["corridors"]["Pier"]["sailing"], "A")
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "A", "sequence": 1, "state": "cancelled", "received": 420},
        ]})
        updated = journeys.first_departure_per_corridor(self.db, self.query)
        self.assertEqual(set(updated["corridors"]), {"Reef"})

    def test_query_validation_keeps_type_and_range_separate(self):
        cases = [{"accessible": 1}, {"now": True}, {"maximum_risk": float("inf")},
                 {"maximum_risk": -0.1}, {"horizon": 0}, {"limit": 0}, {"destination": "West"}]
        for mistake in cases:
            with self.subTest(mistake=mistake), self.assertRaises(ValueError):
                journeys.Query.parse(dict(self.query, **mistake))
