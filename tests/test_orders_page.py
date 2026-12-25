"""Tests for the orders tab, including the HTTP routes. All orders are invented."""

import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import history_server  # noqa: E402
import orders  # noqa: E402
import orders_page  # noqa: E402

FORM = {"name": "Dragon", "first_name": "Alex", "status": "open", "price": ""}


def _request(number: int, **values: object) -> orders.Order:
    """Return an imported request."""
    request = {"id": f"order-{number}", "submitted_at": f"2026-12-{number:02d}T12:00:00+00:00", "requested_name": f"Order {number}", "first_name": "Alex",
               "model_link": "", "description": "", "color_material": "", "quantity": 1, "note": ""}
    return {**request, **values}


class FormTest(unittest.TestCase):
    """Validation of edited values."""

    def test_prices(self) -> None:
        for text, expected in {"": None, "2,50": 2.5, "2.5": 2.5, "3": 3.0, " 0 € ": 0.0}.items():
            with self.subTest(text=text):
                self.assertEqual(orders.parse_order_form({**FORM, "price": text})["price_eur"], expected)
        for text in ("-1", "abc", "1,234", "nan", "inf", "1e3", "99999", "1.000,00"):
            with self.subTest(text=text), self.assertRaises(orders.InvalidOrderInput) as caught:
                orders.parse_order_form({**FORM, "price": text})
            self.assertEqual(caught.exception.field, "price")

    def test_other_fields(self) -> None:
        self.assertTrue(orders.parse_order_form({**FORM, "paid": "on"})["paid"])
        self.assertFalse(orders.parse_order_form(FORM)["paid"])
        for field, value in (("name", " ?? "), ("first_name", " "), ("status", "done")):
            with self.subTest(field=field), self.assertRaises(orders.InvalidOrderInput) as caught:
                orders.parse_order_form({**FORM, field: value})
            self.assertEqual(caught.exception.field, field)

    def test_extra_parts(self) -> None:
        values = orders.parse_order_form({**FORM, "extra_parts": "  Lamp kit,\n 4 screws ", "parts_to_order": "on"})
        self.assertEqual((values["extra_parts"], values["parts_to_order"]), ("Lamp kit, 4 screws", True))
        values = orders.parse_order_form({**FORM, "extra_parts": "x" * 999})
        self.assertEqual((len(values["extra_parts"]), values["parts_to_order"]), (orders.MAX_PARTS_LENGTH, False))

    def test_cost_of_parts(self) -> None:
        for text, expected in {"": None, "4,90": 4.9, "0": 0.0}.items():
            with self.subTest(text=text):
                self.assertEqual(orders.parse_order_form({**FORM, "parts_cost": text})["parts_cost_eur"], expected)
        for text in ("-1", "abc", "99999"):
            with self.subTest(text=text), self.assertRaises(orders.InvalidOrderInput) as caught:
                orders.parse_order_form({**FORM, "price": "1", "parts_cost": text})
            self.assertEqual(caught.exception.field, "parts_cost")

    def test_every_error_has_a_text(self) -> None:
        self.assertLessEqual({"name", "first_name", "status", "price", "parts_cost", "prints_needed", "missing", "storage"}, set(orders_page.ERROR_TEXTS))


