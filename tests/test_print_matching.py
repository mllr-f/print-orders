"""Tests for the assignment of prints to orders. All names are invented."""

import json
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import history_server  # noqa: E402
import orders  # noqa: E402
import print_matching  # noqa: E402
from print_matching import NameMatch, PrintJob  # noqa: E402
from test_orders_page import HttpServerTestCase, _request  # noqa: E402

# Order number 1 of `_request` has been submitted at this time.
SUBMITTED_AT = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SPOOLS = {1: {"per_g": 0.02, "label": "#1", "has_price": True, "short": "#1", "color": ""}, 2: {"per_g": 0.0, "label": "#2", "has_price": False, "short": "#2", "color": ""}}


def _job(name: str, hours: float = 1, **values: object) -> PrintJob:
    """Return a successful print that ended some hours after the first order."""
    job = PrintJob(key=f"{hours}|{name}", name=name, start="2026-12-01 13:00:00", finished_at=SUBMITTED_AT + timedelta(hours=hours), succeeded=True, grams=50.0, cost_eur=1.234, cost_is_complete=True)
    return replace(job, **values)


def _orders(*names: str) -> list[orders.Order]:
    """Return new orders with these names, all submitted at the same time."""
    used: set[str] = set()
    return [orders._new_order(_request(1, id=f"order-{number}", requested_name=name), used) for number, name in enumerate(names)]


class MatchNameTest(unittest.TestCase):
    """Rules for comparing names."""

    def test_names_as_reported_by_the_printer(self) -> None:
        for print_name in ("Desk_Lamp_Front Cover", "Desk_Lamp_plate_2", "Desk_Lamp_plate_2.gcode.3mf", "Desk_Lamp_Foot.gcode.3mf", "Desk Lamp", "desk-lamp 3", "Some_Model_Desk Lamp", "Some_Model_Desk Lamp 12"):
            with self.subTest(print_name=print_name):
                self.assertEqual(print_matching.match_name("Desk Lamp", print_name), NameMatch.CERTAIN)

    def test_other_names(self) -> None:
        for print_name in ("Desk", "Lamp_Desk", "My_Desk_Lamp_Foot", "Desk_Lamps", "Desktop_Lamp", "", "???"):
            with self.subTest(print_name=print_name):
                self.assertEqual(print_matching.match_name("Desk Lamp", print_name), NameMatch.NONE)
        self.assertEqual(print_matching.match_name("", "Desk_Lamp"), NameMatch.NONE)

    def test_single_word_is_only_certain_if_equal(self) -> None:
        for print_name, expected in {"Box": NameMatch.CERTAIN, "box_plate_1.gcode.3mf": NameMatch.CERTAIN, "Box 2": NameMatch.CERTAIN,
                                     "Box_with_text": NameMatch.POSSIBLE, "Tool_Box": NameMatch.POSSIBLE, "Boxes": NameMatch.NONE}.items():
            with self.subTest(print_name=print_name):
                self.assertEqual(print_matching.match_name("Box", print_name), expected)


class FindMatchesTest(unittest.TestCase):
    """Selection of the order."""

    def _matched(self, stored: list[orders.Order], *jobs: PrintJob) -> list[tuple[str, str]]:
        """Return pairs of order name and print name."""
        return [(order["name"], job.name) for order, job in print_matching.find_matches(stored, jobs)]

    def test_all_plates_of_a_project(self) -> None:
        jobs = [_job("Desk_Lamp_Head", 3), _job("Desk_Lamp_Foot", 1), _job("Other_Model", 2)]
        self.assertEqual(self._matched(_orders("Desk Lamp"), *jobs), [("Desk Lamp", "Desk_Lamp_Foot"), ("Desk Lamp", "Desk_Lamp_Head")])

    def test_longest_name_wins(self) -> None:
        stored = _orders("Desk Lamp", "Desk Lamp 2")
        self.assertEqual(self._matched(stored, _job("Desk_Lamp_2_Head"), _job("Desk_Lamp_Head", 2)), [("Desk Lamp 2", "Desk_Lamp_2_Head"), ("Desk Lamp", "Desk_Lamp_Head")])

    def test_ambiguous_print_is_left_out(self) -> None:
        stored = _orders("Desk Lamp", "Red Foot")
        job = _job("Desk_Lamp_Red Foot")
        self.assertEqual(self._matched(stored, job), [])
        self.assertEqual([len(print_matching.list_suggestions(order, [job])) for order in stored], [1, 1])
        stored[0]["status"] = orders.STATUS_PRINTED
        self.assertEqual(self._matched(stored, job), [("Red Foot", "Desk_Lamp_Red Foot")])

    def test_prints_and_orders_that_do_not_count(self) -> None:
        good = _job("Desk_Lamp")
        self.assertEqual(self._matched(_orders("Desk Lamp"), _job("Desk_Lamp", hours=-0.1)), [])
        self.assertEqual(self._matched(_orders("Desk Lamp"), _job("Desk_Lamp", hours=0)), [("Desk Lamp", "Desk_Lamp")])
        self.assertEqual(self._matched(_orders("Desk Lamp"), replace(good, succeeded=False)), [])
        for changes in ({"hidden": True}, {"deleted": True}, {"status": "printed", "paid": True}, {"rejected_prints": [good.key]}, {"submitted_at": "unknown"}, {"prints": [{"key": good.key}]}):
            with self.subTest(changes=changes):
                stored = _orders("Desk Lamp")
                stored[0].update(changes)
                self.assertEqual(self._matched(stored, good), [])
        # Deleted orders are stored without most of the keys.
        self.assertEqual(self._matched([{"id": "order-1", "name": "", "deleted": True}], good), [])


