"""Operational disruption feed with monotonic source revisions."""
from dataclasses import dataclass

from .timetable import Sailing, minute, name


DDL = (
    """CREATE TABLE IF NOT EXISTS notice (
       boat TEXT PRIMARY KEY, sequence INTEGER NOT NULL, state TEXT NOT NULL,
       dep_delay INTEGER NOT NULL, arr_delay INTEGER NOT NULL, received INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS notice_receipt (
       boat TEXT NOT NULL, sequence INTEGER NOT NULL, received INTEGER NOT NULL,
       state TEXT NOT NULL, PRIMARY KEY(boat,sequence)
    )""",
)


@dataclass(frozen=True)
class Notice:
    boat: str
    sequence: int
    state: str
    dep_delay: int
    arr_delay: int
    received: int

    @classmethod
    def parse(cls, data):
        boat = name(data["boat"])
        sequence = data["sequence"]
        if type(sequence) is not int or not 1 <= sequence <= 2**31 - 1:
            raise ValueError("Notice sequence out of range")
        state = data["state"]
        if state not in ("running", "cancelled", "restored"):
            raise ValueError("Unknown notice state")
        dep_delay = minute(data.get("departure_delay", 0), limit=360)
        arr_delay = minute(data.get("arrival_delay", dep_delay), limit=360)
        if state != "running" and (dep_delay or arr_delay):
            raise ValueError("Only a running vessel can report timing offsets")
        received = minute(data["received"])
        return cls(boat, sequence, state, dep_delay, arr_delay, received)

    @classmethod
    def row(cls, value):
        return cls(*(value[k] for k in ("boat", "sequence", "state", "dep_delay", "arr_delay", "received")))


def put(db, data):
    notice = Notice.parse(data)
    row = db.execute("SELECT * FROM notice WHERE boat=?", (notice.boat,)).fetchone()
    if row:
        current = Notice.row(row)
        if notice.sequence < current.sequence:
            return {"accepted": False, "reason": "older_sequence", "sequence": current.sequence}
        if notice.sequence == current.sequence:
            if notice != current:
                raise ValueError("The same notice sequence cannot change state")
            return {"accepted": False, "reason": "duplicate", "sequence": current.sequence}
        if notice.received < current.received:
            raise ValueError("A later sequence cannot predate its predecessor")
        if current.state == "cancelled" and notice.state == "running":
            raise ValueError("An explicit restoration is required after cancellation")
    db.execute(
        """INSERT INTO notice VALUES(?,?,?,?,?,?)
           ON CONFLICT(boat) DO UPDATE SET sequence=excluded.sequence,state=excluded.state,
           dep_delay=excluded.dep_delay,arr_delay=excluded.arr_delay,received=excluded.received""",
        (notice.boat, notice.sequence, notice.state, notice.dep_delay, notice.arr_delay, notice.received),
    )
    db.execute("INSERT INTO notice_receipt VALUES(?,?,?,?)",
               (notice.boat, notice.sequence, notice.received, notice.state))
    revoked_holds = 0
    if notice.state == "cancelled":
        # A cancellation only revokes holds on the cancelled boat itself;
        # holds on every other sailing remain valid and the recall re-plans.
        from . import holds
        revoked_holds = holds.revoke_for_boat(db, notice.boat, reason="cancelled")["revoked"]
    return {"accepted": True, "sequence": notice.sequence, "state": notice.state,
            "revoked_holds": revoked_holds}


@dataclass(frozen=True)
class LiveSailing:
    leg: Sailing
    dep: int
    arr: int
    sequence: int | None
    reasons: tuple[str, ...]


def snapshot(db):
    return {row["boat"]: Notice.row(row) for row in db.execute("SELECT * FROM notice")}


def effective(leg, notices, now, max_age):
    notice = notices.get(leg.boat)
    if not notice:
        return LiveSailing(leg, leg.dep, leg.arr, None, ("schedule_only",)), None
    if notice.state == "cancelled":
        # Only an explicit later restore lifts a cancellation.
        return None, "cancelled"
    if notice.received > now:
        return LiveSailing(leg, leg.dep, leg.arr, notice.sequence, ("future_notice",)), None
    if now - notice.received > max_age:
        return LiveSailing(leg, leg.dep, leg.arr, notice.sequence, ("stale_notice",)), None
    dep, arr = leg.dep + notice.dep_delay, leg.arr + notice.arr_delay
    if arr <= dep:
        return LiveSailing(leg, leg.dep, leg.arr, notice.sequence, ("invalid_timing",)), None
    reasons = ("live_timing",) if notice.dep_delay or notice.arr_delay else ()
    return LiveSailing(leg, dep, arr, notice.sequence, reasons), None


def history(db, boat, limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Notice history limit must be 1–100")
    return [dict(row) for row in db.execute(
        """SELECT sequence,received,state FROM notice_receipt WHERE boat=?
           ORDER BY sequence DESC LIMIT ?""",
        (name(boat), limit),
    )]


def feed_watermark(db):
    row = db.execute(
        "SELECT count(*) AS events, max(received) AS last_received FROM notice_receipt"
    ).fetchone()
    return dict(row)


def timing_alerts(db, now, max_age):
    """Separate persistent cancellations from aged telemetry."""
    now = minute(now)
    max_age = minute(max_age, limit=360)
    windows = {"cancelled": [], "stale": [], "future": []}
    for boat, notice in sorted(snapshot(db).items()):
        if notice.state == "cancelled":
            bucket = "cancelled"
        elif notice.received > now:
            bucket = "future"
        elif now - notice.received > max_age:
            bucket = "stale"
        else:
            continue
        windows[bucket].append({"boat": boat, "sequence": notice.sequence,
                                "age": now - notice.received})
    return {"as_of": now, "max_age": max_age, **windows}


def notice_versions(db, boats):
    if not isinstance(boats, (tuple, list)) or len(boats) > 100:
        raise ValueError("Watermark lookup accepts up to 100 sailings")
    state = snapshot(db)
    versions = {}
    for boat in boats:
        key = name(boat)
        versions[key] = state[key].sequence if key in state else None
    return versions
