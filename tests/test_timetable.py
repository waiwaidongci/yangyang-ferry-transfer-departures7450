from service.domain import timetable
from tests.ferry_fixture import FerryCase, sailing


class ScheduleTests(FerryCase):
    def test_excel_style_dirty_rows_do_not_hide_valid_rows(self):
        release, created = timetable.create(self.db, "bank holiday")
        self.assertTrue(created)
        batch = [sailing(), sailing("B", "West", "West"), sailing("C", arrival=415),
                 {"boat": "D"}, sailing("A", arrival=470), sailing("E", arrival=485)]
        result = timetable.add_rows(self.db, release, batch)
        self.assertEqual(result["accepted"], 2)
        self.assertEqual([row["row"] for row in result["rejected"]], [1, 2, 3, 4])
        manifest = timetable.release_manifest(self.db, release)
        self.assertEqual(set(manifest), {"A", "E"})
        self.assertEqual(manifest["A"][3], 460)

    def test_draft_can_replace_a_feed_row(self):
        edition, _ = timetable.create(self.db, "first")
        timetable.add_rows(self.db, edition, [sailing()])
        timetable.add_rows(self.db, edition, [sailing(arrival=473)])
        self.assertEqual(timetable.release_manifest(self.db, edition)["A"][3], 473)
        timetable.publish(self.db, edition, None)
        with self.assertRaises(ValueError):
            timetable.add_rows(self.db, edition, [sailing(arrival=490)])
        self.assertEqual(timetable.release_manifest(self.db, edition)["A"][3], 473)

    def test_publishing_requires_optimistic_base(self):
        self.load_minimal()
        revision, _ = timetable.create(self.db, "new")
        timetable.add_rows(self.db, revision, [sailing()])
        with self.assertRaisesRegex(ValueError, "changed"):
            timetable.publish(self.db, revision, None)
        self.assertEqual(timetable.active_release(self.db), 1)
        timetable.publish(self.db, revision, 1)
        self.assertEqual(timetable.require_stage(self.db, 1), "archived")
        self.assertEqual(timetable.active_release(self.db), revision)

    def test_empty_draft_leaves_active_edition(self):
        self.load_minimal()
        draft, _ = timetable.create(self.db, "empty")
        with self.assertRaisesRegex(ValueError, "empty"):
            timetable.publish(self.db, draft, 1)
        self.assertEqual(timetable.active_release(self.db), 1)
        self.assertEqual(timetable.require_stage(self.db, draft), "draft")

    def test_departure_window_and_order_include_endpoints(self):
        edition, _ = timetable.create(self.db, "index")
        timetable.add_rows(self.db, edition, [sailing("B"), sailing("A"),
                                             sailing("C", departure=429), sailing("D", departure=431)])
        self.assertEqual([item.boat for item in timetable.departures(self.db, edition, "West", 430, 430)],
                         ["A", "B"])

    def test_service_day_allows_post_midnight_arrival(self):
        leg = timetable.Sailing.parse(sailing(departure=1420, arrival=1470))
        self.assertEqual(leg.arr - leg.dep, 50)
        with self.assertRaises(ValueError):
            timetable.Sailing.parse(sailing(departure=1420, arrival=20))
        with self.assertRaises(ValueError):
            timetable.Sailing.parse(sailing(departure=True))

    def test_revision_creation_is_idempotent_by_normalized_label(self):
        first = timetable.create(self.db, " Sunday ")
        duplicate = timetable.create(self.db, "Sunday")
        self.assertTrue(first[1])
        self.assertFalse(duplicate[1])
        self.assertEqual(first[0], duplicate[0])

    def test_corridors_use_only_requested_snapshot(self):
        self.load_minimal()
        second, _ = timetable.create(self.db, "replacement")
        timetable.add_rows(self.db, second, [sailing("N", "North", "Pier")])
        first = timetable.corridors(self.db, 1)
        self.assertEqual([(x["origin"], x["destination"]) for x in first],
                         [("Pier", "Reef"), ("West", "Pier"), ("West", "Reef")])
        self.assertEqual(timetable.corridors(self.db, second), [
            {"origin": "North", "destination": "Pier", "sailings": 1}])
