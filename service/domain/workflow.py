"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, handover, inventory, observations, recovery
from . import tile_layout as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    handover.configure(db)
    recovery.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


ACTIONS = {
    "stage-tactile-map-stock": stage,
    "publish-tactile-map-stock": inventory.publish,
    "measure-tile-inspections": record,
    "recall-tactile-map-layout": recommend,
    "release-map-layout": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    # Shift handover comparison with renumber-chain reconciliation.
    **handover.ACTIONS,
    # Tile recovery orders, stub planning and retrieval tasks.
    **recovery.ACTIONS,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = set(recovery.REPLAY_ACTIONS)
