"""Independent SQLite state and operator fixtures for the sailing tests."""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow


def sailing(boat="A", origin="West", destination="Pier", departure=430, arrival=460,
            carrier="Coastal"):
    return dict(boat=boat, origin=origin, destination=destination,
                departure=departure, arrival=arrival, carrier=carrier)


class FerryCase(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        workflow.configure(self.db)

    def dispatch(self, action, payload):
        return workflow.ACTIONS[action](self.db, payload)

    def load_minimal(self):
        self.dispatch("create-schedule", {"label": "morning"})
        self.dispatch("upload-schedule", {"release": 1, "sailings": [
            sailing(), sailing("B", "Pier", "Reef", 495, 560, "Harbor"),
            sailing("D", "West", "Reef", 490, 650),
        ]})
        self.dispatch("publish-schedule", {"release": 1})


class PersistedCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ferry.sqlite3"

    def application(self):
        return Application(self.path, workflow.configure, workflow.ACTIONS, replay_actions=[])
