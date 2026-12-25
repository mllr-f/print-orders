"""Form for entering a new order by hand and for editing the details of an order."""

import html
import logging
from collections.abc import Mapping, Sequence

from orders import MAX_NAME_LENGTH, MAX_PARTS_LENGTH, MAX_QUANTITY, MAX_TEXT_LENGTH, InvalidOrderInput, Order, OrderStore, parse_order_details
from orders_page import ERROR_MISSING, ERROR_STORAGE, PATH_EDIT, PATH_NEW, format_number, render_document, render_error

LOGGER = logging.getLogger(__name__)

FORM_PATHS = (PATH_NEW, PATH_EDIT)

# A second click while the first one is still being saved would add the order twice.
_JS = """
  document.querySelector('form.details').addEventListener('submit', function (event) {
    event.target.querySelector('button').disabled = true;
  });
"""


def open_form(store: OrderStore, path: str, order_id: str) -> str | None:
    """Render the form for a new order or for an existing one.

    Parameters
    ----------
    store : OrderStore
        Source of the order and of the known first names.
    path : str
        One of `FORM_PATHS`.
    order_id : str
        Order to edit. Ignored for a new order.

    Returns
    -------
    str or None
        HTML page, or None if the order does not exist.
    """
    orders, error = _load(store)
    if path == PATH_NEW:
        return _render_form(path, {"quantity": "1"}, orders, error)
    order = next((order for order in orders if order["id"] == order_id), None)
    if order is None:
        return None
    parts_cost = order.get("parts_cost_eur")
    values = {**order, "order_id": order_id, "parts_cost": "" if parts_cost is None else format_number(parts_cost)}
    return _render_form(path, values, orders, error)


def handle_form_post(store: OrderStore, path: str, params: Mapping[str, Sequence[str]]) -> str | None:
    """Create or edit an order.

    Parameters
    ----------
    store : OrderStore
        Receives the change.
    path : str
        One of `FORM_PATHS`.
    params : mapping of str to sequence of str
        Decoded form data, with the ID in ``order_id`` when editing.

    Returns
    -------
    str or None
        None if the order was stored. Otherwise the form with an error message
        and everything that was entered.
    """
    form = {key: values[0] for key, values in params.items() if values}
    try:
        details = parse_order_details(form)
        if path == PATH_NEW:
            store.create(details)
        else:
            store.edit(form.get("order_id", ""), details)
        return None
    except InvalidOrderInput as invalid_input:
        error = invalid_input.field
    except KeyError:
        error = ERROR_MISSING
    except (OSError, ValueError) as storage_error:
        LOGGER.error("Cannot store order: %s", storage_error)
        error = ERROR_STORAGE
    orders, _ = _load(store)
    return _render_form(path, form, orders, error)


def _load(store: OrderStore) -> tuple[list[Order], str]:
    """Return all orders and an error code, which is empty if it worked."""
    try:
        return store.load(), ""
    except (OSError, ValueError) as error:
        LOGGER.error("Cannot load orders: %s", error)
        return [], ERROR_STORAGE


def _render_form(path: str, values: Mapping[str, object], orders: Sequence[Order], error: str) -> str:
    """Render the form with the given values."""

    def value(field: str) -> str:
        """Return an escaped value for an attribute or a text area."""
        return html.escape(str(values.get(field) or ""), quote=True)

    title = "Neuer Auftrag" if path == PATH_NEW else "Auftrag bearbeiten"
    # Suggesting known names keeps one person from appearing under two spellings.
    first_names = sorted({order.get("first_name", "") for order in orders} - {""}, key=str.casefold)
    options = "".join(f'<option value="{html.escape(name, quote=True)}">' for name in first_names)
    body = f"""
  <div class="top"><h1>{title}</h1><a class="side" href="/orders">← Zurück zu den Aufträgen</a></div>
  {render_error(error)}
  <form class="details" method="post" action="{path}">
    <input type="hidden" name="order_id" value="{value("order_id")}">
    <label>Auftragsname (leer: Name aus dem Link)
      <input type="text" name="name" value="{value("name")}" maxlength="{MAX_NAME_LENGTH}" autocomplete="off" autofocus></label>
    <div class="row">
      <label>Für wen? *
        <input type="text" name="first_name" value="{value("first_name")}" maxlength="{MAX_NAME_LENGTH}" list="first-names" autocomplete="off" required></label>
      <label>Anzahl *
        <input type="number" name="quantity" value="{value("quantity")}" min="1" max="{MAX_QUANTITY}" required></label>
    </div>
    <datalist id="first-names">{options}</datalist>
    <label>Link zum Modell
      <input type="text" name="model_link" value="{value("model_link")}" maxlength="{MAX_TEXT_LENGTH}" inputmode="url" autocomplete="off"></label>
    <label>Beschreibung
      <textarea name="description" maxlength="{MAX_TEXT_LENGTH}">{value("description")}</textarea></label>
    <label>Farbe / Material
      <input type="text" name="color_material" value="{value("color_material")}" maxlength="{MAX_TEXT_LENGTH}" autocomplete="off"></label>
    <label>Anmerkung
      <textarea name="note" maxlength="{MAX_TEXT_LENGTH}">{value("note")}</textarea></label>
    <div class="row"><label>Zusatzteile, die nicht gedruckt werden
      <input type="text" name="extra_parts" value="{value("extra_parts")}" maxlength="{MAX_PARTS_LENGTH}" placeholder="z. B. Lampenkit oder Schrauben" autocomplete="off"></label>
      <label>Kosten (€)
        <input type="text" name="parts_cost" value="{value("parts_cost")}" placeholder="0,00" inputmode="decimal" autocomplete="off"></label></div>
    <label class="check"><input type="checkbox" name="parts_to_order"{" checked" if values.get("parts_to_order") else ""}> Zusatzteile noch bestellen</label>
    <div><button type="submit" class="primary">{"Anlegen" if path == PATH_NEW else "Speichern"}</button></div>
  </form>"""
    return render_document(title, body, _JS)
