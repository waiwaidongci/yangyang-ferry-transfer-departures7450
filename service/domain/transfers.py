"""Dock-specific connection windows and missed-transfer risk."""
from dataclasses import dataclass
from math import exp

from .timetable import minute, name

DDL = (
    """CREATE TABLE IF NOT EXISTS transfer_policy (
        port TEXT NOT NULL, version INTEGER NOT NULL, minimum INTEGER NOT NULL,
        accessible_extra INTEGER NOT NULL, carrier_extra INTEGER NOT NULL,
        maximum INTEGER NOT NULL, dispersion INTEGER NOT NULL,
        latest_departure INTEGER,
        PRIMARY KEY(port,version)
    )""",
)


def migrate(db):
    """Add the dock latest-departure column to databases created before holds."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(transfer_policy)")}
    if "latest_departure" not in columns:
        db.execute("ALTER TABLE transfer_policy ADD COLUMN latest_departure INTEGER")


@dataclass(frozen=True)
class Rule:
    port: str
    version: int
    minimum: int
    accessible_extra: int
    carrier_extra: int
    maximum: int
    dispersion: int
    latest_departure: int | None = None

    @classmethod
    def parse(cls, data, version):
        port = name(data["port"])
        minimum = minute(data.get("minimum", 15), limit=120)
        accessible_extra = minute(data.get("accessible_extra", 0), limit=120)
        carrier_extra = minute(data.get("carrier_extra", 0), limit=120)
        maximum = minute(data.get("maximum", 180), limit=360)
        dispersion = minute(data.get("dispersion", 10), limit=90)
        if dispersion < 1:
            raise ValueError("Dispersion must be positive")
        if maximum < minimum + accessible_extra + carrier_extra:
            raise ValueError("Maximum layover must accommodate the longest transfer")
        latest = data.get("latest_departure", data.get("latest_departure_time"))
        if latest is not None:
            latest = minute(latest, limit=2879)
        return cls(port, version, minimum, accessible_extra, carrier_extra, maximum,
                   dispersion, latest)

    def minimum_for(self, accessible, same_carrier):
        return self.minimum + self.accessible_extra * accessible + self.carrier_extra * (not same_carrier)

    def record(self):
        return (self.port, self.version, self.minimum, self.accessible_extra,
                self.carrier_extra, self.maximum, self.dispersion, self.latest_departure)


def rule_for(db, port):
    row = db.execute(
        "SELECT * FROM transfer_policy WHERE port=? ORDER BY version DESC LIMIT 1", (port,)
    ).fetchone()
    if row is None:
        return Rule(port, 0, 18, 10, 5, 180, 12)
    values = tuple(row)
    if len(values) >= 8:
        return Rule(*values[:7], latest_departure=values[7])
    return Rule(*values[:7])


def register(db, data):
    port = name(data["port"])
    current = rule_for(db, port)
    expected = data.get("expected_version", 0)
    if type(expected) is not int or expected != current.version:
        raise ValueError("Connection rule changed since it was last read")
    candidate = Rule.parse(data, current.version + 1)
    db.execute(
        """INSERT INTO transfer_policy
           (port,version,minimum,accessible_extra,carrier_extra,maximum,dispersion,
            latest_departure) VALUES(?,?,?,?,?,?,?,?)""",
        candidate.record(),
    )
    return candidate


@dataclass(frozen=True)
class Transfer:
    port: str
    rule_version: int
    layover: int
    minimum: int
    slack: int
    missed_risk: float
    confidence: str

    def as_dict(self):
        return {"port": self.port, "rule_version": self.rule_version, "layover": self.layover,
                "minimum": self.minimum, "slack": self.slack, "missed_risk": self.missed_risk,
                "confidence": self.confidence}


def estimate(first, second, rule, accessible):
    if first.leg.arrival_port != rule.port or second.leg.departure_port != rule.port:
        raise ValueError("Sailings do not join at the requested dock")
    if first.leg.boat == second.leg.boat:
        raise ValueError("A sailing cannot connect to itself")
    layover = second.dep - first.arr
    minimum = rule.minimum_for(accessible, first.leg.carrier == second.leg.carrier)
    slack = layover - minimum
    if slack < 0:
        return None, "insufficient_layover"
    if layover > rule.maximum:
        return None, "excessive_layover"
    degraded = set(first.reasons + second.reasons) & {
        "schedule_only", "future_notice", "stale_notice", "invalid_timing"
    }
    scale = rule.dispersion * (1.5 if degraded else 1.0)
    risk = round(1 / (1 + exp(slack / scale)), 5)
    confidence = "schedule_estimate" if degraded else "live_estimate"
    return Transfer(rule.port, rule.version, layover, minimum, slack, risk, confidence), None


def history(db, port):
    port = name(port)
    return [dict(row) for row in db.execute(
        """SELECT version,minimum,accessible_extra,carrier_extra,maximum,dispersion,
                  latest_departure
           FROM transfer_policy WHERE port=? ORDER BY version DESC""",
        (port,),
    )]


def connection_cost(first_dep, final_arr, transfer, risk_weight):
    if final_arr < first_dep:
        raise ValueError("Arrival precedes departure")
    duration = final_arr - first_dep
    if transfer is None:
        return float(duration)
    return round(duration + risk_weight * transfer.missed_risk, 5)


def revised_slack(rule, connection, accessible, same_carrier, minutes_late):
    delay = minute(minutes_late, limit=360)
    wait = connection.layover - delay
    minimum = rule.minimum_for(accessible, same_carrier)
    return {
        "slide": delay,
        "remaining_layover": wait,
        "minimum": minimum,
        "within_window": minimum <= wait <= rule.maximum,
        "margin": wait - minimum,
    }


def projected_windows(rule, connection, accessible, same_carrier, delays):
    if not isinstance(delays, list) or len(delays) > 20:
        raise ValueError("Supply up to 20 delay samples")
    minutes = sorted({minute(item, limit=360) for item in delays})
    return [
        revised_slack(rule, connection, accessible, same_carrier, value)
        for value in minutes
    ]


def policy_limits(rule):
    return {
        "standard": rule.minimum,
        "accessible": rule.minimum_for(True, True),
        "cross_carrier": rule.minimum_for(False, False),
        "cross_carrier_accessible": rule.minimum_for(True, False),
        "maximum": rule.maximum,
        "latest_departure": rule.latest_departure,
    }
