"""Import print requests from a published Google Sheets CSV into a local file.

The CSV is read only. Status, price and linked prints exist only in the local
file, so an order that has been imported is never changed by a later import.
"""

import csv
import io
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import unquote, urlsplit

LOGGER = logging.getLogger(__name__)

Order = dict[str, Any]
Result = TypeVar("Result")

STATUS_OPEN = "open"
STATUS_IN_PROGRESS = "in_progress"
STATUS_PRINTED = "printed"
STATUSES = (STATUS_OPEN, STATUS_IN_PROGRESS, STATUS_PRINTED)

MANUAL_ID_PREFIX = "manual-"

REQUIRED_COLUMNS = ("order_id", "submitted_at", "first_name", "model_link", "quantity")

POLL_INTERVAL = 300  # s, Google caches the published CSV for the same time
REQUEST_TIMEOUT = 15  # s
MAX_CSV_SIZE = 2 * 1024 * 1024  # bytes
# Anyone with the link can fill in the form, so spam must not flood the list.
MAX_NEW_ORDERS_PER_IMPORT = 20
MAX_UNFINISHED_ORDERS = 200
REPLACE_ATTEMPTS = 10
REPLACE_PAUSE = 0.05  # s
MAX_TEXT_LENGTH = 2000  # characters per answer
MAX_NAME_LENGTH = 40  # characters, keeps names short enough to type as a print name
MAX_QUANTITY = 99  # pieces, same limit as in the form
MAX_PRINTS_NEEDED = 99  # prints per order
MAX_PRICE = 10_000  # EUR, catches typing errors
MAX_PARTS_LENGTH = 300  # characters

_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PRICE = re.compile(r"[0-9]{1,5}(?:[.,][0-9]{1,2})?")
_MODEL_FILE_SUFFIX = re.compile(r"\.(?:gcode\.3mf|3mf|gcode|stl|step|stp|obj|zip)$", re.IGNORECASE)
_PLATE_SUFFIX = re.compile(r"[ _-]+plate[ _-]?\d+$", re.IGNORECASE)
_FORBIDDEN_NAME_CHARACTERS = re.compile(r'[<>:"/\\|?*\[\]\x00-\x1f\x7f]')
# Google Forms also accepts links without a scheme, such as "makerworld.com/en"
_LINK_WITHOUT_SCHEME = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?", re.IGNORECASE)
_SLUG_AFTER_ID = re.compile(r"^\d+-(.+)$")
_LOWERCASE_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")


@dataclass(frozen=True)
class ImportStatus:
    """Result of the latest import, shown in the orders tab.

    Parameters
    ----------
    waiting : int
        Number of requests that were not imported because of the limits.
    list_is_full : bool
        True if there are already `MAX_UNFINISHED_ORDERS` unfinished orders.
    failed : bool
        True if the CSV could not be fetched, read or stored.
    """

    waiting: int = 0
    list_is_full: bool = False
    failed: bool = False


class InvalidOrderInput(ValueError):
    """A value entered in the web UI is not valid.

    Parameters
    ----------
    field : str
        Name of the order field that was rejected.
    """

    def __init__(self, field: str) -> None:
        super().__init__(f"invalid value for {field}")
        self.field = field