class StatusAndPriceTest(unittest.TestCase):
    """Effects of assigned prints on an order."""

    def setUp(self) -> None:
        self.stored = _orders("Desk Lamp")
        self.order = self.stored[0]

    def _state(self) -> tuple[str, float | None]:
        """Return status and price."""
        return self.order["status"], orders.order_price(self.order)

    def test_one_print_completes_the_order(self) -> None:
        self.assertEqual(self._state(), ("open", None))
        self.assertEqual(print_matching.assign_matches(self.stored, [_job("Desk_Lamp")]), 1)
        self.assertEqual(self._state(), ("printed", 1.23))
        self.assertEqual(print_matching.assign_matches(self.stored, [_job("Desk_Lamp")]), 0)
        # Further plates only add their cost: 2 * 1.234 EUR
        print_matching.assign_matches(self.stored, [_job("Desk_Lamp_Foot", 2)])
        self.assertEqual(self._state(), ("printed", 2.47))

    def test_several_prints_needed(self) -> None:
        self.order["prints_needed"] = 2
        print_matching.assign_matches(self.stored, [_job("Desk_Lamp_Foot")])
        self.assertEqual(self._state(), ("in_progress", 1.23))
        # A failed print can be charged, but it does not complete the order.
        print_matching.assign(self.stored, "order-0", _job("Desk_Lamp_Head", 2, succeeded=False))
        self.assertEqual(self._state(), ("in_progress", 2.47))
        print_matching.assign_matches(self.stored, [_job("Desk_Lamp_Head", 3)])
        self.assertEqual(self._state(), ("printed", 3.70))

    def test_price_entered_by_hand_wins(self) -> None:
        self.order["price_eur"] = 0.0
        print_matching.assign_matches(self.stored, [_job("Desk_Lamp")])
        self.assertEqual(self._state(), ("printed", 0.0))

    def test_removing_restores_an_automatic_status(self) -> None:
        job = _job("Desk_Lamp")
        print_matching.assign_matches(self.stored, [job])
        print_matching.remove(self.stored, "order-0", job.key)
        self.assertEqual(self._state(), ("open", None))
        self.assertEqual(print_matching.assign_matches(self.stored, [job]), 0)
        self.assertEqual(print_matching.list_suggestions(self.order, [job]), [])
        with self.assertRaises(KeyError):
            print_matching.remove(self.stored, "order-0", job.key)
        print_matching.assign(self.stored, "order-0", job)
        self.assertEqual((self._state(), self.order["rejected_prints"]), (("printed", 1.23), []))

    def test_status_set_by_hand_is_kept(self) -> None:
        self.order.update(status="printed", prints_needed=5)
        job = _job("Desk_Lamp")
        print_matching.assign_matches(self.stored, [job])
        self.assertEqual(self._state(), ("printed", 1.23))
        print_matching.remove(self.stored, "order-0", job.key)
        self.assertEqual(self._state(), ("printed", None))

    def test_print_belongs_to_one_order(self) -> None:
        stored = _orders("Desk Lamp", "Tool Box")
        print_matching.assign(stored, "order-0", _job("Any"))
        with self.assertRaises(print_matching.AlreadyAssigned):
            print_matching.assign(stored, "order-1", _job("Any"))
        with self.assertRaises(KeyError):
            print_matching.assign(stored, "order-9", _job("Other"))

    def test_order_from_an_older_version(self) -> None:
        del self.order["prints_needed"]
        print_matching.assign_matches(self.stored, [_job("Desk_Lamp")])
        self.assertEqual(self._state(), ("printed", 1.23))