class RenderTest(unittest.TestCase):
    """HTML of the page."""

    def _page(self, *requests: orders.Order, **options: object) -> str:
        """Render requests as new orders."""
        used: set[str] = set()
        return orders_page.render_orders_page([orders._new_order(r, used) for r in requests], **{"show_hidden": False, **options})

    def test_input_from_the_form_is_escaped(self) -> None:
        attack = '"><script>alert(1)</script>'
        page = self._page(_request(1, requested_name="x" + attack, first_name=attack, model_link="https://example.org/" + attack, description=attack, color_material=attack, note=attack))
        self.assertNotIn("<script>alert", page)
        self.assertNotIn('"><script', page)

    def test_only_web_links_are_clickable(self) -> None:
        for link in ("javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "http://[broken", "no link", "example.org:alert(1)"):
            with self.subTest(link=link):
                self.assertNotIn("href=\"" + link[:8], self._page(_request(1, model_link=link)))
        self.assertIn('href="https://makerworld.com/en/models/1"', self._page(_request(1, model_link="makerworld.com/en/models/1")))
        page = self._page(_request(1, model_link="https://www.printables.com/model/1-a", note="see https://example.org/?a=1&b=2 thanks"))
        self.assertIn('href="https://www.printables.com/model/1-a" target="_blank" rel="noopener noreferrer">Modell auf printables.com', page)
        self.assertIn('href="https://example.org/?a=1&amp;b=2"', page)

    def test_order_without_new_fields_is_shown(self) -> None:
        order = orders._new_order(_request(1), set())
        del order["extra_parts"], order["parts_to_order"], order["description"]
        self.assertIn("Order 1", orders_page.render_orders_page([order], show_hidden=False))

    def test_printed_group_is_closed_and_shows_unpaid(self) -> None:
        printed = [{**orders._new_order(_request(n), set()), "status": "printed", "paid": n == 1} for n in (1, 2, 3)]
        page = orders_page.render_orders_page(printed, show_hidden=False)
        self.assertIn('data-key="group:printed"><summary>Gedruckt (3) <span class="muted">· 2 nicht bezahlt', page)
        self.assertEqual(page.count('class="order printed paid"'), 1)

    def test_closed_order_shows_the_short_facts(self) -> None:
        order = {**orders._new_order(_request(1, color_material="red, PLA", quantity=3), set()), "price_eur": 2.5, "parts_to_order": True, "paid": True}
        page = orders_page.render_orders_page([order], show_hidden=False)
        summary = page.split('data-key="order:order-1">')[1].split("</summary>")[0]
        for text in ("Order 1", "Alex · 3 Stück · red, PLA", "2,50 €", "noch bestellen", "bezahlt"):
            self.assertIn(text, summary)

    def test_opened_order_shows_quantity_and_material(self) -> None:
        page = self._page(_request(1, color_material="red, PLA", quantity=3), _request(2))
        self.assertIn("Stückzahl: <strong>3</strong>", page)
        self.assertEqual(page.count("Farbe / Material: "), 1)
        self.assertIn("Farbe / Material: <strong>red, PLA</strong>", page)

    def test_empty_error_and_unknown_error(self) -> None:
        self.assertIn("Noch keine Aufträge", self._page())
        self.assertIn("Der Preis ist ungültig", self._page(error="price"))
        self.assertNotIn('class="error"', self._page(error="<b>x</b>"))


class HttpServerTestCase(unittest.TestCase):
    """Starts the server with two invented orders in a temporary folder."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "orders.json"
        self.store = orders.OrderStore(self.path)
        self.store.add_new([_request(1), _request(2)])
        for name, value in {"ORDER_STORE": self.store, "JOBS_PATH": str(Path(folder.name) / "jobs.jsonl"), "SETTINGS_PATH": str(Path(folder.name) / "s.json"),
                            "PROJECTS_PATH": str(Path(folder.name) / "p.json"), "HIDDEN_PATH": str(Path(folder.name) / "h.json")}.items():
            patcher = mock.patch.object(history_server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        spools = mock.patch.object(history_server, "fetch_spools", return_value={})
        self.fetch_spools = spools.start()
        self.addCleanup(spools.stop)
        server = history_server.create_server(("127.0.0.1", 0))
        self.address = server.server_address
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def get(self, path: str) -> str:
        """Return a page."""
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return response.read().decode("utf-8")

    def post(self, path: str, **form: str) -> tuple[str, str]:
        """Post a form and return the final URL without host and the page."""
        with urllib.request.urlopen(self.base + path, urllib.parse.urlencode(form).encode(), timeout=5) as response:
            return response.url.removeprefix(self.base), response.read().decode("utf-8")


class HttpTest(HttpServerTestCase):
    """Routes of the running server."""

    def test_edit_order(self) -> None:
        self.post("/orders/update", order_id="order-1", name="Order: 2", first_name="Kim", status="in_progress", price="2,50", paid="on")
        first, second = self.store.load()
        self.assertEqual((first["name"], first["first_name"], first["status"], first["price_eur"], first["paid"]), ("Order 2 2", "Kim", "in_progress", 2.5, True))
        self.assertEqual((second["name"], second["status"]), ("Order 2", "open"))
        self.post("/orders/update", order_id="order-1", name="Order 2 2", first_name="Kim", status="printed", price="")
        first = self.store.load()[0]
        self.assertEqual((first["name"], first["price_eur"], first["paid"]), ("Order 2 2", None, False))
        self.assertIn("Aufträge (1)", self.get("/orders"))

    def test_rejected_changes_store_nothing(self) -> None:
        before = self.path.read_bytes()
        url, page = self.post("/orders/update", order_id="order-1", **{**FORM, "price": "x"})
        self.assertTrue(url.startswith("/orders?error=price"))
        self.assertIn("Der Preis ist ungültig", page)
        self.assertIn("gibt es nicht mehr", self.post("/orders/update", order_id="order-9\r\nX: 1", **FORM)[1])
        self.assertEqual(self.path.read_bytes(), before)

    def test_hide_and_restore(self) -> None:
        self.post("/orders/hide", order_id="order-1")
        self.assertNotIn("Order 1", self.get("/orders"))
        self.assertIn("Order 1", self.get("/orders?hidden=1"))
        self.assertEqual(self.store.add_new([_request(1)]), 0)
        self.post("/orders/restore", order_id="order-1")
        self.assertIn("Order 1", self.get("/orders"))

    def test_delete_keeps_only_the_id_of_imported_orders(self) -> None:
        manual_id = self.store.create({key: value for key, value in _request(3).items() if key not in ("id", "submitted_at")})
        for order_id in ("order-1", manual_id):
            self.post("/orders/hide", order_id=order_id)
            url, page = self.post("/orders/delete", order_id=order_id)
            self.assertEqual(url, "/orders?hidden=1")
            self.assertNotIn(order_id, page)
        self.assertEqual([order["id"] for order in self.store.load()], ["order-2"])
        content = self.path.read_text(encoding="utf-8")
        self.assertNotIn(manual_id, content)
        self.assertEqual(content.count("Alex"), 1)
        self.assertEqual(self.store.add_new([_request(1)]), 0)
        self.assertEqual([order["id"] for order in self.store.load()], ["order-2"])
        self.assertIn("gibt es nicht mehr", self.post("/orders/restore", order_id="order-1")[1])

    def test_visible_order_cannot_be_deleted(self) -> None:
        before = self.path.read_bytes()
        self.assertIn("error=missing", self.post("/orders/delete", order_id="order-1")[0])
        self.assertEqual(self.path.read_bytes(), before)

    def test_changes_from_other_websites_are_rejected(self) -> None:
        log = Path(history_server.JOBS_PATH)
        log.write_text("{}\n", encoding="utf-8")
        before = self.path.read_bytes()
        own_origin = self.base
        foreign = ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"}, {"Origin": own_origin, "Sec-Fetch-Site": "cross-site"},
                   {"Sec-Fetch-Site": "same-site"})
        for headers in foreign:
            for path in ("/reset", "/delete", "/orders/hide", "/orders/new"):
                with self.subTest(headers=headers, path=path), self.assertLogs(level="WARNING"), self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(urllib.request.Request(self.base + path, b"order_id=order-1&first_name=x&quantity=1", headers), timeout=5)
                self.assertEqual(caught.exception.code, 403)
                caught.exception.close()
        self.assertEqual((log.read_text(encoding="utf-8"), self.path.read_bytes()), ("{}\n", before))
        for headers in ({"Origin": own_origin}, {"Origin": own_origin, "Sec-Fetch-Site": "same-origin"}, {}):
            with self.subTest(headers=headers):
                self.store.update("order-1", {"hidden": False})
                urllib.request.urlopen(urllib.request.Request(self.base + "/orders/hide", b"order_id=order-1", headers), timeout=5).close()
                self.assertTrue(self.store.load()[0]["hidden"])

    def test_import_problems_are_shown(self) -> None:
        self.assertNotIn('class="notice"', self.get("/orders"))
        for status, text in ((orders.ImportStatus(failed=True), "fehlgeschlagen"), (orders.ImportStatus(waiting=7), "7 weitere Anfragen warten"),
                             (orders.ImportStatus(waiting=7, list_is_full=True), "200 Aufträge nicht erledigt")):
            self.store.import_status = status
            self.assertIn(text, self.get("/orders"))

    def test_pay_several_orders(self) -> None:
        self.store.add_new([_request(number) for number in range(3, 6)])
        for order_id, changes in {"order-1": {"status": "printed", "hidden": True}, "order-2": {"status": "printed"}, "order-3": {"status": "in_progress"}, "order-4": {"status": "printed"}}.items():
            self.store.update(order_id, changes)
        body = urllib.parse.urlencode([("order_id", order_id) for order_id in ("order-1", "order-2", "order-3", "unknown")]).encode()
        for _ in range(2):
            with urllib.request.urlopen(self.base + "/orders/pay", body, timeout=5) as response:
                self.assertEqual(response.url, self.base + "/orders")
            self.assertEqual([order["paid"] for order in self.store.load()], [True, True, False, False, False])
        self.assertEqual(self.post("/orders/pay")[0], "/orders")

    def test_idle_connection_does_not_block_others(self) -> None:
        with socket.create_connection(self.address, timeout=5):
            self.assertIn("Order 1", self.get("/orders"))

    def test_parallel_changes_are_all_stored(self) -> None:
        keys = [f"2026-12-01 10:00:{second:02d}|Print" for second in range(20)]
        threads = [threading.Thread(target=self.post, args=("/delete",), kwargs={"job_key": key}) for key in keys]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(history_server.load_hidden_jobs(), set(keys))

    def test_orders_page_does_not_need_spoolman(self) -> None:
        self.get("/orders")
        self.fetch_spools.assert_not_called()

    def test_damaged_file_breaks_neither_page(self) -> None:
        self.path.write_text("[{", encoding="utf-8")
        with self.assertLogs(level="ERROR"):
            self.assertIn("Auftragsdatei kann nicht gelesen", self.get("/orders"))
            self.assertIn("Druckkosten-Historie", self.get("/"))
            self.assertIn("error=storage", self.post("/orders/hide", order_id="order-1")[0])
        self.assertEqual(self.path.read_text(encoding="utf-8"), "[{")


if __name__ == "__main__":
    unittest.main()
