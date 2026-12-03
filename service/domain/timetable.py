"""Versioned service-day sailing schedules."""
from dataclasses import dataclass


DDL = (
    """CREATE TABLE IF NOT EXISTS schedule (
        release INTEGER PRIMARY KEY, label TEXT UNIQUE NOT NULL,
        stage TEXT NOT NULL CHECK (stage IN ('draft','active','archived'))
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS schedule_active
       ON schedule(stage) WHERE stage='active'""",
    """CREATE TABLE IF NOT EXISTS sailing (
        release INTEGER NOT NULL REFERENCES schedule(release),
        boat TEXT NOT NULL, departure_port TEXT NOT NULL, arrival_port TEXT NOT NULL,
        dep INTEGER NOT NULL, arr INTEGER NOT NULL, carrier TEXT NOT NULL,
        latest_departure INTEGER,
        CHECK (dep >= 0 AND arr > dep), PRIMARY KEY(release,boat)
    )""",
    """CREATE INDEX IF NOT EXISTS sailing_departures
       ON sailing(release,departure_port,dep,arrival_port)""",
)


def migrate(db):
    """Add the per-sailing dock latest-departure column to older databases."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(sailing)")}
    if "latest_departure" not in columns:
        db.execute("ALTER TABLE sailing ADD COLUMN latest_departure INTEGER")


@dataclass(frozen=True)
class Sailing:
    boat: str
    departure_port: str
    arrival_port: str
    dep: int
    arr: int
    carrier: str
    latest_departure: int | None = None

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict):
            raise ValueError("Sailing row must be an object")
        boat, origin, destination, carrier = [name(value[key]) for key in
                                              ("boat", "origin", "destination", "carrier")]
        departure, arrival = minute(value["departure"]), minute(value["arrival"])
        if origin == destination:
            raise ValueError("Sailing must connect two different ports")
        if arrival <= departure or arrival - departure > 24 * 60:
            raise ValueError("Sailing times must advance within one operating day")
        latest = value.get("latest_departure")
        if latest is not None:
            latest = minute(latest, limit=2879)
        return cls(boat, origin, destination, departure, arrival, carrier, latest)

    def sql(self):
        return (self.boat, self.departure_port, self.arrival_port, self.dep, self.arr,
                self.carrier)


def name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 60:
        raise ValueError("Identifier requires 1–60 characters")
    return value.strip()


def minute(value, limit=2879):
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError(f"Expected an integer service-day minute between 0 and {limit}")
    return value


def create(db, label):
    label = name(label)
    existing = db.execute("SELECT release,stage FROM schedule WHERE label=?", (label,)).fetchone()
    if existing:
        return existing["release"], False
    inserted = db.execute("INSERT INTO schedule(label,stage) VALUES(?,'draft')", (label,))
    return inserted.lastrowid, True


def require_stage(db, release, stage=None):
    if type(release) is not int or release < 1:
        raise ValueError("Positive release number required")
    record = db.execute("SELECT stage FROM schedule WHERE release=?", (release,)).fetchone()
    if not record or (stage and record["stage"] != stage):
        raise ValueError(f"Release {release} is not {stage or 'available'}")
    return record["stage"]


def add_rows(db, release, rows):
    require_stage(db, release, "draft")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 3000:
        raise ValueError("Upload 1–3000 rows per request")
    accepted = []
    rejected = []
    observed = set()
    for index, value in enumerate(rows):
        try:
            row = Sailing.parse(value)
            if row.boat in observed:
                raise ValueError("Duplicate sailing within the upload")
        except (KeyError, ValueError) as exc:
            rejected.append({"row": index, "message": str(exc)})
        else:
            observed.add(row.boat)
            accepted.append((release, row.boat, row.departure_port, row.arrival_port,
                             row.dep, row.arr, row.carrier, row.latest_departure))
    db.executemany(
        """INSERT INTO sailing
               (release,boat,departure_port,arrival_port,dep,arr,carrier,latest_departure)
           VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(release,boat) DO UPDATE SET departure_port=excluded.departure_port,
               arrival_port=excluded.arrival_port, dep=excluded.dep, arr=excluded.arr,
               carrier=excluded.carrier, latest_departure=excluded.latest_departure""",
        accepted,
    )
    return {"release": release, "accepted": len(accepted), "rejected": rejected}


def active_release(db):
    row = db.execute("SELECT release FROM schedule WHERE stage='active'").fetchone()
    return row["release"] if row else None


def publish(db, release, base):
    current = active_release(db)
    if current != base:
        raise ValueError("Active release changed while draft was open")
    require_stage(db, release, "draft")
    count = db.execute("SELECT count(*) FROM sailing WHERE release=?", (release,)).fetchone()[0]
    if count == 0:
        raise ValueError("Cannot publish an empty sailing schedule")
    db.execute("UPDATE schedule SET stage='archived' WHERE stage='active'")
    db.execute("UPDATE schedule SET stage='active' WHERE release=?", (release,))
    return {"release": release, "replaced": current, "sailings": count}


def departures(db, release, port, start, end):
    return [
        Sailing(boat, origin, destination, departure, arrival, carrier, latest)
        for boat, origin, destination, departure, arrival, carrier, latest in db.execute(
            """SELECT boat,departure_port,arrival_port,dep,arr,carrier,latest_departure
               FROM sailing
               WHERE release=? AND departure_port=? AND dep BETWEEN ? AND ?
               ORDER BY dep,boat""",
            (release, port, start, end),
        )
    ]


def corridors(db, release):
    require_stage(db, release)
    return [
        {"origin": origin, "destination": destination, "sailings": count}
        for origin, destination, count in db.execute(
            """SELECT departure_port,arrival_port,count(*) FROM sailing WHERE release=?
               GROUP BY departure_port,arrival_port ORDER BY departure_port,arrival_port""",
            (release,),
        )
    ]


def release_manifest(db, release):
    require_stage(db, release)
    rows = db.execute(
        """SELECT boat,departure_port,arrival_port,dep,arr,carrier,latest_departure
           FROM sailing WHERE release=? ORDER BY boat""",
        (release,),
    )
    return {boat: (origin, destination, dep, arr, carrier, latest)
            for boat, origin, destination, dep, arr, carrier, latest in rows}
