"""Sailing operations and dispatcher queries."""
from . import holds, journeys, notices, timetable, transfers


def configure(db):
    definitions = timetable.DDL + notices.DDL + transfers.DDL + holds.DDL
    for statement in definitions:
        db.execute(statement)
    timetable.migrate(db)
    transfers.migrate(db)


def new_schedule(db, data):
    release, created = timetable.create(db, data["label"])
    return {"release": release, "created": created}


def upload_schedule(db, data):
    return timetable.add_rows(db, data["release"], data["sailings"])


def activate_schedule(db, data):
    return timetable.publish(db, data["release"], data.get("expected_active"))


def operating_notices(db, data):
    if not isinstance(data.get("notices"), list) or not 1 <= len(data["notices"]) <= 500:
        raise ValueError("Notice feed expects 1–500 entries")
    applied, rejected = [], []
    for offset, notice in enumerate(data["notices"]):
        try:
            applied.append(notices.put(db, notice))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
    return {"receipts": applied, "rejected": rejected, "applied": sum(x["accepted"] for x in applied),
            "watermark": notices.feed_watermark(db)}


def notice_history(db, data):
    return {"boat": data["boat"], "notices": notices.history(db, data["boat"], data.get("limit", 20))}


def set_transfer_rule(db, data):
    rule = transfers.register(db, data)
    return {"port": rule.port, "version": rule.version, "minimum": rule.minimum,
            "latest_departure": rule.latest_departure}


def transfer_rules(db, data):
    port = timetable.name(data["port"])
    current = transfers.rule_for(db, port)
    return {"port": port, "version": current.version, "history": transfers.history(db, port), "windows": transfers.policy_limits(current)}


def operating_summary(db, data):
    release = timetable.active_release(db)
    coverage = timetable.corridors(db, release) if release else []
    return {"active_release": release, "corridors": coverage, "notices": notices.feed_watermark(db)}


def inspect_departure(db, data):
    release = timetable.active_release(db)
    if not release:
        return {"release": None, "sailings": []}
    origin = timetable.name(data["origin"])
    now = timetable.minute(data["now"])
    window = timetable.minute(data.get("window", 120), limit=360)
    max_age = timetable.minute(data.get("notice_max_age", 90), limit=360)
    planned = timetable.departures(db, release, origin, max(0, now - 360), now + window)
    snapshot = notices.snapshot(db)
    hold_map = holds.active_map(db)
    visible = []
    blocked = []
    for sailing in planned:
        live, reason = notices.effective(sailing, snapshot, now, max_age)
        if reason:
            if sailing.dep >= now:
                blocked.append({"sailing": sailing.boat, "reason": reason})
        else:
            hold_row = hold_map.get(live.leg.boat)
            if hold_row is not None:
                live = holds.apply_override(live, hold_row)
            if now <= live.dep <= now + window:
                row = journeys.leg_result(live)
                if hold_row is not None:
                    row["held"] = True
                    row["hold"] = holds.hold_dict(hold_row)
                visible.append(row)
    visible.sort(key=lambda row: (row["departure"], row["sailing"]))
    return {"release": release, "sailings": visible, "blocked": blocked}


def explain_connection(db, data):
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")
    now = timetable.minute(data["now"])
    accessible = data.get("accessible", False)
    if type(accessible) is not bool:
        raise ValueError("Accessible option must be a boolean")
    origin, via = (timetable.name(data[k]) for k in ("origin", "via"))
    ids = [timetable.name(data[k]) for k in ("first", "second")]
    planned = []
    for port, boat in zip((origin, via), ids):
        choices = timetable.departures(db, release, port, max(0, now - 360), now + 720)
        leg = next((row for row in choices if row.boat == boat), None)
        if leg is None:
            raise ValueError(f"Sailing {boat} not found at {port}")
        planned.append(leg)
    snapshot = notices.snapshot(db)
    hold_map = holds.active_map(db)
    live = []
    active_holds = []
    for leg in planned:
        effective, blockage = notices.effective(leg, snapshot, now, 90)
        if blockage:
            return {"eligible": False, "reason": blockage, "sailing": leg.boat, "release": release}
        hold_row = hold_map.get(effective.leg.boat)
        if hold_row is not None:
            effective = holds.apply_override(effective, hold_row)
            active_holds.append(holds.hold_dict(hold_row))
        if effective.dep < now:
            return {"eligible": False, "reason": "departed", "sailing": leg.boat, "release": release}
        live.append(effective)
    rule = transfers.rule_for(db, via)
    estimate, reason = transfers.estimate(*live, rule, accessible)
    projections = []
    if estimate is not None:
        projections = transfers.projected_windows(
            rule, estimate, accessible,
            live[0].leg.carrier == live[1].leg.carrier, data.get("delay_samples", []),
        )
    return {"eligible": estimate is not None, "reason": reason, "release": release,
            "rule_version": rule.version, "transfer": estimate.as_dict() if estimate else None,
            "delay_projection": projections,
            "hold": active_holds[-1] if active_holds else None,
            "holds": active_holds}


