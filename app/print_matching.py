"""Assign prints from the job log to orders by their name.

Bambu Studio names a print job ``<project>_<plate>``, for example
``Desk_Lamp_Front Cover``, or ``<project>_plate_2`` if the plate has no name.
A job that is started from the USB stick also ends with ``.gcode.3mf``. An order
can therefore be recognized if the project or the plate has its name.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum

from orders import STATUS_PRINTED, Order, find_order_by_id, name_match_key, refresh_status


class NameMatch(IntEnum):
    """How sure it is that a print belongs to an order."""

    NONE = 0
    POSSIBLE = 1
    CERTAIN = 2


@dataclass(frozen=True)
class PrintJob:
    """A print from the job log.

    Parameters
    ----------
    key : str
        Identifies the print in the history.
    name : str
        Name that the printer has reported.
    start : str
        Local start time as ``YYYY-MM-DD HH:MM:SS``.
    finished_at : datetime
        End of the print, with time zone.
    succeeded : bool
        False if the print failed or was cancelled.
    grams : float
        Used filament in g.
    cost_eur : float
        Filament and electricity cost in EUR at the current prices.
    cost_is_complete : bool
        False if the price of a spool or the used filament is unknown.
    """

    key: str
    name: str
    start: str
    finished_at: datetime
    succeeded: bool
    grams: float
    cost_eur: float
    cost_is_complete: bool


class PricesUnavailable(Exception):
    """Spoolman does not answer, so the cost of a print cannot be stored."""


class AlreadyAssigned(ValueError):
    """The print belongs to an order already."""


def match_name(order_name: str, print_name: str) -> NameMatch:
    """Compare the name of an order with the name of a print.

    Parameters
    ----------
    order_name, print_name : str
        Names as shown in the UI. Case, punctuation, file suffixes and a trailing
        plate number do not matter.

    Returns
    -------
    NameMatch
        ``CERTAIN`` if both names are equal, or if the print name starts or ends
        with an order name of at least two words. ``POSSIBLE`` if that name is a
        single word, because ``Box`` would also match ``Box_with_text``. A number
        at the end of the print name is allowed in all cases.
    """
    order_words = name_match_key(order_name).split()
    print_words = name_match_key(print_name).split()
    if not order_words:
        return NameMatch.NONE
    variants = [print_words]
    if len(print_words) > 1 and print_words[-1].isdigit():
        variants.append(print_words[:-1])
    if order_words in variants:
        return NameMatch.CERTAIN
    length = len(order_words)
    if any(order_words in (words[:length], words[-length:]) for words in variants):
        return NameMatch.CERTAIN if length > 1 else NameMatch.POSSIBLE
    return NameMatch.NONE


def find_matches(orders: Sequence[Order], jobs: Iterable[PrintJob]) -> list[tuple[Order, PrintJob]]:
    """Find the prints that can be assigned without asking.

    Skips prints that failed, that belong to an order already or that have been
    removed from an order by hand.

    Parameters
    ----------
    orders : sequence of dict
        All stored orders.
    jobs : iterable of PrintJob
        Prints from the job log.

    Returns
    -------
    list of (dict, PrintJob)
        Matching pairs, oldest print first. If several orders match, the longest
        name wins, then the order that is not printed yet. A print that is still
        ambiguous is left out.
    """
    settled_keys = _assigned_keys(orders) | {key for order in orders for key in order.get("rejected_prints", ())}
    matches = []
    for job in sorted(jobs, key=lambda job: job.finished_at):
        if job.succeeded and job.key not in settled_keys:
            order = _find_order(orders, job)
            if order is not None:
                matches.append((order, job))
    return matches


def assign_matches(orders: Sequence[Order], jobs: Iterable[PrintJob]) -> int:
    """Assign all prints from `find_matches` and update the status of the orders.

    Parameters
    ----------
    orders : sequence of dict
        All stored orders. Changed in place.
    jobs : iterable of PrintJob
        Prints from the job log, with their cost.

    Returns
    -------
    int
        Number of assigned prints.
    """
    matches = find_matches(orders, jobs)
    for order, job in matches:
        _append_print(order, job)
    return len(matches)


def assign(orders: Sequence[Order], order_id: str, job: PrintJob) -> None:
    """Assign one print by hand, whatever its name, date or result is.

    Parameters
    ----------
    orders : sequence of dict
        All stored orders. Changed in place.
    order_id : str
        ID of the order.
    job : PrintJob
        Print with its cost.

    Raises
    ------
    KeyError
        If there is no order with this ID.
    AlreadyAssigned
        If the print belongs to an order already.
    """
    order = find_order_by_id(orders, order_id)
    if job.key in _assigned_keys(orders):
        raise AlreadyAssigned(job.key)
    order["rejected_prints"] = [key for key in order.get("rejected_prints", ()) if key != job.key]
    _append_print(order, job)


def remove(orders: Sequence[Order], order_id: str, print_key: str) -> None:
    """Remove a print from an order. It is not assigned automatically again.

    Parameters
    ----------
    orders : sequence of dict
        All stored orders. Changed in place.
    order_id : str
        ID of the order.
    print_key : str
        Key of the print.

    Raises
    ------
    KeyError
        If the order does not exist or does not have this print.
    """
    order = find_order_by_id(orders, order_id)
    remaining = [entry for entry in order.get("prints", ()) if entry["key"] != print_key]
    if len(remaining) == len(order.get("prints", ())):
        raise KeyError(print_key)
    order["prints"] = remaining
    order["rejected_prints"] = [*order.get("rejected_prints", ()), print_key]
    if order.get("status_is_automatic"):
        refresh_status(order)


def list_unassigned(orders: Iterable[Order], jobs: Iterable[PrintJob]) -> list[PrintJob]:
    """Return the prints that belong to no order, newest first.

    Parameters
    ----------
    orders : iterable of dict
        All stored orders, including hidden ones.
    jobs : iterable of PrintJob
        Prints from the job log.

    Returns
    -------
    list of PrintJob
        Successful and failed prints.
    """
    assigned_keys = _assigned_keys(orders)
    return sorted((job for job in jobs if job.key not in assigned_keys), key=lambda job: job.finished_at, reverse=True)


def list_suggestions(order: Order, unassigned_jobs: Iterable[PrintJob]) -> list[PrintJob]:
    """Return the unassigned prints whose name could belong to an order.

    Parameters
    ----------
    order : dict
        A visible order.
    unassigned_jobs : iterable of PrintJob
        Result of `list_unassigned`.

    Returns
    -------
    list of PrintJob
        Successful prints in the given order. Without those that have been
        removed from this order.
    """
    rejected_keys = order.get("rejected_prints", ())
    return [
        job
        for job in unassigned_jobs
        if job.succeeded and job.key not in rejected_keys and _accepts_prints(order, job) and match_name(order["name"], job.name) != NameMatch.NONE
    ]


def _assigned_keys(orders: Iterable[Order]) -> set[str]:
    """Return the keys of all prints that belong to an order."""
    return {entry["key"] for order in orders for entry in order.get("prints", ())}


def _find_order(orders: Iterable[Order], job: PrintJob) -> Order | None:
    """Return the only order that certainly matches best, or None."""
    candidates = [
        (len(name_match_key(order["name"]).split()), order.get("status") != STATUS_PRINTED, order)
        for order in orders
        if _accepts_prints(order, job) and match_name(order["name"], job.name) == NameMatch.CERTAIN
    ]
    if not candidates:
        return None
    best_rank = max(candidate[:2] for candidate in candidates)
    best_orders = [order for *rank, order in candidates if tuple(rank) == best_rank]
    return best_orders[0] if len(best_orders) == 1 else None


def _accepts_prints(order: Order, job: PrintJob) -> bool:
    """Tell whether the order is still active and older than the end of the print."""
    if order.get("deleted") or order.get("hidden") or (order.get("status") == STATUS_PRINTED and order.get("paid")):
        return False
    try:
        return datetime.fromisoformat(order["submitted_at"]) <= job.finished_at
    except (KeyError, TypeError, ValueError):
        return False


def _append_print(order: Order, job: PrintJob) -> None:
    """Store a print with its present cost, which later price changes must not alter."""
    entry = {
        "key": job.key,
        "name": job.name,
        "start": job.start,
        "succeeded": job.succeeded,
        "grams": round(job.grams, 2),
        "cost_eur": round(job.cost_eur, 4),
        "cost_is_complete": job.cost_is_complete,
    }
    order["prints"] = [*order.get("prints", ()), entry]
    refresh_status(order)
