"""Dock-authorized vessel holds (留船) for late inbound connections.

When the first leg of a connecting itinerary arrives too late for the
scheduled feeder departure, the counter may ask the connecting sailing to
hold at its transfer dock. The hold is bounded by the latest departure the
dock has published (``latest_departure`` on the dock rule or the sailing
row, optionally overridden per request).

The hold shifts the held sailing's departure and arrival by the same number
of minutes, so the leg's original travel duration is preserved and the
existing transfer-risk estimate plus cost ordering are reused unchanged.

A confirmed hold is the single operational overlay for a boat: both the
journey recall (``find-journeys``) and the departure board (``departures``)
read the confirmed times. A cancellation notice for the held boat revokes
its active hold; a later restoration does not resurrect it -- the counter
must confirm the hold again.
"""
from collections.abc import Mapping
from dataclasses import dataclass
import json

from . import notices, timetable, transfers
from .timetable import minute, name


DDL = (
    """CREATE TABLE IF NOT EXISTS hold (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        release INTEGER NOT NULL,
        boat TEXT NOT NULL,
        port TEXT NOT NULL,
        arrival_port TEXT NOT NULL,
        origin TEXT NOT NULL,
        destination TEXT NOT NULL,
        first_boat TEXT NOT NULL,
        as_of INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('confirmed','revoked')),
        reason TEXT,
        scheduled_dep INTEGER NOT NULL,
        scheduled_arr INTEGER NOT NULL,
        base_dep INTEGER NOT NULL,
        base_arr INTEGER NOT NULL,
        held_dep INTEGER NOT NULL,
        held_arr INTEGER NOT NULL,
        wait_minutes INTEGER NOT NULL,
        latest_departure INTEGER,
        rule_version INTEGER NOT NULL,
        minimum INTEGER NOT NULL,
        layover INTEGER NOT NULL,
        slack INTEGER NOT NULL,
        missed_risk REAL NOT NULL,
        confidence TEXT NOT NULL,
        accessible INTEGER NOT NULL DEFAULT 0,
        same_carrier INTEGER NOT NULL DEFAULT 0,
        downstream_json TEXT,
        notice_sequence INTEGER,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        revoked_at TEXT
    )""",
    # At most one live confirmation per held boat; the write transaction in
    # Application is BEGIN IMMEDIATE, so concurrent orders serialize here.
    """CREATE UNIQUE INDEX IF NOT EXISTS hold_active_boat
       ON hold(boat) WHERE status='confirmed'""",
    """CREATE INDEX IF NOT EXISTS hold_status_boat ON hold(status, boat)""",
    """CREATE TABLE IF NOT EXISTS hold_policy (
        port TEXT PRIMARY KEY,
        latest_departure INTEGER,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
)

# Reason codes shared with the journey recall ``suppressed`` counters.
REASON_NOT_AUTHORIZED = "hold_deadline_required"
REASON_BEYOND_CAP = "hold_beyond_latest_departure"
REASON_DOWNSTREAM = "downstream_transfer_missed"


@dataclass(frozen=True)
class Plan:
    boat: str
    port: str
    wait: int
    scheduled_dep: int
    scheduled_arr: int
    base_dep: int
    base_arr: int
    held_dep: int
    held_arr: int
    cap: int | None
    minimum: int
    layover: int
    slack: int
    connection: transfers.Transfer
    held_second: notices.LiveSailing
    downstream: tuple[dict, ...]
    same_carrier: bool = False


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def _bool(data, key, default=False):
    value = data.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return value


def _opt_name(data, keys):
    for key in keys:
        value = data.get(key)
        if value is not None:
            return name(value)
    return None


def _req_name(data, keys):
    for key in keys:
        value = data.get(key)
        if value is not None:
            return name(value)
    raise ValueError("A hold request needs the held sailing boat")


def _opt_minute(data, keys, limit=2879):
    for key in keys:
        value = data.get(key)
        if value is not None:
            return minute(value, limit=limit)
    return None


def parse_downstream(value):
    """Parse an optional already-confirmed onward transfer reference."""
    if value is None:
        return ()
    if isinstance(value, Mapping):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError("confirmed_next must be an object or a list of objects")
    refs = []
    for item in items:
        if isinstance(item, str):
            item = {"boat": item}
        if not isinstance(item, Mapping):
            raise ValueError("Each confirmed downstream transfer must be an object")
        boat = name(item["boat"])
        port = item.get("port") or item.get("arrival_port") or item.get("dock")
        if port is not None:
            port = name(port)
        departure = item.get("departure", item.get("dep"))
        if departure is not None:
            departure = minute(departure, limit=2879)
        refs.append({"boat": boat, "port": port, "departure": departure})
    return tuple(refs)


def parse_confirmation(data):
    if not isinstance(data, Mapping):
        raise ValueError("Hold request must be a JSON object")
    return {
        "now": minute(data["now"]),
        "max_age": minute(data.get("notice_max_age", 90), limit=360),
        "accessible": _bool(data, "accessible", False),
        "origin": _opt_name(data, ("origin", "origin_port", "from_port", "from")),
        "via": _opt_name(data, ("via", "port", "transfer_port", "dock", "at_port")),
        "destination": _opt_name(data, ("destination", "destination_port", "to_port", "to")),
        "first_boat": _req_name(data, ("first", "first_boat", "inbound", "first_sailing")),
        "boat": _req_name(data, ("second", "second_boat", "boat", "held_boat",
                                 "connecting", "feeder")),
        "cap_override": _opt_minute(data, (
            "latest_departure", "latest_departure_time", "latest_time",
            "latest_cutoff", "deadline", "cutoff", "max_departure")),
        "downstream": parse_downstream(data.get(
            "confirmed_next", data.get("next_connection", data.get("next")))),
    }


# ---------------------------------------------------------------------------
# Lookups and cap resolution
# ---------------------------------------------------------------------------

def find_sailing(db, release, boat):
    row = db.execute(
        """SELECT boat,departure_port,arrival_port,dep,arr,carrier,latest_departure
           FROM sailing WHERE release=? AND boat=?""",
        (release, name(boat)),
    ).fetchone()
    if row is None:
        raise ValueError(f"Sailing {boat} not found in the active schedule release")
    return timetable.Sailing(*tuple(row))


def policy_cap(db, port):
    row = db.execute("SELECT latest_departure FROM hold_policy WHERE port=?",
                     (name(port),)).fetchone()
    return row["latest_departure"] if row is not None else None


def cap_for(db, port, leg, query_cap=None):
    """Tightest published latest-departure bound for a held sailing."""
    caps = []
    sailing_cap = getattr(leg, "latest_departure", None)
    if sailing_cap is not None:
        caps.append(sailing_cap)
    rule = transfers.rule_for(db, name(port))
    if rule.latest_departure is not None:
        caps.append(rule.latest_departure)
    dock_cap = policy_cap(db, port)
    if dock_cap is not None:
        caps.append(dock_cap)
    if query_cap is not None:
        caps.append(query_cap)
    return min(caps) if caps else None


def active_map(db):
    """Current confirmed hold per boat (the read overlay)."""
    return {row["boat"]: row for row in db.execute(
        "SELECT * FROM hold WHERE status='confirmed'").fetchall()}


def apply_override(live, hold_row):
    """Return a LiveSailing using the hold's confirmed times."""
    if hold_row is None:
        return live
    reasons = tuple(dict.fromkeys(tuple(live.reasons) + ("hold_confirmed",)))
    return notices.LiveSailing(
        leg=live.leg, dep=hold_row["held_dep"], arr=hold_row["held_arr"],
        sequence=live.sequence, reasons=reasons,
    )


# ---------------------------------------------------------------------------
# Downstream (already confirmed) transfer protection
# ---------------------------------------------------------------------------

def _constraint(db, boat, port, cutoff, held_second, accessible, source, hold_id=None):
    sailing = None
    release = timetable.active_release(db)
    if release is not None:
        row = db.execute(
            "SELECT carrier,departure_port,arrival_port FROM sailing "
            "WHERE release=? AND boat=?", (release, boat),
        ).fetchone()
        if row is not None and row["departure_port"] == port:
            sailing = row
    rule = transfers.rule_for(db, port)
    same_carrier = sailing is not None and held_second.leg.carrier == sailing["carrier"]
    minimum = rule.minimum_for(accessible, same_carrier)
    layover = cutoff - held_second.arr
    return {
        "boat": boat, "port": port, "departure": cutoff,
        "arrival": held_second.arr, "layover": layover, "minimum": minimum,
        "ok": layover >= minimum, "source": source, "hold_id": hold_id,
    }


def downstream_check(db, held_second, accessible, now, max_age, refs):
    """Check confirmed onward transfers against the held arrival time."""
    arrival_port = held_second.leg.arrival_port
    constraints = []
    active = active_map(db)
    seen = set()

    # Already-confirmed holds on sailings departing the held boat's arrival dock
    # are themselves the confirmed subsequent transfers.
    for boat, row in active.items():
        if row["port"] != arrival_port or boat == held_second.leg.boat:
            continue
        seen.add(boat)
        constraints.append(_constraint(
            db, boat, arrival_port, row["held_dep"], held_second, accessible,
            "confirmed_hold", row["id"]))

    snapshot = notices.snapshot(db)
    for ref in refs:
        boat = ref["boat"]
        port = ref["port"] or arrival_port
        if boat in seen and ref["departure"] is None:
            continue
        hold_row = active.get(boat)
        if hold_row is not None and hold_row["port"] == port:
            constraints.append(_constraint(
                db, boat, port, hold_row["held_dep"], held_second, accessible,
                "confirmed_hold", hold_row["id"]))
            continue
        cutoff = ref["departure"]
        if cutoff is None:
            release = timetable.active_release(db)
            leg = None
            if release is not None:
                leg = find_sailing(db, release, boat)
            if leg is None or leg.departure_port != port:
                raise ValueError(f"Confirmed downstream sailing {boat} not found at {port}")
            live, blockage = notices.effective(leg, snapshot, now, max_age)
            if blockage:
                raise ValueError(f"Downstream sailing {boat} is {blockage}")
            cutoff = live.dep
        constraints.append(_constraint(
            db, boat, port, cutoff, held_second, accessible, "confirmed_reference"))
    return tuple(constraints)


# ---------------------------------------------------------------------------
# Plan math
# ---------------------------------------------------------------------------

def build_plan(db, first, second, rule, accessible, *, cap, now, max_age, refs):
    """Compute the minimal dock-buffered hold and run the unchanged risk model.

    Returns ``(plan, None, None)`` or ``(None, reason, detail)``.
    """
    port = second.leg.departure_port
    if first.leg.arrival_port != port:
        raise ValueError("Sailings do not join at the requested dock")
    if first.leg.boat == second.leg.boat:
        raise ValueError("A sailing cannot connect to itself")

    same_carrier = first.leg.carrier == second.leg.carrier
    minimum = rule.minimum_for(accessible, same_carrier)
    # Minimal wait that restores the dock minimum transfer buffer.
    wait = max(0, first.arr + minimum - second.dep)
    held_dep = second.dep + wait
    held_arr = second.arr + wait  # arrival slides by exactly the hold wait

    detail = {"wait": wait, "held_departure": held_dep, "held_arrival": held_arr,
              "minimum": minimum}
    if wait > 0:
        if cap is None:
            return None, REASON_NOT_AUTHORIZED, detail
        if held_dep > cap:
            return None, REASON_BEYOND_CAP, {**detail, "latest_departure": cap}

    held_second = notices.LiveSailing(
        leg=second.leg, dep=held_dep, arr=held_arr, sequence=second.sequence,
        reasons=tuple(dict.fromkeys(tuple(second.reasons) + ("hold_proposed",))),
    )
    connection, reason = transfers.estimate(first, held_second, rule, accessible)
    if connection is None:
        return None, reason or "hold_ineligible", detail

    constraints = downstream_check(db, held_second, accessible, now, max_age, refs)
    conflicts = [item for item in constraints if not item["ok"]]
    if conflicts:
        return None, REASON_DOWNSTREAM, {"conflicts": conflicts, **detail}

    plan = Plan(
        boat=second.leg.boat, port=port, wait=wait,
        scheduled_dep=second.leg.dep, scheduled_arr=second.leg.arr,
        base_dep=second.dep, base_arr=second.arr,
        held_dep=held_dep, held_arr=held_arr, cap=cap,
        minimum=minimum, layover=connection.layover, slack=connection.slack,
        connection=connection, held_second=held_second, downstream=constraints,
        same_carrier=same_carrier,
    )
    return plan, None, None


def plan_summary(plan, status):
    return {
        "status": status,
        "boat": plan.boat,
        "port": plan.port,
        "wait": plan.wait,
        "wait_minutes": plan.wait,
        "scheduled_departure": plan.scheduled_dep,
        "scheduled_arrival": plan.scheduled_arr,
        "base_departure": plan.base_dep,
        "base_arrival": plan.base_arr,
        "departure": plan.held_dep,
        "arrival": plan.held_arr,
        "held_departure": plan.held_dep,
        "held_arrival": plan.held_arr,
        "latest_departure": plan.cap,
        "deadline": plan.cap,
        "minimum": plan.minimum,
        "layover": plan.layover,
        "slack": plan.slack,
        "missed_risk": plan.connection.missed_risk,
        "risk": plan.connection.missed_risk,
        "confidence": plan.connection.confidence,
        "rule_version": plan.connection.rule_version,
        "downstream": list(plan.downstream),
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def hold_dict(row):
    data = dict(row)
    try:
        downstream = json.loads(data.get("downstream_json") or "[]")
    except (ValueError, TypeError):
        downstream = []
    hold_id = data["id"]
    return {
        "id": hold_id,
        "hold_id": f"H{hold_id}",
        "release": data["release"],
        "status": data["status"],
        "reason": data["reason"],
        "boat": data["boat"],
        "port": data["port"],
        "arrival_port": data["arrival_port"],
        "origin": data["origin"],
        "destination": data["destination"],
        "first_boat": data["first_boat"],
        "now": data["as_of"],
        "scheduled_departure": data["scheduled_dep"],
        "scheduled_arrival": data["scheduled_arr"],
        "base_departure": data["base_dep"],
        "base_arrival": data["base_arr"],
        "departure": data["held_dep"],
        "arrival": data["held_arr"],
        "held_departure": data["held_dep"],
        "held_arrival": data["held_arr"],
        "wait": data["wait_minutes"],
        "wait_minutes": data["wait_minutes"],
        "hold_minutes": data["wait_minutes"],
        "latest_departure": data["latest_departure"],
        "deadline": data["latest_departure"],
        "rule_version": data["rule_version"],
        "minimum": data["minimum"],
        "layover": data["layover"],
        "slack": data["slack"],
        "missed_risk": data["missed_risk"],
        "risk": data["missed_risk"],
        "confidence": data["confidence"],
        "accessible": bool(data["accessible"]),
        "same_carrier": bool(data["same_carrier"]),
        "downstream": downstream,
        "notice_sequence": data["notice_sequence"],
        "created_at": data["created_at"],
        "revoked_at": data["revoked_at"],
    }


def insert_hold(db, release, ctx, plan):
    cursor = db.execute(
        """INSERT INTO hold (
               release, boat, port, arrival_port, origin, destination, first_boat,
               as_of, status, reason, scheduled_dep, scheduled_arr, base_dep, base_arr,
               held_dep, held_arr, wait_minutes, latest_departure, rule_version,
               minimum, layover, slack, missed_risk, confidence, accessible,
               same_carrier, downstream_json, notice_sequence
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            release, plan.boat, plan.port, plan.held_second.leg.arrival_port,
            ctx["origin"], ctx["destination"], ctx["first_boat"], ctx["now"],
            "confirmed", None,
            plan.scheduled_dep, plan.scheduled_arr, plan.base_dep, plan.base_arr,
            plan.held_dep, plan.held_arr, plan.wait, plan.cap,
            plan.connection.rule_version, plan.minimum, plan.layover, plan.slack,
            plan.connection.missed_risk, plan.connection.confidence,
            1 if ctx["accessible"] else 0,
            1 if plan.same_carrier else 0,
            json.dumps(list(plan.downstream), ensure_ascii=False),
            plan.held_second.sequence,
        ),
    )
    return cursor.lastrowid


def revoke_for_boat(db, boat, reason="cancelled"):
    """Revoke every active hold on one boat; holds on other boats stay live."""
    key = name(boat)
    rows = db.execute(
        "SELECT id FROM hold WHERE boat=? AND status='confirmed' ORDER BY id",
        (key,),
    ).fetchall()
    if not rows:
        return {"revoked": 0, "holds": []}
    ids = [row["id"] for row in rows]
    db.execute(
        "UPDATE hold SET status='revoked', reason=?, revoked_at=CURRENT_TIMESTAMP "
        "WHERE boat=? AND status='confirmed'",
        (reason, key),
    )
    return {"revoked": len(ids), "holds": [f"H{value}" for value in ids], "ids": ids}


def revoke_request(db, data):
    hold_id = data.get("hold_id", data.get("id"))
    boat = data.get("boat")
    reason = data.get("reason", "operator")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Revocation reason must be a non-empty string")
    if hold_id is not None:
        if isinstance(hold_id, str) and hold_id.startswith("H"):
            try:
                hold_id = int(hold_id[1:])
            except ValueError as exc:
                raise ValueError("Unknown hold identifier") from exc
        if type(hold_id) is not int or hold_id < 1:
            raise ValueError("Hold identifier must be a positive integer")
        row = db.execute("SELECT * FROM hold WHERE id=?", (hold_id,)).fetchone()
        if row is None:
            raise ValueError(f"Hold H{hold_id} not found")
        if row["status"] == "confirmed":
            db.execute(
                "UPDATE hold SET status='revoked', reason=?, revoked_at=CURRENT_TIMESTAMP "
                "WHERE id=?", (reason, hold_id))
        refreshed = db.execute("SELECT * FROM hold WHERE id=?", (hold_id,)).fetchone()
        return {"revoked": 1 if row["status"] == "confirmed" else 0,
                "hold": hold_dict(refreshed)}
    if boat is None:
        raise ValueError("Provide hold_id or boat to revoke a hold")
    outcome = revoke_for_boat(db, boat, reason)
    active = active_map(db)
    return {"revoked": outcome["revoked"], "holds": outcome["holds"],
            "boat": name(boat), "active": boat in active}


def list_holds(db, data):
    status = data.get("status", "confirmed")
    if status not in ("confirmed", "revoked", "all"):
        raise ValueError("Hold status filter must be confirmed, revoked or all")
    boat = data.get("boat")
    if boat is not None:
        boat = name(boat)
    limit = data.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Hold list limit must be 1–200")
    clauses, params = [], []
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    if boat is not None:
        clauses.append("boat=?")
        params.append(boat)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"SELECT * FROM hold{where} ORDER BY id DESC LIMIT ?", (*params, limit)
    ).fetchall()
    holds = [hold_dict(row) for row in rows]
    return {"holds": holds, "count": len(holds),
            "active_count": db.execute(
                "SELECT count(*) FROM hold WHERE status='confirmed'").fetchone()[0]}


def hold_history(db, data):
    boat = name(data["boat"])
    limit = data.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Hold history limit must be 1–100")
    rows = db.execute(
        "SELECT * FROM hold WHERE boat=? ORDER BY id DESC LIMIT ?", (boat, limit)
    ).fetchall()
    return {"boat": boat, "holds": [hold_dict(row) for row in rows],
            "count": len(rows)}


def register_policy(db, data):
    port = name(data["port"])
    latest = data.get("latest_departure")
    if latest is not None:
        latest = minute(latest, limit=2879)
    db.execute(
        """INSERT INTO hold_policy(port,latest_departure,updated_at)
           VALUES(?,?,CURRENT_TIMESTAMP)
           ON CONFLICT(port) DO UPDATE SET
             latest_departure=excluded.latest_departure,
             updated_at=CURRENT_TIMESTAMP""",
        (port, latest),
    )
    return {"port": port, "latest_departure": latest}


# ---------------------------------------------------------------------------
# Confirmation action
# ---------------------------------------------------------------------------

def confirm(db, data):
    ctx = parse_confirmation(data)
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")

    first_leg = find_sailing(db, release, ctx["first_boat"])
    second_leg = find_sailing(db, release, ctx["boat"])
    if ctx["origin"] is not None and first_leg.departure_port != ctx["origin"]:
        raise ValueError(
            f"{first_leg.boat} does not depart from {ctx['origin']}")
    via = ctx["via"] or second_leg.departure_port
    if second_leg.departure_port != via:
        raise ValueError(f"{second_leg.boat} does not depart from {via}")
    if first_leg.arrival_port != via:
        raise ValueError(
            f"{first_leg.boat} arrives at {first_leg.arrival_port}, not {via}")
    origin = ctx["origin"] or first_leg.departure_port
    destination = ctx["destination"] or second_leg.arrival_port
    if ctx["destination"] is not None and second_leg.arrival_port != destination:
        raise ValueError(
            f"{second_leg.boat} arrives at {second_leg.arrival_port}, not {destination}")
    ctx["origin"] = origin
    ctx["destination"] = destination
    ctx["via"] = via

    snapshot = notices.snapshot(db)
    first_live, first_block = notices.effective(
        first_leg, snapshot, ctx["now"], ctx["max_age"])
    second_live, second_block = notices.effective(
        second_leg, snapshot, ctx["now"], ctx["max_age"])
    if first_block:
        raise ValueError(f"First sailing {first_leg.boat} is {first_block}")
    if second_block:
        raise ValueError(f"Held sailing {second_leg.boat} is {second_block}")

    rule = transfers.rule_for(db, via)
    cap = cap_for(db, via, second_leg, ctx["cap_override"])
    plan, reason, detail = build_plan(
        db, first_live, second_live, rule, ctx["accessible"],
        cap=cap, now=ctx["now"], max_age=ctx["max_age"], refs=ctx["downstream"])
    if plan is None:
        if reason == REASON_DOWNSTREAM:
            boats = ", ".join(item["boat"] for item in detail["conflicts"])
            raise ValueError(
                f"{REASON_DOWNSTREAM}: holding {second_leg.boat} would miss "
                f"confirmed transfer(s) {boats}; recommend another sailing")
        if reason == REASON_BEYOND_CAP:
            raise ValueError(
                f"{REASON_BEYOND_CAP}: required departure {detail['held_departure']} "
                f"is later than the dock latest departure {detail['latest_departure']}")
        if reason == REASON_NOT_AUTHORIZED:
            raise ValueError(
                "A dock latest departure is required before confirming a hold")
        raise ValueError(f"Cannot hold {second_leg.boat}: {reason}")

    if plan.held_dep < ctx["now"]:
        raise ValueError(f"Held departure {plan.held_dep} is before the order time")

    # Concurrency guard: a boat has at most one live hold. Inside the
    # Application write transaction concurrent orders serialize; the partial
    # unique index is the durable backstop for direct connections.
    existing = db.execute(
        "SELECT * FROM hold WHERE boat=? AND status='confirmed' "
        "ORDER BY id DESC LIMIT 1", (plan.boat,)).fetchone()
    if existing is not None:
        return {"hold": hold_dict(existing), "created": False, "already_confirmed": True,
                "connection": None}

    hold_id = insert_hold(db, release, ctx, plan)
    row = db.execute("SELECT * FROM hold WHERE id=?", (hold_id,)).fetchone()
    return {"hold": hold_dict(row), "created": True, "already_confirmed": False,
            "connection": plan.connection.as_dict()}


# ---------------------------------------------------------------------------
# Compatibility aliases for direct domain callers
# ---------------------------------------------------------------------------

confirm_hold = confirm
create_hold = confirm
create_hold_record = insert_hold
revoke_hold = revoke_request
revoke_holds_for_boat = revoke_for_boat
get_active_holds = active_map
active_hold_overrides = active_map
apply_hold_override = apply_override
compute_hold_plan = build_plan
summarize_plan = plan_summary
list_hold_orders = list_holds
register_hold_policy = register_policy
parse_hold_request = parse_confirmation


def hold_options(db, data):
    """Proposal-focused recall, kept here so callers can use the domain module."""
    from . import journeys

    result = journeys.search(db, data)
    proposals = [row["hold"] for row in result.get("journeys", []) if row.get("hold")]
    query = journeys.Query.parse(data)
    return {"release": result["release"], "status": result["status"], "as_of": query.now,
            "proposals": proposals, "journeys": result.get("journeys", []),
            "keys": result.get("keys", []), "suppressed": result.get("suppressed", {})}
