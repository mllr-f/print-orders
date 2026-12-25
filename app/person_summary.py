"""Sum up for every person what is due and what has been paid."""

from collections.abc import Iterable
from dataclasses import dataclass

from orders import STATUS_PRINTED, Order, order_price

UNKNOWN_NAME = "Ohne Namen"


@dataclass(frozen=True)
class PersonSummary:
    """Orders and amounts of one person.

    Parameters
    ----------
    key : str
        Lower case first name that all spellings have in common.
    name : str
        First name as written in the newest order.
    orders : tuple of dict
        The orders that count, newest first.
    due_eur : float
        Price of the printed orders that are not paid, in EUR.
    upcoming_eur : float
        Price known so far of the unpaid orders that are not printed yet, in EUR.
    paid_eur : float
        Price of the paid orders, in EUR.
    unpriced : int
        Number of printed and unpaid orders without a price. They are missing in
        `due_eur`.
    """

    key: str
    name: str
    orders: tuple[Order, ...]
    due_eur: float
    upcoming_eur: float
    paid_eur: float
    unpriced: int


def summarize_people(orders: Iterable[Order]) -> list[PersonSummary]:
    """Group orders by first name and add up their prices.

    Upper and lower case and additional spaces do not matter. Two people with the
    same first name cannot be told apart.

    Parameters
    ----------
    orders : iterable of dict
        Stored orders. Hidden ones only count if they are printed, because the
        others have been given up. Deleted ones never count.

    Returns
    -------
    list of PersonSummary
        People with the highest due amount first, then by upcoming amount and name.
    """
    groups: dict[str, list[Order]] = {}
    for order in sorted(orders, key=lambda order: order.get("submitted_at", ""), reverse=True):
        if order.get("deleted") or (order.get("hidden") and order.get("status") != STATUS_PRINTED):
            continue
        groups.setdefault(_person_key(order), []).append(order)
    people = [_summarize(key, group) for key, group in groups.items()]
    return sorted(people, key=lambda person: (-person.due_eur, -person.unpriced, -person.upcoming_eur, person.key))


def _person_key(order: Order) -> str:
    """Return the first name without differences in case and spaces."""
    return " ".join(str(order.get("first_name", "")).split()).casefold()


def _summarize(key: str, group: list[Order]) -> PersonSummary:
    """Add up the orders of one person, given with the newest one first."""
    unpaid = [order for order in group if not order.get("paid")]
    printed = [order for order in unpaid if order.get("status") == STATUS_PRINTED]
    return PersonSummary(
        key=key,
        name=" ".join(str(group[0].get("first_name", "")).split()) or UNKNOWN_NAME,
        orders=tuple(group),
        due_eur=_total(printed),
        upcoming_eur=_total(order for order in unpaid if order.get("status") != STATUS_PRINTED),
        paid_eur=_total(order for order in group if order.get("paid")),
        unpriced=sum(1 for order in printed if order_price(order) is None),
    )


def _total(orders: Iterable[Order]) -> float:
    """Add up the known prices in EUR."""
    return round(sum(order_price(order) or 0.0 for order in orders), 2)
