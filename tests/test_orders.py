"""Tests for the order import. All orders are invented."""

import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import orders  # noqa: E402

HEADER = "order_id,submitted_at,first_name,order_name,model_link,color_material,quantity,note"
DRAGON_LINK = "https://makerworld.com/en/models/1234567-cute-dragon?from=search#profileId-1"


def _csv(*rows: str, header: str = HEADER) -> str:
    """Join a header and rows the way Google does."""
    return "\r\n".join((header, *rows))


class ParseTest(unittest.TestCase):
    """CSV text to requests."""

    def test_reads_columns_by_name(self) -> None:
        text = _csv('5,"black, PLA",order-1,2026-12-24T12:29:28.793Z,Alex,https://example.org/a',
                    header="quantity,color_material,order_id,submitted_at,first_name,model_link")
        request = orders.parse_orders_csv(text)[0]
        self.assertEqual(request["quantity"], 5)
        self.assertEqual(request["color_material"], "black, PLA")
        self.assertEqual(request["submitted_at"], "2026-12-24T12:29:28+00:00")
        self.assertEqual((request["note"], request["requested_name"]), ("", ""))

    def test_error_page_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "order_id"):
            orders.parse_orders_csv("<!DOCTYPE html><html></html>")
        with self.assertRaises(ValueError):
            orders.parse_orders_csv("")

    def test_invalid_rows_are_skipped(self) -> None:
        good = "order-1,2026-12-24T12:00:00Z,Alex,,https://example.org/a,,1,"
        text = _csv(good, ",2026-12-24T12:00:00Z,A,,l,,1,", "order-2,yesterday,A,,l,,1,", "order-3,2026-12-24T12:00:00,A,,l,,1,",
                    "order-4,2026-12-24T12:00:00Z,A,,l,,0,", "order-5,2026-12-24T12:00:00Z,A,,l,,1.5,", "order-6")
        with self.assertLogs("orders", "WARNING") as logs:
            self.assertEqual([r["id"] for r in orders.parse_orders_csv(text)], ["order-1"])
        self.assertEqual(len(logs.output), 6)

    def test_request_without_link(self) -> None:
        text = _csv('order-1,2026-12-24T12:00:00Z,Alex,,"Halter, 5 cm",1',
                    header="order_id,submitted_at,first_name,model_link,description,quantity")
        request = orders.parse_orders_csv(text)[0]
        self.assertEqual((request["model_link"], request["description"]), ("", "Halter, 5 cm"))

    def test_formula_guard_is_removed(self) -> None:
        text = _csv('order-1,2026-12-24T12:00:00Z,Alex,,https://example.org/a,,1," =1+1"')
        self.assertEqual(orders.parse_orders_csv(text)[0]["note"], "=1+1")


class NameTest(unittest.TestCase):
    """Order names and their comparison with print names."""

    def test_name_from_link(self) -> None:
        cases = {
            DRAGON_LINK: "Cute Dragon",
            "https://www.printables.com/model/3161-3d-benchy/files": "3d Benchy",
            "https://cults3d.com/en/3d-model/game/small-castle": "Small Castle",
            "https://www.dropbox.com/scl/fi/a1b2C3/Phone_Holder.stl?rlkey=x&dl=0": "Phone Holder",
            "https://www.thingiverse.com/thing:763622": "",
            "https://makerworld.com/en/models/1234567": "",
            "https://drive.google.com/file/d/1AbC-dEf_123xyz/view?usp=sharing": "",
            "https://example.org": "",
            "http://[broken": "",
        }
        for link, expected in cases.items():
            with self.subTest(link=link):
                self.assertEqual(orders.name_from_link(link), expected)

    def test_print_names_match_order_name(self) -> None:
        key = orders.name_match_key("Tree: Größe M")
        for print_name in ("Tree_ Größe M.3mf", "tree größe m", "Tree_Größe_M_plate_2", "Tree Größe M.gcode.3mf", "Tree  Gro\u0308ße M"):
            with self.subTest(print_name=print_name):
                self.assertEqual(orders.name_match_key(print_name), key)
        for print_name in ("Tree Größe L", "Tree Größe M 2", "Tree"):
            with self.subTest(print_name=print_name):
                self.assertNotEqual(orders.name_match_key(print_name), key)


