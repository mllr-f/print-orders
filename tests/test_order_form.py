"""Tests for entering and editing orders by hand. All orders are invented."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import orders  # noqa: E402
import test_orders_page  # noqa: E402

DETAILS = {"name": "Lamp", "first_name": "Kim", "quantity": "2", "model_link": "", "description": "", "color_material": "", "note": ""}


class OrderFormTest(test_orders_page.HttpServerTestCase):
    """Routes of the running server."""

    def test_create_order(self) -> None:
        self.assertIn('<option value="Alex">', self.get("/orders/new"))
        url, page = self.post("/orders/new", **{**DETAILS, "description": "First line\r\nSecond line", "color_material": "red, PLA", "note": "soon", "extra_parts": "4 screws", "parts_to_order": "on"})
        self.assertEqual(url, "/orders")
        self.assertIn("Lamp", page)
        order = self.store.load()[-1]
        self.assertRegex(order["id"], r"^manual-[0-9a-f]{16}$")
        self.assertEqual((order["name"], order["first_name"], order["quantity"], order["status"]), ("Lamp", "Kim", 2, "open"))
        self.assertEqual((order["description"], order["color_material"], order["note"]), ("First line\nSecond line", "red, PLA", "soon"))
        self.assertEqual((order["extra_parts"], order["parts_to_order"]), ("4 screws", True))
        self.assertEqual(set(order), set(self.store.load()[0]))

    def test_name_is_optional_and_unique(self) -> None:
        self.post("/orders/new", **{**DETAILS, "name": "", "model_link": "makerworld.com/en/models/1-cute-dragon"})
        self.post("/orders/new", **{**DETAILS, "name": ""})
        self.post("/orders/new", **{**DETAILS, "name": "order 1"})
        self.assertEqual([order["name"] for order in self.store.load()[2:]], ["Cute Dragon", "Auftrag Kim", "order 1 2"])

    def test_rejected_input_is_kept(self) -> None:
        before = self.path.read_bytes()
        for field, value, message in (("first_name", " ", "Vorname"), ("quantity", "0", "Anzahl"), ("quantity", "x", "Anzahl"),
                                      ("model_link", "javascript:alert(1)", "Link ist ungültig"), ("name", "??", "Auftragsname")):
            with self.subTest(field=field, value=value):
                _, page = self.post("/orders/new", **{**DETAILS, "note": 'keep "this" <b>', field: value})
                self.assertIn('role="alert"', page)
                self.assertIn(message, page)
                self.assertIn("keep &quot;this&quot; &lt;b&gt;</textarea>", page)
        self.assertEqual(self.path.read_bytes(), before)

    def test_edit_keeps_local_state(self) -> None:
        self.store.update("order-1", {"status": "printed", "price_eur": 2.5, "paid": True, "extra_parts": "screws", "parts_cost_eur": 4.9})
        page = self.get("/orders/edit?id=order-1")
        self.assertIn('name="name" value="Order 1"', page)
        self.assertIn('name="extra_parts" value="screws"', page)
        self.assertIn('name="parts_cost" value="4,90"', page)
        self.post("/orders/edit", order_id="order-1", **{**DETAILS, "name": "Order 1", "model_link": "https://example.org/a", "extra_parts": "screws"})
        order = self.store.load()[0]
        self.assertEqual((order["name"], order["model_link"], order["quantity"]), ("Order 1", "https://example.org/a", 2))
        self.assertEqual((order["status"], order["price_eur"], order["paid"], order["extra_parts"]), ("printed", 2.5, True, "screws"))
        self.assertNotIn("requested_name", order)
        self.assertEqual(len(self.store.load()), 2)

    def test_unknown_order(self) -> None:
        self.assertIn("gibt es nicht mehr", self.get("/orders/edit?id=order-9"))
        self.assertIn("gibt es nicht mehr", self.post("/orders/edit", order_id="order-9", **DETAILS)[1])

    def test_web_link(self) -> None:
        self.assertEqual(orders.web_link("makerworld.com/a"), "https://makerworld.com/a")
        self.assertEqual(orders.web_link("http://example.org"), "http://example.org")
        for link in ("", "javascript:alert(1)", "//example.org", "http://", "http://[broken", "some text"):
            with self.subTest(link=link):
                self.assertEqual(orders.web_link(link), "")


if __name__ == "__main__":
    unittest.main()
