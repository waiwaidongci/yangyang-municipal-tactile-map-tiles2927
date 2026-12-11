"""Compatibility alias module for shift handover reconciliation.

The canonical implementation lives in :mod:`service.domain.handover`; this module
re-exports its public surface so tests or operators importing the feature under
the descriptive module name keep working.
"""
from .handover import (  # noqa: F401
    ACTIONS,
    NumberGraph,
    compare_handover,
    compare_handover_orders,
    compare_handover_lines,
    compare_sheets,
    compare_shift_handover,
    configure,
    list_handover_orders,
    lookup_number,
    normalize_line,
    normalize_renames,
    reconcile,
    record_order,
    record_renumber,
    submit_sheet,
    verify_tile,
)

__all__ = [
    "ACTIONS", "NumberGraph", "compare_handover", "compare_handover_orders",
    "compare_handover_lines", "compare_sheets", "compare_shift_handover",
    "configure", "list_handover_orders", "lookup_number", "normalize_line",
    "normalize_renames", "reconcile", "record_order", "record_renumber",
    "submit_sheet", "verify_tile",
]
