"""Bounded direct and one-transfer recall over a consistent live snapshot."""
from collections import Counter
from dataclasses import dataclass
from math import isfinite

from . import holds, notices, timetable, transfers


@dataclass(frozen=True)
class Query:
    origin: str
    destination: str
    now: int
    horizon: int
    accessible: bool
    max_age: int
    maximum_risk: float
    limit: int
    hold_cap: int | None = None
    downstream: tuple = ()

    @classmethod
    def parse(cls, data):
        origin = timetable.name(data["origin"])
        destination = timetable.name(data["destination"])
        if origin == destination:
            raise ValueError("Origin and destination must differ")
        now = timetable.minute(data["now"])
        horizon = timetable.minute(data.get("horizon", 300), limit=720)
        if not horizon:
            raise ValueError("Horizon must be positive")
        accessible = data.get("accessible", False)
        if type(accessible) is not bool:
            raise ValueError("Accessible option must be a boolean")
        max_age = timetable.minute(data.get("notice_max_age", 90), limit=360)
        maximum_risk = data.get("maximum_risk", 0.5)
        if (type(maximum_risk) not in (int, float) or not isfinite(maximum_risk)
                or not 0 <= maximum_risk <= 1):
            raise ValueError("Maximum risk must be between 0 and 1")
        limit = data.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 40:
            raise ValueError("Limit must be between 1 and 40")
        hold_cap = data.get("latest_departure")
        if hold_cap is not None:
            hold_cap = timetable.minute(hold_cap, limit=2879)
        downstream = holds.parse_downstream(
            data.get("confirmed_next", data.get("next")))
        return cls(origin, destination, now, horizon, accessible, max_age, maximum_risk,
                   limit, hold_cap, downstream)


def leg_result(value):
    return {"sailing": value.leg.boat, "origin": value.leg.departure_port,
            "destination": value.leg.arrival_port, "departure": value.dep,
            "arrival": value.arr, "notice_sequence": value.sequence,
            "timing_reasons": list(value.reasons)}


def itinerary(first, second=None, connection=None, hold=None):
    legs = [leg_result(first)]
    if second:
        legs.append(leg_result(second))
    final = second or first
    row = {
        "key": "/".join(row["sailing"] for row in legs), "legs": legs,
        "departure": first.dep, "arrival": final.arr,
        "cost": transfers.connection_cost(first.dep, final.arr, connection, 75),
        "transfer": connection.as_dict() if connection else None,
    }
    if hold is not None:
        row["held"] = True
        row["hold"] = hold
    return row


