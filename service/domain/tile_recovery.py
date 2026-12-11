"""Compatibility alias module for tile recovery orders (追片单).

The canonical implementation lives in :mod:`service.domain.recovery`; this
module re-exports the planner, persistence handlers and action registry.
"""
from .recovery import (  # noqa: F401
    ACTIONS,
    REPLAY_ACTIONS,
    add_stubs,
    assign_task,
    consistent_parties,
    configure,
    inspect_order,
    inspect_receipt,
    list_orders,
    open_order,
    plan_recovery,
    plan_stubs,
    peel_stub,
    register_late_record,
    replan,
    reveal,
    tree_next_stub,
    tree_resolve_party,
    order_view,
)

__all__ = [
    "ACTIONS", "REPLAY_ACTIONS", "add_stubs", "assign_task",
    "consistent_parties", "configure", "inspect_order", "inspect_receipt",
    "list_orders", "open_order", "order_view", "plan_recovery", "plan_stubs",
    "peel_stub", "register_late_record", "replan", "reveal", "tree_next_stub",
    "tree_resolve_party", "configure",
]
