"""Pure recovery decision for the synthetic refund coordinator."""

from enum import Enum


class Step(Enum):
    RETURN_RECEIPT = "return_receipt"
    RETURN_REJECTION = "return_rejection"
    LOOKUP = "lookup"
    RECONCILE = "reconcile"
    HOLD_LOOKUP = "hold_lookup"
    HOLD_UNKNOWN = "hold_unknown"
    HOLD_RESERVED = "hold_reserved"
    RECHECK_APPROVAL = "recheck_approval"


class Lookup(Enum):
    NOT_READ = "not_read"
    FOUND = "found"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


def recovery_step(*, receipt, unknown, reservation, lookup=Lookup.NOT_READ):
    """Decide what to do, never perform an effect or authorize a refund."""
    if type(reservation) is not int or reservation not in (0, 1, 2):
        raise ValueError("invalid provider reservation state")
    if receipt:
        return Step.RETURN_RECEIPT
    if not unknown and reservation == 2:
        return Step.RETURN_REJECTION
    if lookup is Lookup.NOT_READ:
        return Step.LOOKUP
    if lookup is Lookup.FOUND:
        return Step.RECONCILE
    if lookup is Lookup.UNAVAILABLE:
        return Step.HOLD_LOOKUP
    if lookup is not Lookup.MISSING:
        raise ValueError("invalid provider lookup state")
    if unknown:
        return Step.HOLD_UNKNOWN
    if reservation:
        return Step.HOLD_RESERVED
    return Step.RECHECK_APPROVAL