class HttpAssignmentTest(HttpServerTestCase):
    """The whole way from the job log to the page. Order 1 is called ``Order 1``."""

    def setUp(self) -> None:
        super().setUp()
        self.fetch_spools.return_value = SPOOLS

    def _log(self, *names: str, end: str = "FINISH", spool: int = 1) -> None:
        """Append prints of one hour and 50 g to the job log, one per day."""
        path = Path(history_server.JOBS_PATH)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        for name in names:
            day = f"2027-01-{len(lines) + 1:02d}"
            lines.append(json.dumps({"start": f"{day} 10:00:00", "done_at": f"{day} 11:00:00", "name": name, "end": end, "used": [{"spool": spool, "g": 50}]}))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _order(self) -> orders.Order:
        """Return the first stored order."""
        return self.store.load()[0]

    def test_matching_print_completes_the_order(self) -> None:
        self._log("Order_1_Foot", "Something else")
        page = self.get("/orders")
        entry = self._order()["prints"][0]
        # 50 g * 0.02 EUR/g + 1 h * 0.12 kW * 0.30 EUR/kWh = 1.036 EUR
        self.assertEqual((entry["name"], entry["grams"], entry["cost_eur"], entry["cost_is_complete"]), ("Order_1_Foot", 50, 1.036, True))
        self.assertEqual((self._order()["status"], self._order()["price_eur"]), ("printed", None))
        self.assertIn("auto 1,04", page)
        self.assertNotIn("Order_1_Foot</option>", page)
        # A later price change does not alter the stored cost.
        self.fetch_spools.return_value = {1: {**SPOOLS[1], "per_g": 9.0}}
        self.get("/orders")
        self.assertEqual(self._order()["prints"], [entry])

    def test_spoolman_is_only_asked_if_needed(self) -> None:
        self._log("Something else")
        self.get("/orders")
        self.fetch_spools.assert_not_called()

    def test_nothing_is_assigned_without_prices(self) -> None:
        self._log("Order_1")
        self.fetch_spools.return_value = {}
        with self.assertLogs(level="WARNING"):
            page = self.get("/orders")
        self.assertIn("passender Druck?", page)
        self.assertEqual(self._order()["prints"], [])
        with self.assertLogs(level="WARNING"):
            _, page = self.post("/orders/assign", order_id="order-1", print_key="2027-01-01 10:00:00|Order_1")
        self.assertIn("Spoolman antwortet nicht", page)
        self.fetch_spools.return_value = SPOOLS
        self.get("/orders")
        self.assertEqual(self._order()["status"], "printed")

    def test_missing_spool_price_is_marked(self) -> None:
        self._log("Order_1", spool=2)
        self.assertIn("⚠️", self.get("/orders"))
        self.assertFalse(self._order()["prints"][0]["cost_is_complete"])

    def test_assign_and_remove_by_hand(self) -> None:
        self._log("Something else")
        key = "2027-01-01 10:00:00|Something else"
        self.post("/orders/assign", order_id="order-1", print_key=key)
        self.assertEqual((self._order()["status"], len(self._order()["prints"])), ("printed", 1))
        for print_key in (key, "unknown", ""):
            with self.subTest(print_key=print_key):
                self.assertIn("kann nicht zugeordnet werden", self.post("/orders/assign", order_id="order-1", print_key=print_key)[1])
        self.post("/orders/remove-print", order_id="order-1", print_key=key)
        self.assertEqual((self._order()["status"], self._order()["prints"]), ("open", []))

    def test_number_of_prints_can_be_changed_later(self) -> None:
        self._log("Order_1_Foot")
        self.get("/orders")
        form = {"order_id": "order-1", "name": "Order 1", "first_name": "Alex", "price": ""}
        self.post("/orders/update", **form, status="printed", prints_needed="2")
        self.assertEqual(self._order()["status"], "in_progress")
        self.assertIn("1 von 2 gedruckt", self.get("/orders"))
        self._log("Order_1_Head")
        self.get("/")
        self.assertEqual((self._order()["status"], len(self._order()["prints"])), ("printed", 2))
        self.post("/orders/update", **form, status="open", prints_needed="2")
        self.get("/orders")
        self.assertEqual(self._order()["status"], "open")
        for value in ("0", "100", "x"):
            with self.subTest(value=value):
                self.assertIn("nötigen Drucke", self.post("/orders/update", **form, status="open", prints_needed=value)[1])
        # Browsers send an emptied field, but the server drops it and keeps the number.
        self.post("/orders/update", **form, status="open", prints_needed="")
        self.assertEqual(self._order()["prints_needed"], 2)

    def test_renamed_order_finds_its_print(self) -> None:
        self._log("Garden_Gnome_Hat")
        self.get("/orders")
        self.post("/orders/update", order_id="order-1", name="Garden Gnome", first_name="Alex", status="open", price="", prints_needed="1")
        self.assertEqual(self._order()["status"], "printed")

    def test_print_names_are_escaped(self) -> None:
        self._log('Order_1_"><script>alert(1)</script>', 'Other"><script>alert(1)</script>')
        page = self.get("/orders")
        self.assertEqual(len(self._order()["prints"]), 1)
        self.assertNotIn("<script>alert", page)

    def test_reset_history_keeps_the_cost(self) -> None:
        self._log("Order_1")
        self.get("/orders")
        self.post("/reset")
        self.assertIn("1,04 €", self.get("/orders"))

    def test_damaged_order_file_does_not_break_the_history(self) -> None:
        self._log("Order_1")
        self.path.write_text("{", encoding="utf-8")
        with self.assertLogs(level="ERROR"):
            self.assertIn("Order_1", self.get("/"))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{")


if __name__ == "__main__":
    unittest.main()