class StoreTest(unittest.TestCase):
    """Local order file."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "orders.json"
        self.store = orders.OrderStore(self.path)

    def _add(self, *rows: str) -> int:
        """Import rows and return the number of new orders."""
        return self.store.add_new(orders.parse_orders_csv(_csv(*rows)))

    def test_name_priority_and_uniqueness(self) -> None:
        self._add(f"order-1,2026-12-24T12:00:00Z,Alex,Mein Drache,{DRAGON_LINK},,1,",
                  f"order-2,2026-12-24T12:00:00Z,Kim,,{DRAGON_LINK},,1,",
                  f"order-3,2026-12-24T12:00:00Z,Kim,cute_dragon,{DRAGON_LINK},,1,",
                  "order-4,2026-12-24T12:00:00Z,Kim,???,https://www.thingiverse.com/thing:1,,1,",
                  "order-5,2026-12-24T12:00:00Z,Kim,,https://www.thingiverse.com/thing:2,,1,",
                  "order-6,2026-12-24T12:00:00Z,Alex,,,,1,")
        names = [order["name"] for order in self.store.load()]
        self.assertEqual(names, ["Mein Drache", "Cute Dragon", "cute_dragon 2", "Auftrag Kim", "Auftrag Kim 2", "Auftrag Alex"])

    def test_long_names_stay_short_and_unique(self) -> None:
        long_name = "Very long name of a model with many extra words"
        self._add(*(f"order-{i},2026-12-24T12:00:00Z,Kim,{long_name},l,,1," for i in range(12)), f"order-x,2026-12-24T12:00:00Z,Kim,{'a' * 60},l,,1,")
        names = [order["name"] for order in self.store.load()]
        self.assertEqual(len(set(names)), 13)
        self.assertLessEqual(max(map(len, names)), orders.MAX_NAME_LENGTH)
        self.assertEqual(names[0], "Very long name of a model with many")

    def test_repeated_import_keeps_local_changes(self) -> None:
        row = f"order-1,2026-12-24T12:00:00Z,Alex,,{DRAGON_LINK},,1,"
        self.assertEqual(self._add(row, row), 1)
        stored = self.store.load()
        stored[0].update(status="printed", price_eur=2.5, name="Other")
        self.path.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(self._add(row), 0)
        self.assertEqual(self.store.load(), stored)

    def test_damaged_file_is_not_overwritten(self) -> None:
        for content in ('[{"id": "order-1"', '{"id": 1}', "[1]"):
            with self.subTest(content=content):
                self.path.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self._add(f"order-1,2026-12-24T12:00:00Z,Alex,,{DRAGON_LINK},,1,")
                self.assertEqual(self.path.read_text(encoding="utf-8"), content)

    def test_locked_file_is_retried(self) -> None:
        row = f"order-1,2026-12-24T12:00:00Z,Alex,,{DRAGON_LINK},,1,"
        real_replace = orders.os.replace
        with mock.patch.object(orders, "REPLACE_PAUSE", 0):
            with mock.patch.object(orders.os, "replace", side_effect=PermissionError("locked")), self.assertRaises(PermissionError):
                self._add(row)
            self.assertEqual(self.store.load(), [])
            outcomes = iter([PermissionError("locked"), None])

            def replace_on_second_try(source: Path, target: Path) -> None:
                """Fail once like a locked file, then replace it."""
                error = next(outcomes)
                if error:
                    raise error
                real_replace(source, target)

            with mock.patch.object(orders.os, "replace", side_effect=replace_on_second_try):
                self.assertEqual(self._add(row), 1)
        self.assertEqual(len(self.store.load()), 1)

    def test_failed_fetch_changes_nothing_and_hides_link(self) -> None:
        self._add(f"order-1,2026-12-24T12:00:00Z,Alex,,{DRAGON_LINK},,1,")
        before = self.path.read_bytes()
        failures = (urllib.error.URLError("no route"), TimeoutError("timed out"), ValueError("too large"), RuntimeError("unknown"))
        for failure in failures:
            with self.subTest(failure=failure), mock.patch.object(orders, "fetch_csv", side_effect=failure):
                with self.assertLogs("orders", "WARNING") as logs:
                    orders.import_once(self.store, "https://secret.example/csv")
                self.assertNotIn("secret.example", "".join(logs.output))
        self.assertEqual(self.path.read_bytes(), before)

    def _import(self, first: int, count: int) -> int:
        """Import invented requests with consecutive numbers."""
        rows = (f"order-{i},2026-12-24T12:00:00Z,Alex,Order {i},l,,1," for i in range(first, first + count))
        with mock.patch.object(orders, "fetch_csv", return_value=_csv(*rows)):
            before = len(self.store.load())
            orders.import_once(self.store, "https://example.org/csv")
        return len(self.store.load()) - before

    def test_import_limit_per_run(self) -> None:
        self.assertEqual(self._import(0, 5), 5)
        self.assertEqual(self.store.import_status, orders.ImportStatus())
        with self.assertLogs("orders", "WARNING"):
            self.assertEqual(self._import(0, 50), 20)
        self.assertEqual(self.store.import_status, orders.ImportStatus(waiting=25))
        with self.assertLogs("orders", "WARNING"):
            self.assertEqual(self._import(0, 50), 20)
        self.assertEqual(self._import(0, 50), 5)
        self.assertEqual([order["id"] for order in self.store.load()], [f"order-{i}" for i in range(50)])
        self.assertEqual(self.store.import_status, orders.ImportStatus())

    def test_import_stops_when_list_is_full(self) -> None:
        with mock.patch.object(orders, "MAX_UNFINISHED_ORDERS", 10):
            with self.assertLogs("orders", "WARNING"):
                self.assertEqual(self._import(0, 12), 10)
            self.assertEqual(self.store.import_status, orders.ImportStatus(waiting=2, list_is_full=True))
            self.store.update("order-0", {"status": "printed"})
            self.store.update("order-1", {"hidden": True})
            self.assertEqual(self._import(0, 12), 2)
            self.assertEqual(self.store.import_status, orders.ImportStatus())
            # Orders entered by hand are never refused.
            self.store.create(orders.parse_order_details({"name": "Own", "first_name": "Kim", "quantity": "1"}))
            self.assertEqual(self.store.load()[-1]["name"], "Own")

    def test_failed_import_is_reported_and_recovers(self) -> None:
        with mock.patch.object(orders, "fetch_csv", side_effect=ValueError("too large")), self.assertLogs("orders", "WARNING"):
            orders.import_once(self.store, "https://example.org/csv")
        self.assertTrue(self.store.import_status.failed)
        self._import(0, 1)
        self.assertEqual(self.store.import_status, orders.ImportStatus())

    def test_import_is_off_without_link(self) -> None:
        self.assertIsNone(orders.start_import_thread(self.store, ""))
        with self.assertRaisesRegex(ValueError, "https"):
            orders.fetch_csv("file:///etc/passwd")


if __name__ == "__main__":
    unittest.main()