class Recall:
    def __init__(self, db, release, request):
        self.db = db
        self.release = release
        self.request = request
        self.events = notices.snapshot(db)
        self.rejected = Counter()
        self.connections = {}
        self.holds = holds.active_map(db)

    def port_legs(self, port, low, high):
        """Effective legs in the SQL fetch window, hold overlays applied.

        The fetch extends 360 minutes before ``low`` so a connecting sailing
        whose scheduled departure has already passed relative to a late first
        leg can still be evaluated as a dock-authorized hold.
        """
        key = ("legs", port, low, high)
        if key not in self.connections:
            live = []
            for leg in timetable.departures(self.db, self.release, port, max(0, low - 360), high):
                effective, reason = notices.effective(leg, self.events, self.request.now,
                                                      self.request.max_age)
                if reason:
                    self.rejected[reason] += 1
                else:
                    hold_row = self.holds.get(leg.boat)
                    if hold_row is not None:
                        effective = holds.apply_override(effective, hold_row)
                    live.append(effective)
            self.connections[key] = live
        return self.connections[key]

    def options(self, port, low, high):
        key = (port, low, high)
        if key not in self.connections:
            self.connections[key] = [
                value for value in self.port_legs(port, low, high)
                if low <= value.dep <= high
            ]
        return self.connections[key]

    def _hold_candidate(self, first, second, rule):
        """Build a held variant for a connection the normal window misses."""
        port = first.leg.arrival_port
        cap = holds.cap_for(self.db, port, second.leg, self.request.hold_cap)
        plan, reason, _detail = holds.build_plan(
            self.db, first, second, rule, self.request.accessible,
            cap=cap, now=self.request.now, max_age=self.request.max_age,
            refs=self.request.downstream)
        if plan is None:
            if reason in (holds.REASON_BEYOND_CAP, holds.REASON_DOWNSTREAM,
                          "hold_ineligible", "insufficient_layover",
                          "excessive_layover"):
                self.rejected[reason] += 1
            # No dock cap configured: holding is not authorized; stay silent so
            # the established recall output is unchanged.
            return None
        if plan.connection.missed_risk > self.request.maximum_risk:
            self.rejected["risk_ceiling"] += 1
            return None
        summary = holds.plan_summary(plan, "proposed")
        return itinerary(first, plan.held_second, plan.connection, summary)

    def connect(self, first):
        port = first.leg.arrival_port
        rule = transfers.rule_for(self.db, port)
        end = min(self.request.now + self.request.horizon, first.arr + rule.maximum)
        for second in self.port_legs(port, first.arr, end):
            if second.leg.arrival_port != self.request.destination:
                continue
            hold_row = self.holds.get(second.leg.boat)
            if second.dep < first.arr:
                # Scheduled departure is before the late first arrival: the
                # connection only exists if the dock can hold this feeder.
                # A boat already under a confirmed hold keeps its confirmed
                # times and never gets a competing proposal.
                if hold_row is None:
                    held = self._hold_candidate(first, second, rule)
                    if held is not None:
                        yield held
                else:
                    self.rejected["insufficient_layover"] += 1
                continue
            connection, rejected = transfers.estimate(first, second, rule, self.request.accessible)
            if rejected:
                self.rejected[rejected] += 1
                if rejected == "insufficient_layover" and hold_row is None:
                    held = self._hold_candidate(first, second, rule)
                    if held is not None:
                        yield held
                continue
            if connection.missed_risk > self.request.maximum_risk:
                self.rejected["risk_ceiling"] += 1
                continue
            hold_info = holds.hold_dict(hold_row) if hold_row is not None else None
            yield itinerary(first, second, connection, hold_info)

    def candidates(self):
        start = self.request.now
        for first in self.options(self.request.origin, start, start + self.request.horizon):
            if first.leg.arrival_port == self.request.destination:
                yield itinerary(first)
            else:
                yield from self.connect(first)


def search(db, data):
    request = Query.parse(data)
    release = timetable.active_release(db)
    if release is None:
        return {"release": None, "status": "schedule_unavailable", "journeys": [], "keys": [],
                "notices": notices.feed_watermark(db), "suppressed": {}}
    recall = Recall(db, release, request)
    ranked = sorted(recall.candidates(), key=lambda row: (row["cost"], row["arrival"], row["key"]))
    chosen = ranked[:request.limit]
    return {"release": release, "status": "ok" if chosen else "no_service", "journeys": chosen,
            "keys": [row["key"] for row in chosen], "notices": notices.feed_watermark(db),
            "suppressed": dict(recall.rejected)}


def first_departure_per_corridor(db, data):
    """List the earliest current departure along each observed route."""
    query = Query.parse(data)
    release = timetable.active_release(db)
    if release is None:
        return {"release": None, "corridors": {}}
    recall = Recall(db, release, query)
    corridor = {}
    options = recall.options(query.origin, query.now, query.now + query.horizon)
    for option in sorted(options, key=lambda value: (value.dep, value.leg.boat)):
        arrival_port = option.leg.arrival_port
        if arrival_port not in corridor:
            corridor[arrival_port] = leg_result(option)
    return {"release": release, "corridors": corridor, "suppressed": dict(recall.rejected)}
