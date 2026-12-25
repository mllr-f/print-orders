"""Tests for the amounts per person. All people are invented."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import orders  # noqa: E402
import orders_page  # noqa: E402
from person_summary import UNKNOWN_NAME, PersonSummary, summarize_people  # noqa: E402


def _order(number: int, first_name: str, status: str = "printed", price: float | None = None, **values: object) -> orders.Order:
    """Return a stored order. A higher number means a newer one."""
    order = {"id": f"order-{number}", "submitted_at": f"2026-12-{number:02d}T12:00:00+00:00", "first_name": first_name, "name": f"Order {number}", "status": status, "price_eur": price, "paid": False, "hidden": False, "prints": []}
    return {**order, **values}


def _print(cost: float, complete: bool = True) -> dict[str, object]:
    """Return an assigned print with its cost in EUR."""
    return {"key": f"key-{cost}", "name": "Any", "start": "2026-12-01 10:00:00", "succeeded": True, "grams": 10.0, "cost_eur": cost, "cost_is_complete": complete}


class SummaryTest(unittest.TestCase):
    """Grouping and sums."""

    def _only(self, *stored: orders.Order) -> PersonSummary:
        """Return the summary of the only person."""
        people = summarize_people(stored)
        self.assertEqual(len(people), 1)
        return people[0]

    def test_amounts_are_split_by_status_and_payment(self) -> None:
        person = self._only(_order(1, "Alex", price=1.10), _order(2, "Alex", price=2.20), _order(3, "Alex", "in_progress", 4.0), _order(4, "Alex", "open", 8.0),
                            _order(5, "Alex", price=16.0, paid=True), _order(6, "Alex", "open", 32.0, paid=True))
        self.assertEqual((person.due_eur, person.upcoming_eur, person.paid_eur, person.unpriced), (3.30, 12.0, 48.0, 0))

    def test_every_price_counts_once(self) -> None:
        stored = [_order(i, "Alex", status, i / 100, paid=paid) for i, (status, paid) in enumerate(((s, p) for s in orders.STATUSES for p in (False, True)), start=1)]
        person = self._only(*stored)
        self.assertAlmostEqual(person.due_eur + person.upcoming_eur + person.paid_eur, sum(order["price_eur"] for order in stored))

    def test_cost_of_prints_is_used_without_a_price(self) -> None:
        self.assertEqual(self._only(_order(1, "Alex", prints=[_print(1.234), _print(2.0)])).due_eur, 3.23)
        self.assertEqual(self._only(_order(1, "Alex", price=5.0, prints=[_print(1.234)])).due_eur, 5.0)

    def test_cost_of_parts_is_added_to_the_prints(self) -> None:
        self.assertEqual(self._only(_order(1, "Alex", prints=[_print(1.23)], parts_cost_eur=4.9)).due_eur, 6.13)
        self.assertEqual(self._only(_order(1, "Alex", price=5.0, prints=[_print(1.23)], parts_cost_eur=4.9)).due_eur, 5.0)
        self.assertEqual(self._only(_order(1, "Alex", "open", parts_cost_eur=4.9)).upcoming_eur, 4.9)
        self.assertEqual(self._only(_order(1, "Alex", prints=[_print(1.23)], parts_cost_eur=None)).due_eur, 1.23)

    def test_missing_price_is_counted_but_free_is_not(self) -> None:
        person = self._only(_order(1, "Alex"), _order(2, "Alex", price=0.0), _order(3, "Alex", "open"), _order(4, "Alex", paid=True))
        self.assertEqual((person.due_eur, person.unpriced), (0, 1))

    def test_spellings_of_a_name(self) -> None:
        person = self._only(_order(1, "alex"), _order(2, " Alex "), _order(3, "ALEX"))
        self.assertEqual((person.name, [order["id"] for order in person.orders]), ("ALEX", ["order-3", "order-2", "order-1"]))
        self.assertEqual(len(summarize_people([_order(1, "Alex"), _order(2, "Alexa"), _order(3, "Alex B")])), 3)
        self.assertEqual(self._only(_order(1, "  ")).name, UNKNOWN_NAME)

    def test_hidden_and_deleted_orders(self) -> None:
        self.assertEqual(self._only(_order(1, "Alex", price=3.0, hidden=True)).due_eur, 3.0)
        self.assertEqual(summarize_people([_order(1, "Alex", "open", 3.0, hidden=True), {"id": "order-2", "name": "", "deleted": True}]), [])

    def test_highest_due_amount_first(self) -> None:
        people = summarize_people([_order(1, "Kim", "open", 99.0), _order(2, "Alex", price=1.0), _order(3, "Sam", price=2.0), _order(4, "Bo", "open")])
        self.assertEqual([person.name for person in people], ["Sam", "Alex", "Kim", "Bo"])


class RenderTest(unittest.TestCase):
    """HTML of the section."""

    def _page(self, *stored: orders.Order, show_hidden: bool = False) -> str:
        """Render the orders tab."""
        return orders_page.render_orders_page(stored, show_hidden)

    def test_section_shows_the_amounts(self) -> None:
        page = self._page(_order(1, "Alex", price=1.5), _order(2, "Alex", "open", 9.0), _order(3, "Kim", price=2.5, paid=True), _order(4, "Kim"))
        for text in ("Pro Person (2)", "· 1,50 € zu zahlen", "9,00 € noch nicht gedruckt", "2,50 € bezahlt", "1 ohne Preis", 'href="#order-1"'):
            with self.subTest(text=text):
                self.assertIn(text, page)

    def test_section_is_missing_without_orders(self) -> None:
        self.assertNotIn("Pro Person", self._page())
        self.assertNotIn("Pro Person", self._page(_order(1, "Alex", hidden=True), show_hidden=True))

    def test_hidden_order_is_marked_and_not_linked(self) -> None:
        page = self._page(_order(1, "Alex", price=1.5, hidden=True))
        self.assertIn("(ausgeblendet)", page)
        self.assertNotIn('href="#order-1"', page)

    def test_incomplete_cost_is_marked(self) -> None:
        self.assertEqual(self._page(_order(1, "Alex", prints=[_print(1.0, complete=False)])).count("⚠️"), 4)
        self.assertNotIn("⚠️", self._page(_order(1, "Alex", price=1.0)))

    def test_parts_without_a_print_are_marked_only_if_printed(self) -> None:
        self.assertIn("⚠️", self._page(_order(1, "Alex", parts_cost_eur=4.9)))
        for order in (_order(1, "Alex", "open", parts_cost_eur=4.9), _order(1, "Alex"), _order(1, "Alex", parts_cost_eur=4.9, prints=[_print(1.0)])):
            with self.subTest(order=order):
                self.assertNotIn("⚠️", self._page(order))

    def test_pay_button_covers_exactly_the_due_orders(self) -> None:
        page = self._page(_order(1, "Alex", price=1.5), _order(2, "Alex", hidden=True), _order(3, "Alex", "open", 9.0), _order(4, "Alex", price=2.0, paid=True))
        form = page.split('action="/orders/pay"')[1].split("</form>")[0]
        self.assertIn("2 gedruckte Aufträge von Alex (1,50 €) als bezahlt markieren? Ohne Preis: 1.", form)
        self.assertEqual([number for number in range(1, 5) if f'value="order-{number}"' in form], [1, 2])
        self.assertNotIn("/orders/pay", self._page(_order(1, "Alex", "open", 9.0), _order(2, "Alex", price=2.0, paid=True)))

    def test_names_are_escaped(self) -> None:
        attack = '"><script>alert(1)</script>'
        page = self._page(_order(1, attack, name=attack, price=1.0))
        self.assertNotIn("<script>alert", page)
        self.assertNotIn('"><script', page)


if __name__ == "__main__":
    unittest.main()