def bulletin(db, data):
    release = timetable.active_release(db)
    result = notices.timing_alerts(db, data["now"], data.get("notice_max_age", 90))
    result["release"] = release
    sailings = data.get("sailings", [])
    result["selected_sequences"] = notices.notice_versions(db, sailings)
    return result


def schedule_diff(db, data):
    left, right = data["previous_release"], data["candidate_release"]
    previous = timetable.release_manifest(db, left)
    candidate = timetable.release_manifest(db, right)
    added = sorted(candidate.keys() - previous.keys())
    removed = sorted(previous.keys() - candidate.keys())
    shared = candidate.keys() & previous.keys()
    modified = sorted(key for key in shared if previous[key] != candidate[key])
    return {"previous_release": left, "candidate_release": right, "added": added,
            "removed": removed, "modified": modified, "unchanged": len(shared) - len(modified)}


def confirm_hold(db, data):
    """Place a confirmed vessel hold; reads afterwards use the confirmed times."""
    outcome = holds.confirm(db, data)
    hold = outcome.get("hold") or {}
    alternatives = []
    if hold.get("status") == "confirmed" and hold.get("origin") and hold.get("destination"):
        # Re-run the联程 recall over the committed snapshot to surface other
        # sailings (别班) the counter can offer when this hold is not enough.
        try:
            recalled = journeys.search(db, {
                "origin": hold["origin"], "destination": hold["destination"],
                "now": hold["now"], "accessible": hold.get("accessible", False),
                "notice_max_age": data.get("notice_max_age", 90),
                **({"latest_departure": hold["latest_departure"]}
                   if hold.get("latest_departure") is not None else {}),
            })
            own_key = f'{hold.get("first_boat")}/{hold.get("boat")}'
            alternatives = [
                {"key": row["key"], "departure": row["departure"], "arrival": row["arrival"],
                 "cost": row["cost"], "hold": row.get("hold")}
                for row in recalled.get("journeys", []) if row["key"] != own_key
            ][:5]
        except (ValueError, KeyError, TypeError):
            alternatives = []
    outcome["alternatives"] = alternatives
    return outcome


def list_holds(db, data):
    return holds.list_holds(db, data)


def hold_history(db, data):
    return holds.hold_history(db, data)


def revoke_hold(db, data):
    return holds.revoke_request(db, data)


def set_hold_policy(db, data):
    return holds.register_policy(db, data)


def hold_options(db, data):
    """Rank the same联程 recall but focus on dock-authorized hold proposals."""
    result = journeys.search(db, data)
    proposals = [row["hold"] for row in result.get("journeys", []) if row.get("hold")]
    query = journeys.Query.parse(data)
    return {"release": result["release"], "status": result["status"], "as_of": query.now,
            "proposals": proposals, "journeys": result.get("journeys", []),
            "keys": result.get("keys", []), "suppressed": result.get("suppressed", {}),
            "notices": result.get("notices", {})}


HOLD_CONFIRM_ACTIONS = (
    "confirm-hold", "hold", "hold-connection", "confirm-connection",
    "create-hold", "create-vessel-hold", "confirm-vessel-hold", "place-hold",
    "request-hold", "hold-sailing", "vessel-hold", "schedule-hold", "reserve-hold",
    "confirm-connection-hold",
)
HOLD_LIST_ACTIONS = ("list-holds", "holds", "hold-list", "hold-orders")
HOLD_REVOKE_ACTIONS = ("revoke-hold", "cancel-hold", "release-hold")
HOLD_POLICY_ACTIONS = ("set-hold-policy", "set-hold-rule")
HOLD_OPTIONS_ACTIONS = ("hold-options", "hold-proposals", "find-holds", "plan-holds")

ACTIONS = {
    "create-schedule": new_schedule, "upload-schedule": upload_schedule,
    "publish-schedule": activate_schedule, "ingest-notices": operating_notices,
    "notice-history": notice_history, "set-transfer-rule": set_transfer_rule,
    "transfer-rules": transfer_rules, "operating-summary": operating_summary,
    "departures": inspect_departure, "departure-board": inspect_departure,
    "inspect-departure": inspect_departure,
    "explain-connection": explain_connection,
    "find-journeys": journeys.search, "search-journeys": journeys.search,
    "bulletin": bulletin,
    "compare-schedules": schedule_diff, "first-per-corridor": journeys.first_departure_per_corridor,
    **{name: confirm_hold for name in HOLD_CONFIRM_ACTIONS},
    **{name: list_holds for name in HOLD_LIST_ACTIONS},
    "hold-history": hold_history,
    **{name: revoke_hold for name in HOLD_REVOKE_ACTIONS},
    **{name: set_hold_policy for name in HOLD_POLICY_ACTIONS},
    **{name: hold_options for name in HOLD_OPTIONS_ACTIONS},
}

# Hold orders are safe to retry with an Idempotency-Key: the receipt stores
# the first committed response and concurrent duplicates replay it.
REPLAY_ACTIONS = frozenset(
    (*HOLD_CONFIRM_ACTIONS, *HOLD_REVOKE_ACTIONS, *HOLD_POLICY_ACTIONS)
)