class OrderStore:
    """Thread-safe access to the local order file.

    Parameters
    ----------
    path : Path
        JSON file that holds the list of orders. It is created on the first
        write. Its folder must exist.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self.import_status = ImportStatus()

    def load(self) -> list[Order]:
        """Return all orders except deleted ones, oldest import first.

        Returns
        -------
        list of dict
            Empty if the file does not exist yet.

        Raises
        ------
        ValueError
            If the file exists but does not contain a list of orders. The file
            is left untouched so that it can be repaired.
        """
        with self._lock:
            return [order for order in self._read() if not order.get("deleted")]

    def add_new(self, requests: Iterable[Order]) -> int:
        """Append the requests whose ID is not stored yet.

        Every new order gets a unique name and the initial local state. Orders
        that are already stored are not changed.

        Parameters
        ----------
        requests : iterable of dict
            Requests as returned by `parse_orders_csv`.

        Returns
        -------
        int
            Number of added orders. The file is written only if it is not zero.

        Raises
        ------
        ValueError
            If the existing file is damaged.
        OSError
            If the file cannot be read or written.
        """
        with self._lock:
            return self._add(self._read(), requests)

    def import_requests(self, requests: Iterable[Order]) -> int:
        """Append new requests from the form, but only up to the limits.

        At most `MAX_NEW_ORDERS_PER_IMPORT` orders are added, and none if there
        are `MAX_UNFINISHED_ORDERS` visible orders that are not printed. The rest
        waits for a later import. The result is stored in ``import_status``.

        Parameters
        ----------
        requests : iterable of dict
            Requests as returned by `parse_orders_csv`, oldest first.

        Returns
        -------
        int
            Number of added orders.

        Raises
        ------
        ValueError, OSError
            As in `add_new`.
        """
        with self._lock:
            orders = self._read()
            known_ids = {order["id"] for order in orders}
            new_requests = list({r["id"]: r for r in requests if r["id"] not in known_ids}.values())
            unfinished = sum(1 for o in orders if not o.get("deleted") and not o.get("hidden") and o.get("status") != STATUS_PRINTED)
            capacity = max(0, MAX_UNFINISHED_ORDERS - unfinished)
            accepted = new_requests[: min(MAX_NEW_ORDERS_PER_IMPORT, capacity)]
            added = self._add(orders, accepted)
            waiting = len(new_requests) - len(accepted)
            self.import_status = ImportStatus(waiting=waiting, list_is_full=waiting > 0 and added >= capacity)
            return added

    def _add(self, orders: list[Order], requests: Iterable[Order]) -> int:
        """Append unknown requests to the loaded orders and write them, without locking."""
        known_ids = {order["id"] for order in orders}
        used_keys = {name_match_key(order["name"]) for order in orders if not order.get("deleted")}
        added = 0
        for request in requests:
            if request["id"] in known_ids:
                continue
            order = _new_order(request, used_keys)
            orders.append(order)
            known_ids.add(order["id"])
            used_keys.add(name_match_key(order["name"]))
            added += 1
        if added:
            self._write(orders)
        return added

    def create(self, details: Order) -> str:
        """Add an order that did not come from the form.

        Parameters
        ----------
        details : dict
            Values as returned by `parse_order_details`.

        Returns
        -------
        str
            ID of the new order. It starts with ``manual-``, so it cannot collide
            with an imported one.

        Raises
        ------
        ValueError
            If the existing file is damaged.
        OSError
            If the file cannot be read or written.
        """
        order_id = f"{MANUAL_ID_PREFIX}{secrets.token_hex(8)}"
        submitted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.add_new([{"id": order_id, "submitted_at": submitted_at, **details}])
        return order_id

    def edit(self, order_id: str, details: Order) -> None:
        """Replace the details of an order, for example to add a link later.

        Parameters
        ----------
        order_id : str
            ID of the order.
        details : dict
            Values as returned by `parse_order_details`. Without a name, the
            order is named like a new one.

        Raises
        ------
        KeyError, ValueError, OSError
            As in `update`.
        """
        changes = {key: value for key, value in details.items() if key != "requested_name"}
        self.update(order_id, {**changes, "name": _choose_name(details)})

    def update(self, order_id: str, changes: Mapping[str, Any]) -> None:
        """Change local fields of one order.

        Parameters
        ----------
        order_id : str
            ID of the order.
        changes : mapping
            New values, as returned by `parse_order_form`. A new name gets a
            number if another order already has a matching one.

        Raises
        ------
        KeyError
            If there is no order with this ID.
        ValueError
            If the existing file is damaged.
        OSError
            If the file cannot be read or written.
        """
        with self._lock:
            orders = self._read()
            order = find_order_by_id(orders, order_id)
            previous_status = order.get("status")
            order.update(changes)
            if order.get("status") != previous_status:
                order["status_is_automatic"] = False
            elif "prints_needed" in changes and order.get("status_is_automatic"):
                refresh_status(order)
            if "name" in changes:
                used_keys = {name_match_key(o["name"]) for o in orders if o is not order and not o.get("deleted")}
                order["name"] = _unique_name(changes["name"], used_keys)
            self._write(orders)

    def delete(self, order_id: str) -> None:
        """Delete a hidden order for good.

        The ID of an imported order is kept without any other data. Otherwise the
        next import would add the order again, because it is still in the CSV.

        Parameters
        ----------
        order_id : str
            ID of the order.

        Raises
        ------
        KeyError
            If there is no hidden order with this ID.
        ValueError
            If the existing file is damaged.
        OSError
            If the file cannot be read or written.
        """
        with self._lock:
            orders = self._read()
            order = find_order_by_id(orders, order_id)
            if not order.get("hidden"):
                raise KeyError(order_id)
            position = orders.index(order)
            if order_id.startswith(MANUAL_ID_PREFIX):
                del orders[position]
            else:
                orders[position] = {"id": order_id, "name": "", "deleted": True}
            self._write(orders)

    def modify(self, change: Callable[[list[Order]], Result]) -> Result:
        """Change several orders in one step.

        Parameters
        ----------
        change : callable
            Gets all stored orders, including deleted ones, and changes them in
            place. If it raises, nothing is stored.

        Returns
        -------
        object
            Return value of `change`.

        Raises
        ------
        ValueError
            If the existing file is damaged.
        OSError
            If the file cannot be read or written.
        """
        with self._lock:
            orders = self._read()
            result = change(orders)
            self._write(orders)
            return result

    def _read(self) -> list[Order]:
        """Read the order file without locking."""
        if not self._path.exists():
            return []
        try:
            orders = json.loads(self._path.read_text(encoding="utf-8"))
        except ValueError as error:
            raise ValueError(f"{self._path.name} is not valid JSON: {error}") from error
        if not isinstance(orders, list) or not all(isinstance(o, dict) and "id" in o and "name" in o for o in orders):
            raise ValueError(f"{self._path.name} does not contain a list of orders")
        return orders

    def _write(self, orders: list[Order]) -> None:
        """Replace the order file in one step, so a crash cannot truncate it."""
        temporary_path = self._path.with_suffix(".tmp")
        with temporary_path.open("w", encoding="utf-8") as file:
            json.dump(orders, file, indent=2, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        _replace_file(temporary_path, self._path)


def parse_orders_csv(text: str) -> list[Order]:
    """Convert the published CSV into requests.

    Columns are found by name, so their order does not matter and additional
    columns are ignored. Rows with an invalid ID, time or quantity are skipped
    with a warning.

    Parameters
    ----------
    text : str
        CSV with a header row.

    Returns
    -------
    list of dict
        Requests with the keys ``id``, ``submitted_at`` (ISO 8601, UTC),
        ``requested_name``, ``first_name``, ``model_link``, ``description``,
        ``color_material``, ``quantity`` (pieces) and ``note``. ``model_link`` is
        empty if the model still has to be designed from the description.

    Raises
    ------
    ValueError
        If a required column is missing, for example because Google returned an
        error page instead of the CSV.
    """
    reader = csv.DictReader(io.StringIO(text))
    missing_columns = [column for column in REQUIRED_COLUMNS if column not in (reader.fieldnames or [])]
    if missing_columns:
        raise ValueError(f"order CSV has no column {', '.join(missing_columns)}")

    requests = []
    for row in reader:
        try:
            requests.append(_parse_row(row))
        except ValueError as error:
            LOGGER.warning("Skipped row %d of the order CSV: %s", reader.line_num, error)
    return requests


def parse_order_form(form: Mapping[str, str]) -> Order:
    """Validate the editable fields of an order from the web UI.

    Parameters
    ----------
    form : mapping of str to str
        Values of ``name``, ``first_name``, ``status``, ``price`` (EUR, comma or
        point), ``paid``, ``prints_needed`` (optional), ``extra_parts`` (parts
        that are not printed), ``parts_cost`` (EUR, like the price) and
        ``parts_to_order``. With an empty price, the assigned prints and the
        parts make up the price. ``paid`` and
        ``parts_to_order`` are only present if their box is checked, as usual in
        HTML forms.

    Returns
    -------
    dict
        Values for `OrderStore.update`, with the price as ``price_eur``.

    Raises
    ------
    InvalidOrderInput
        If a value is not valid.
    """
    name = _clean_name(form.get("name", ""))
    if not name_match_key(name):
        raise InvalidOrderInput("name")
    first_name = _parse_first_name(form)
    status = form.get("status", "")
    if status not in STATUSES:
        raise InvalidOrderInput("status")
    prints_needed = {}
    if "prints_needed" in form:
        number = form["prints_needed"].strip()
        if not re.fullmatch(r"[0-9]{1,2}", number) or not 1 <= int(number) <= MAX_PRINTS_NEEDED:
            raise InvalidOrderInput("prints_needed")
        prints_needed = {"prints_needed": int(number)}
    return {
        "name": name,
        "first_name": first_name,
        "status": status,
        "price_eur": _parse_amount(form, "price"),
        "paid": "paid" in form,
        **prints_needed,
        **_parse_parts(form),
    }


def parse_order_details(form: Mapping[str, str]) -> Order:
    """Validate the details of an order that is entered or edited by hand.

    Parameters
    ----------
    form : mapping of str to str
        Values of ``name``, ``first_name``, ``model_link``, ``description``,
        ``color_material``, ``quantity`` (pieces), ``note``, ``extra_parts``,
        ``parts_cost`` (EUR) and ``parts_to_order``. Only ``first_name`` and ``quantity`` are required.

    Returns
    -------
    dict
        The same keys, but with the name as ``requested_name``, for
        `OrderStore.create` and `OrderStore.edit`.

    Raises
    ------
    InvalidOrderInput
        If a value is not valid.
    """

    def text(field: str) -> str:
        """Return a trimmed and length-limited value with plain line breaks."""
        return form.get(field, "").replace("\r\n", "\n").strip()[:MAX_TEXT_LENGTH]

    first_name = _parse_first_name(form)
    if text("name") and not name_match_key(_clean_name(text("name"))):
        raise InvalidOrderInput("name")
    if text("model_link") and not web_link(text("model_link")):
        raise InvalidOrderInput("model_link")
    quantity = _parse_quantity(text("quantity"))
    if quantity is None:
        raise InvalidOrderInput("quantity")
    return {
        "requested_name": text("name"),
        "first_name": first_name,
        "model_link": text("model_link"),
        "description": text("description"),
        "color_material": text("color_material"),
        "quantity": quantity,
        "note": text("note"),
        **_parse_parts(form),
    }


def refresh_status(order: Order) -> None:
    """Set the status from the assigned prints.

    An order that has been marked as printed by hand is not changed. The order is
    changed in place, and ``status_is_automatic`` remembers who set the status.

    Parameters
    ----------
    order : dict
        A stored order.
    """
    if order.get("status") == STATUS_PRINTED and not order.get("status_is_automatic"):
        return
    if count_successful_prints(order) >= order.get("prints_needed", 1):
        status = STATUS_PRINTED
    else:
        status = STATUS_IN_PROGRESS if order.get("prints") else STATUS_OPEN
    if status != order.get("status"):
        order["status"] = status
        order["status_is_automatic"] = True


def count_successful_prints(order: Order) -> int:
    """Count the assigned prints that did not fail.

    Parameters
    ----------
    order : dict
        A stored order.

    Returns
    -------
    int
        Number of prints.
    """
    return sum(1 for entry in order.get("prints", ()) if entry["succeeded"])


def order_price(order: Order) -> float | None:
    """Return what an order costs.

    Parameters
    ----------
    order : dict
        A stored order.

    Returns
    -------
    float or None
        The price that was entered by hand, otherwise the cost of the assigned
        prints and of the extra parts, in EUR. None if nothing is known.
    """
    if order.get("price_eur") is not None:
        return order["price_eur"]
    parts_cost = order.get("parts_cost_eur")
    if not order.get("prints") and parts_cost is None:
        return None
    return round(sum(entry["cost_eur"] for entry in order.get("prints", ())) + (parts_cost or 0.0), 2)


def mark_paid(orders: Iterable[Order], order_ids: Iterable[str]) -> int:
    """Mark several orders as paid.

    Parameters
    ----------
    orders : iterable of dict
        All stored orders. Changed in place.
    order_ids : iterable of str
        IDs of the orders. Those that are not printed, already paid or deleted
        are skipped.

    Returns
    -------
    int
        Number of changed orders.
    """
    ids = set(order_ids)
    due_orders = [order for order in orders if order["id"] in ids and is_due(order)]
    for order in due_orders:
        order["paid"] = True
    return len(due_orders)


def is_due(order: Order) -> bool:
    """Tell whether an order is printed but not paid.

    Parameters
    ----------
    order : dict
        A stored order.

    Returns
    -------
    bool
        False for deleted orders.
    """
    return order.get("status") == STATUS_PRINTED and not order.get("paid") and not order.get("deleted")


def find_order_by_id(orders: Iterable[Order], order_id: str) -> Order:
    """Return the order with an ID.

    Parameters
    ----------
    orders : iterable of dict
        Stored orders.
    order_id : str
        ID of the order.

    Returns
    -------
    dict
        The same object as in `orders`.

    Raises
    ------
    KeyError
        If there is no such order or if it has been deleted.
    """
    for order in orders:
        if order["id"] == order_id and not order.get("deleted"):
            return order
    raise KeyError(order_id)


def web_link(link: str) -> str:
    """Return a link that is safe to click.

    Parameters
    ----------
    link : str
        Link from a request. ``https://`` is added if it has no scheme.

    Returns
    -------
    str
        The http(s) link. Empty for anything else, such as ``javascript:``.
    """
    if _LINK_WITHOUT_SCHEME.fullmatch(link):
        return f"https://{link}"
    try:
        parts = urlsplit(link)
        return link if parts.scheme in ("http", "https") and parts.hostname else ""
    except ValueError:
        return ""


def name_match_key(name: str) -> str:
    """Reduce a name to the part that identifies an order or a print.

    Ignores upper and lower case, punctuation, file suffixes such as ``.3mf``
    and a trailing plate number. ``Size: M``, ``size_ m.3mf`` and
    ``Size M_plate_2`` therefore have the same key.

    Parameters
    ----------
    name : str
        Name of an order or of a print job.

    Returns
    -------
    str
        Lower case words separated by one space. Empty if the name has neither
        letters nor digits.
    """
    normalized = unicodedata.normalize("NFKC", name).strip()
    normalized = _MODEL_FILE_SUFFIX.sub("", normalized)
    normalized = _PLATE_SUFFIX.sub("", normalized)
    return " ".join(re.findall(r"[^\W_]+", normalized.casefold()))


def name_from_link(link: str) -> str:
    """Derive a readable name from a model link without opening it.

    Parameters
    ----------
    link : str
        For example ``https://www.printables.com/model/3161-3d-benchy``.

    Returns
    -------
    str
        For example ``3d Benchy``. Empty if the link contains no readable part,
        as with Google Drive or Thingiverse.
    """
    try:
        path = urlsplit(link).path
    except ValueError:
        return ""
    segments = [unquote(segment) for segment in path.split("/") if segment]
    for segment in reversed(segments):
        if _MODEL_FILE_SUFFIX.search(segment):
            return _title_from_slug(_MODEL_FILE_SUFFIX.sub("", segment))
        slug_after_id = _SLUG_AFTER_ID.match(segment)
        if slug_after_id:
            return _title_from_slug(slug_after_id.group(1))
    if segments and _LOWERCASE_SLUG.match(segments[-1]):
        return _title_from_slug(segments[-1])
    return ""


def fetch_csv(url: str) -> str:
    """Download the published CSV.

    Parameters
    ----------
    url : str
        HTTPS link from "Publish to web" in Google Sheets.

    Returns
    -------
    str
        Decoded CSV text.

    Raises
    ------
    ValueError
        If the link is not HTTPS, the answer is larger than `MAX_CSV_SIZE` or it
        is not UTF-8. The message never contains the link, because it is private.
    OSError
        If the server cannot be reached or answers with an error.
    """
    if not url.lower().startswith("https://"):
        raise ValueError("ORDERS_CSV_URL must start with https://")
    with urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT) as response:
        content = response.read(MAX_CSV_SIZE + 1)
    if len(content) > MAX_CSV_SIZE:
        raise ValueError(f"order CSV is larger than {MAX_CSV_SIZE} bytes")
    return content.decode("utf-8-sig")


def import_once(store: OrderStore, url: str) -> None:
    """Fetch the CSV and store new orders. Log any failure instead of raising.

    Parameters
    ----------
    store : OrderStore
        Receives the new orders. Unchanged if anything fails.
    url : str
        Link to the published CSV.
    """
    try:
        added = store.import_requests(parse_orders_csv(fetch_csv(url)))
    except (OSError, ValueError, csv.Error) as error:
        store.import_status = ImportStatus(failed=True)
        LOGGER.warning("Order import failed, next try in %d s: %s", POLL_INTERVAL, error)
    except Exception:
        # Last line of defence: an unknown error must not end the import thread.
        store.import_status = ImportStatus(failed=True)
        LOGGER.exception("Unexpected error in the order import")
    else:
        if added:
            LOGGER.info("Imported %d new order(s)", added)
        if store.import_status.waiting:
            LOGGER.warning("%d request(s) are waiting because of the import limits", store.import_status.waiting)


def start_import_thread(store: OrderStore, url: str) -> threading.Thread | None:
    """Import orders in the background, now and then every `POLL_INTERVAL`.

    Parameters
    ----------
    store : OrderStore
        Receives the new orders.
    url : str
        Link to the published CSV. An empty string turns the import off.

    Returns
    -------
    threading.Thread or None
        The running daemon thread, or None if the import is off.
    """
    if not url:
        LOGGER.info("Order import is off because ORDERS_CSV_URL is not set")
        return None

    def poll() -> None:
        """Import in a loop until the process ends."""
        pause = threading.Event()
        while True:
            import_once(store, url)
            pause.wait(POLL_INTERVAL)

    thread = threading.Thread(target=poll, name="order-import", daemon=True)
    thread.start()
    LOGGER.info("Order import is on, interval %d s", POLL_INTERVAL)
    return thread


def _replace_file(source: Path, target: Path) -> None:
    """Replace a file, with retries for Windows.

    Windows refuses this while another program reads the target, for example a
    sync client or a virus scanner. That usually takes only a moment.
    """
    for attempt in range(1, REPLACE_ATTEMPTS + 1):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS:
                raise
            time.sleep(REPLACE_PAUSE)


def _parse_row(row: dict[str, str | None]) -> Order:
    """Validate one CSV row and convert it into a request."""

    def text(column: str) -> str:
        """Return a trimmed and length-limited answer."""
        return (row.get(column) or "").strip()[:MAX_TEXT_LENGTH]

    order_id = text("order_id")
    if not _ORDER_ID.fullmatch(order_id):
        raise ValueError("invalid order_id")
    try:
        submitted_at = datetime.fromisoformat(text("submitted_at"))
    except ValueError as error:
        raise ValueError(f"{order_id} has an invalid submitted_at") from error
    if submitted_at.tzinfo is None:
        raise ValueError(f"{order_id} has a submitted_at without time zone")
    quantity = _parse_quantity(text("quantity"))
    if quantity is None:
        raise ValueError(f"{order_id} has an invalid quantity")
    return {
        "id": order_id,
        "submitted_at": submitted_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "requested_name": text("order_name"),
        "first_name": text("first_name"),
        "model_link": text("model_link"),
        "description": text("description"),
        "color_material": text("color_material"),
        "quantity": quantity,
        "note": text("note"),
    }


def _parse_first_name(form: Mapping[str, str]) -> str:
    """Return the first name from a web form, which must not be empty."""
    first_name = " ".join(form.get("first_name", "").split())[:MAX_NAME_LENGTH]
    if not first_name:
        raise InvalidOrderInput("first_name")
    return first_name


def _parse_parts(form: Mapping[str, str]) -> Order:
    """Return the parts that are not printed, their cost and whether they must be ordered."""
    return {
        "extra_parts": " ".join(form.get("extra_parts", "").split())[:MAX_PARTS_LENGTH],
        "parts_cost_eur": _parse_amount(form, "parts_cost"),
        "parts_to_order": "parts_to_order" in form,
    }


def _parse_amount(form: Mapping[str, str], field: str) -> float | None:
    """Return an amount in EUR, or None if the field is empty."""
    text = form.get(field, "").replace("€", "").strip()
    if not text:
        return None
    if not _PRICE.fullmatch(text) or float(text.replace(",", ".")) > MAX_PRICE:
        raise InvalidOrderInput(field)
    return float(text.replace(",", "."))


def _parse_quantity(text: str) -> int | None:
    """Return the number of pieces, or None if it is not valid."""
    if not re.fullmatch(r"[0-9]{1,2}", text) or not 1 <= int(text) <= MAX_QUANTITY:
        return None
    return int(text)


def _choose_name(request: Order) -> str:
    """Use the requested name, else one from the link, else the first name."""
    candidates = (request["requested_name"], name_from_link(request["model_link"]), f"Auftrag {request['first_name']}")
    # A name without letters and digits could never be matched with a print.
    return next((c for c in map(_clean_name, candidates) if name_match_key(c)), "Auftrag")


def _new_order(request: Order, used_keys: set[str]) -> Order:
    """Combine a request with a unique name and the initial local state."""
    details = {key: value for key, value in request.items() if key != "requested_name"}
    return {
        **details,
        "name": _unique_name(_choose_name(request), used_keys),
        "status": STATUS_OPEN,
        "price_eur": None,
        "paid": False,
        "extra_parts": request.get("extra_parts", ""),
        "parts_cost_eur": request.get("parts_cost_eur"),
        "parts_to_order": request.get("parts_to_order", False),
        "hidden": False,
        "prints_needed": 1,
        "prints": [],
    }


def _clean_name(raw_name: str) -> str:
    """Remove characters that print names cannot contain and limit the length."""
    name = " ".join(_FORBIDDEN_NAME_CHARACTERS.sub(" ", raw_name).split())
    return _shorten(name, MAX_NAME_LENGTH)


def _shorten(name: str, max_length: int) -> str:
    """Cut a name at a word boundary if possible."""
    if len(name) <= max_length:
        return name
    cut = name[: max_length + 1].rsplit(" ", 1)[0]
    return cut[:max_length].rstrip()


def _unique_name(name: str, used_keys: set[str]) -> str:
    """Append a number if another order already has a matching name."""
    candidate = name
    number = 2
    while name_match_key(candidate) in used_keys:
        suffix = f" {number}"
        candidate = _shorten(name, MAX_NAME_LENGTH - len(suffix)) + suffix
        number += 1
    return candidate


def _title_from_slug(slug: str) -> str:
    """Turn ``cute-dragon`` into ``Cute Dragon``."""
    return " ".join(word[:1].upper() + word[1:] for word in re.split(r"[\s_-]+", slug) if word)
