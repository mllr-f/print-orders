"""HTML and form handling of the orders tab.

Requests come from a public form, so every value is escaped and only http(s)
links become clickable.
"""

import html
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from urllib.parse import quote, urlsplit

import print_matching
from orders import (
    MAX_NEW_ORDERS_PER_IMPORT,
    MAX_PARTS_LENGTH,
    MAX_UNFINISHED_ORDERS,
    POLL_INTERVAL,
    STATUS_IN_PROGRESS,
    STATUS_OPEN,
    STATUS_PRINTED,
    ImportStatus,
    InvalidOrderInput,
    Order,
    OrderStore,
    count_successful_prints,
    mark_paid,
    order_price,
    parse_order_form,
    web_link,
)
from person_summary import PersonSummary, summarize_people
from print_matching import PrintJob

LOGGER = logging.getLogger(__name__)

PATH_NEW = "/orders/new"
PATH_EDIT = "/orders/edit"
PATH_UPDATE = "/orders/update"
PATH_HIDE = "/orders/hide"
PATH_RESTORE = "/orders/restore"
PATH_DELETE = "/orders/delete"
PATH_ASSIGN = "/orders/assign"
PATH_REMOVE_PRINT = "/orders/remove-print"
PATH_PAY = "/orders/pay"
POST_PATHS = (PATH_UPDATE, PATH_HIDE, PATH_RESTORE, PATH_DELETE, PATH_ASSIGN, PATH_REMOVE_PRINT, PATH_PAY)

MAX_LISTED_PRINTS = 30  # newest prints that can be selected in an order

ERROR_STORAGE = "storage"
ERROR_MISSING = "missing"
ERROR_PRINT = "print"
ERROR_SPOOLMAN = "spoolman"
ERROR_TEXTS = {
    "name": "Der Auftragsname braucht mindestens einen Buchstaben oder eine Ziffer.",
    "first_name": "Der Vorname darf nicht leer sein.",
    "status": "Unbekannter Status.",
    "price": "Der Preis ist ungültig. Beispiel: 2,50",
    "parts_cost": "Die Kosten der Zusatzteile sind ungültig. Beispiel: 4,90",
    "model_link": "Der Link ist ungültig. Beispiel: https://www.printables.com/model/3161-3d-benchy",
    "quantity": "Die Anzahl muss eine Zahl von 1 bis 99 sein.",
    "prints_needed": "Die Zahl der nötigen Drucke muss von 1 bis 99 sein.",
    ERROR_MISSING: "Diesen Auftrag gibt es nicht mehr.",
    ERROR_PRINT: "Dieser Druck kann nicht zugeordnet werden. Er gehört schon zu einem Auftrag oder steht nicht mehr in der Historie.",
    ERROR_SPOOLMAN: "Spoolman antwortet nicht. Ohne die Filamentpreise lassen sich die Kosten nicht speichern. Versuche es später noch einmal.",
    ERROR_STORAGE: "Die Auftragsdatei kann nicht gelesen oder geschrieben werden. Details stehen im Log.",
}

# In the order in which the groups appear on the page
STATUS_LABELS = {STATUS_IN_PROGRESS: "In Arbeit", STATUS_OPEN: "Offen", STATUS_PRINTED: "Gedruckt"}

_COST_WARNING = "Unvollständig: Es fehlt ein Spulenpreis in Spoolman, das verbrauchte Filament oder der zugeordnete Druck."

_URL_IN_TEXT = re.compile(r"(https?://[^\s<>\"']+)", re.IGNORECASE)

_CSS = """
  * { box-sizing: border-box; }
  body { font-family: system-ui, sans-serif; background: #111827; color: #f3f4f6; margin: 0; padding: 24px; }
  .wrap { max-width: 1100px; margin: 0 auto; }
  .top { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 18px; }
  h1 { margin: 0; font-size: 1.4rem; }
  a { color: #93c5fd; }
  input[type=text], select { background: #111827; color: #f3f4f6; border: 1px solid #4b5563; border-radius: 6px; padding: 5px 8px; font: inherit; font-size: 0.9rem; }
  .tabs { display: inline-flex; background: #1f2937; border: 1px solid #374151; border-radius: 8px; overflow: hidden; }
  .tab { padding: 7px 14px; text-decoration: none; color: #9ca3af; font-size: 0.88rem; font-weight: 600; }
  .tab.active { background: #3b82f6; color: #fff; }
  .side { margin-left: auto; font-size: 0.88rem; }
  .muted { color: #9ca3af; font-size: 0.85rem; }
  .error { background: #7f1d1d; color: #fecaca; border-radius: 8px; padding: 10px 14px; margin-bottom: 16px; }
  .notice { background: #422006; color: #fde68a; border: 1px solid #a16207; border-radius: 8px; padding: 10px 14px; margin-bottom: 16px; }
  .empty { background: #1f2937; border: 1px solid #374151; border-radius: 10px; padding: 20px; }
  details.group { margin-bottom: 18px; }
  details.group > summary { cursor: pointer; font-weight: 700; padding: 6px 0 10px; }
  .order { background: #1f2937; border: 1px solid #374151; border-left: 5px solid #6b7280; border-radius: 10px; margin-bottom: 7px; }
  .order > summary { cursor: pointer; list-style: none; display: flex; align-items: center; gap: 4px 14px; padding: 9px 14px; }
  .order > summary::-webkit-details-marker { display: none; }
  .order > summary::before { content: '\\25B8'; color: #c3c9d3; width: 10px; }
  .order[open] > summary::before { content: '\\25BE'; }
  .order > summary strong { flex: none; max-width: 45%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .short { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #c3c9d3; font-size: 0.88rem; }
  .badge { flex: none; border-radius: 999px; padding: 2px 9px; font-size: 0.78rem; font-weight: 600; background: rgba(0, 0, 0, .28); }
  .badge.to-order { background: #7c2d12; color: #fed7aa; }
  .body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; padding: 4px 16px 14px; }
  .hidden-order { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; padding: 10px 14px; }
  .hidden-order > div { flex: 1; min-width: 180px; }
  .danger { border-color: #b91c1c; color: #fca5a5 !important; }
  .order.open { background: #33232b; border-color: #5b343c; border-left-color: #f87171; }
  .order.in_progress { background: #33301f; border-color: #5c5327; border-left-color: #facc15; }
  .order.printed { background: #24473a; border-color: #3a6f58; border-left-color: #6ee7b7; }
  .order.printed.paid { background: #142c22; border-color: #1d4a37; border-left-color: #15803d; }
  .specs { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 26px; margin: 8px 0; }
  .specs span { color: #c3c9d3; font-size: 0.85rem; }
  .specs strong { color: #f3f4f6; font-size: 1rem; margin-left: 8px; overflow-wrap: anywhere; }
  .name { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; }
  .name label { display: inline-flex; align-items: center; gap: 12px; font-size: 0.85rem; }
  .name label:first-child { flex: 1; min-width: 200px; }
  .name label:first-child input { flex: 1; min-width: 0; }
  .name label:not(:first-child) { margin-left: 14px; }
  .name label:not(:first-child) input { width: 130px; }
  .text { margin: 6px 0; font-size: 0.92rem; white-space: pre-wrap; overflow-wrap: anywhere; }
  .text b, .controls label { color: #9ca3af; font-weight: 400; font-size: 0.85rem; }
  .parts { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 12px; margin-top: 6px; font-size: 0.92rem; }
  .parts input[type=text] { flex: 1; min-width: 180px; }
  .parts label, .parts span { display: inline-flex; align-items: center; gap: 6px; font-size: 0.85rem; }
  .order .parts label:has(input:checked) { color: #fdba74; font-weight: 700; }
  .order .parts label input[type=text] { flex: none; width: 76px; min-width: 0; margin: 0; padding: 5px 8px; background: #111827; border-color: #4b5563; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px 26px; }
  .controls label { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .controls select, .controls input[type=text] { width: 110px; }
  .controls input[name=prints_needed] { width: 48px; }
  .badge.suggestion { background: #1e3a8a; color: #dbeafe; }
  .badge.due { background: #7f1d1d; color: #fecaca; }
  .badge.settled { background: #14532d; color: #bbf7d0; }
  .person { background: #1f2937; border: 1px solid #374151; border-radius: 10px; margin-bottom: 7px; }
  .person > summary { cursor: pointer; display: flex; align-items: center; flex-wrap: wrap; gap: 4px 12px; padding: 9px 14px; list-style: none; }
  .person > summary::-webkit-details-marker { display: none; }
  .person > summary::before { content: '\\25B8'; color: #c3c9d3; width: 10px; }
  .person[open] > summary::before { content: '\\25BE'; }
  .person > summary .muted { flex: 1; min-width: 90px; }
  .person-order { display: flex; flex-wrap: wrap; gap: 2px 14px; padding: 5px 14px 5px 38px; font-size: 0.9rem; }
  .person-order:last-child { padding-bottom: 11px; }
  .person > form { padding: 2px 14px 12px 38px; }
  .person-order > :first-child { flex: 1; min-width: 140px; overflow-wrap: anywhere; }
  .prints { border-top: 1px solid rgba(255, 255, 255, .12); padding-top: 9px; display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; font-size: 0.9rem; }
  .print, .assign { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 12px; margin: 0; }
  .print > span:first-child { flex: 1; min-width: 160px; overflow-wrap: anywhere; }
  .print button { padding: 2px 8px; }
  .assign select { flex: 1; min-width: 0; max-width: 520px; }
  .name input, .parts input[type=text] { background: transparent; border-color: transparent; padding-left: 4px; margin-left: -5px; }
  .order:hover .name input, .order:hover .parts input[type=text], .name input:focus, .parts input[type=text]:focus { background: #111827; border-color: #4b5563; }
  input[type=checkbox] { width: 18px; height: 18px; }
  button { background: transparent; color: #9ca3af; border: 1px solid #4b5563; border-radius: 6px; padding: 5px 10px; font: inherit; font-size: 0.85rem; cursor: pointer; }
  button:hover { color: #f3f4f6; }
  .primary { background: #3b82f6; color: #fff; border: 1px solid #3b82f6; border-radius: 8px; padding: 7px 14px; font-size: 0.88rem; font-weight: 600; text-decoration: none; }
  .actions { margin-left: auto; display: flex; align-items: center; gap: 14px; font-size: 0.88rem; }
  .actions button { padding: 3px 10px; }
  .details { display: grid; gap: 14px; max-width: 640px; background: #1f2937; border: 1px solid #374151; border-radius: 10px; padding: 18px; }
  .details label { display: grid; gap: 5px; font-size: 0.9rem; color: #c3c9d3; }
  .details label.check { display: flex; align-items: center; gap: 8px; }
  .details label.check input { width: 18px; }
  .details .row { display: grid; grid-template-columns: 1fr 110px; gap: 14px; }
  .details input, .details textarea { width: 100%; background: #111827; color: #f3f4f6; border: 1px solid #4b5563; border-radius: 6px; padding: 7px 9px; font: inherit; }
  .details textarea { min-height: 74px; resize: vertical; }
  .order .muted, .order .text b, .order .parts, .order label, .order button { color: #c3c9d3; }
  .order input { color: #f3f4f6; }
  .order input::placeholder { color: #a3abb8; }
  @media (max-width: 700px) { body { padding: 14px; } .controls { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 18px; } .controls select, .controls input[type=text] { width: 96px; } .controls input[name=prints_needed] { width: 48px; } .actions { grid-column: 1 / -1; margin: 0; justify-content: space-between; } .name label:not(:first-child) { margin-left: 0; } .side { margin-left: 0; }
    .order > summary { flex-wrap: wrap; } .order > summary strong { max-width: 85%; } .short { flex-basis: 100%; order: 1; padding-left: 24px; } }
"""

# Status, price and payment are linked to their form by the "form" attribute only.
# Their events never pass the form element, so the listener is on the document.
# navigator.clipboard only works with HTTPS, but the UI runs on plain HTTP in the local network.
_JS = """
  var scrollKey = 'orders:scroll';
  document.addEventListener('change', function (event) {
    var form = event.target.form;
    if (!form || !form.classList.contains('order-form')) { return; }
    sessionStorage.setItem(scrollKey, window.scrollY);
    form.requestSubmit();
  });
  document.querySelectorAll('form.keep-position').forEach(function (form) {
    form.addEventListener('submit', function () { sessionStorage.setItem(scrollKey, window.scrollY); });
  });
  // Saving reloads the page, so opened parts and the position are kept for this browser tab.
  document.querySelectorAll('details[data-key]').forEach(function (part) {
    var key = 'orders:' + part.dataset.key;
    var stored = sessionStorage.getItem(key);
    if (stored !== null) { part.open = stored === 'open'; }
    part.addEventListener('toggle', function () { sessionStorage.setItem(key, part.open ? 'open' : 'closed'); });
  });
  document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (event) { if (!confirm(form.dataset.confirm)) { event.preventDefault(); } });
  });
  if (sessionStorage.getItem(scrollKey) !== null) {
    window.scrollTo(0, Number(sessionStorage.getItem(scrollKey)));
    sessionStorage.removeItem(scrollKey);
  }
  document.querySelectorAll('a.jump').forEach(function (link) {
    link.addEventListener('click', function (event) {
      var order = document.getElementById(link.getAttribute('href').slice(1));
      if (!order) { return; }
      event.preventDefault();
      for (var part = order; part; part = part.parentElement.closest('details')) { part.open = true; }
      order.scrollIntoView({ block: 'center' });
    });
  });
  document.querySelectorAll('button.copy').forEach(function (button) {
    button.addEventListener('click', function () {
      var input = button.parentElement.querySelector('input');
      input.select();
      if (document.execCommand('copy')) { button.textContent = 'Kopiert'; setTimeout(function () { button.textContent = 'Kopieren'; }, 1500); }
    });
  });
"""


def handle_post(store: OrderStore, path: str, params: Mapping[str, Sequence[str]], load_priced_jobs: Callable[[], Sequence[PrintJob]]) -> str:
    """Apply a change from the orders tab.

    Parameters
    ----------
    store : OrderStore
        Receives the change.
    path : str
        One of `POST_PATHS`.
    params : mapping of str to sequence of str
        Decoded form data with the order ID in ``order_id``. `PATH_PAY` accepts
        several IDs.
    load_priced_jobs : callable
        Returns the prints from the job log with their cost. Only called to assign
        a print. May raise `PricesUnavailable`.

    Returns
    -------
    str
        Local path to redirect to. It contains an error code from `ERROR_TEXTS`
        if the change was rejected. In that case nothing has been stored.
    """
    form = {key: values[0] for key, values in params.items() if values}
    order_id = form.get("order_id", "")
    try:
        if path == PATH_UPDATE:
            store.update(order_id, parse_order_form(form))
        elif path == PATH_DELETE:
            store.delete(order_id)
        elif path == PATH_PAY:
            store.modify(lambda orders: mark_paid(orders, params.get("order_id", ())))
        elif path == PATH_ASSIGN:
            job = next((job for job in load_priced_jobs() if job.key == form.get("print_key")), None)
            if job is None:
                return f"/orders?error={ERROR_PRINT}"
            store.modify(lambda orders: print_matching.assign(orders, order_id, job))
        elif path == PATH_REMOVE_PRINT:
            store.modify(lambda orders: print_matching.remove(orders, order_id, form.get("print_key", "")))
        else:
            store.update(order_id, {"hidden": path == PATH_HIDE})
    except InvalidOrderInput as error:
        return f"/orders?error={error.field}"
    except print_matching.AlreadyAssigned:
        return f"/orders?error={ERROR_PRINT}"
    except print_matching.PricesUnavailable:
        return f"/orders?error={ERROR_SPOOLMAN}"
    except KeyError:
        return f"/orders?error={ERROR_MISSING}"
    except (OSError, ValueError) as error:
        LOGGER.error("Cannot change order: %s", error)
        return f"/orders?error={ERROR_STORAGE}"
    return "/orders?hidden=1" if path in (PATH_RESTORE, PATH_DELETE) else "/orders"


def count_open_orders(store: OrderStore) -> int | None:
    """Count visible orders that are not printed yet.

    Parameters
    ----------
    store : OrderStore
        Source of the orders.

    Returns
    -------
    int or None
        None if the order file cannot be read, so that the history page still
        works in that case.
    """
    try:
        orders = store.load()
    except (OSError, ValueError) as error:
        LOGGER.error("Cannot count orders: %s", error)
        return None
    return sum(1 for order in orders if not order.get("hidden") and order.get("status") != STATUS_PRINTED)


def render_navigation(active: str, open_orders: int | None) -> str:
    """Render the main tabs.

    Parameters
    ----------
    active : str
        ``history`` or ``orders``.
    open_orders : int or None
        Number shown next to the orders tab. Zero and None are not shown.

    Returns
    -------
    str
        HTML of the tabs.
    """
    count = f" ({open_orders})" if open_orders else ""
    tabs = (("history", "/", "Historie"), ("orders", "/orders", f"Aufträge{count}"))
    links = "".join(f'<a class="tab{" active" if key == active else ""}" href="{path}">{label}</a>' for key, path, label in tabs)
    return f'<nav class="tabs">{links}</nav>'


def render_import_notice(status: ImportStatus) -> str:
    """Explain why requests are missing from the list.

    Parameters
    ----------
    status : ImportStatus
        Result of the latest import.

    Returns
    -------
    str
        HTML of the notice. Empty if the import worked and nothing is waiting.
    """
    if status.failed:
        text = "Der letzte Abruf neuer Anfragen ist fehlgeschlagen. Er wird automatisch wiederholt. Details stehen im Log."
    elif status.list_is_full:
        text = (
            f"{status.waiting} neue Anfragen warten, weil schon {MAX_UNFINISHED_ORDERS} Aufträge nicht erledigt sind. "
            "Bei Spam: Schalte im Google Formular die Annahme von Antworten aus, lösche dort die Spam-Antworten "
            "und führe im Apps Script einmal updateExport aus."
        )
    elif status.waiting:
        text = (
            f"{status.waiting} weitere Anfragen warten. Übernommen werden höchstens {MAX_NEW_ORDERS_PER_IMPORT} "
            f"alle {POLL_INTERVAL // 60} Minuten, zum Schutz vor Spam."
        )
    else:
        return ""
    return f'<div class="notice" role="status">{html.escape(text)}</div>'


def render_orders_page(
    orders: Sequence[Order], show_hidden: bool, error: str = "", import_status: ImportStatus = ImportStatus(), jobs: Sequence[PrintJob] = ()
) -> str:
    """Render the orders tab.

    Parameters
    ----------
    orders : sequence of dict
        All orders, including hidden ones.
    show_hidden : bool
        Show only the hidden orders, with a button to restore them.
    error : str, optional
        Code from `ERROR_TEXTS`. Unknown codes are ignored.
    import_status : ImportStatus, optional
        Result of the latest import. Problems are shown above the list.
    jobs : sequence of PrintJob, optional
        Prints from the job log. Their cost is not used.

    Returns
    -------
    str
        Complete HTML document.
    """
    visible = [order for order in orders if not order.get("hidden")]
    hidden = [order for order in orders if order.get("hidden")]
    open_count = sum(1 for order in visible if order.get("status") != STATUS_PRINTED)
    if show_hidden:
        content = "".join(_render_hidden_order(order) for order in hidden) or '<div class="empty">Keine ausgeblendeten Aufträge.</div>'
        side_link = '<a class="side" href="/orders">← Zurück zu den Aufträgen</a>'
    else:
        content = _render_people(summarize_people(orders)) + _render_groups(visible, print_matching.list_unassigned(orders, jobs))
        side_link = f'<a class="primary" href="{PATH_NEW}">+ Neuer Auftrag</a><a class="side" href="/orders?hidden=1">Ausgeblendete ({len(hidden)})</a>'
    body = f'<div class="top"><h1>Aufträge</h1>{render_navigation("orders", open_count)}{side_link}</div>{render_error(error)}{render_import_notice(import_status)}{content}'
    return render_document("Aufträge", body, _JS)


def render_document(title: str, body: str, script: str = "") -> str:
    """Wrap content in a complete page with the style of the orders tab.

    Parameters
    ----------
    title : str
        Plain text for the browser tab.
    body : str
        HTML content. The caller must have escaped it.
    script : str, optional
        JavaScript that runs after the content.

    Returns
    -------
    str
        Complete HTML document.
    """
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{_CSS}</style></head><body><div class="wrap">
  {body}
</div><script>{script}</script></body></html>"""


def render_error(error: str) -> str:
    """Render an error message.

    Parameters
    ----------
    error : str
        Code from `ERROR_TEXTS`.

    Returns
    -------
    str
        HTML of the message. Empty for unknown codes.
    """
    return f'<div class="error" role="alert">{html.escape(ERROR_TEXTS[error])}</div>' if error in ERROR_TEXTS else ""


def _render_people(people: Sequence[PersonSummary]) -> str:
    """Render the amounts per person in a section that is closed at first."""
    if not people:
        return ""
    total_due = sum(person.due_eur for person in people)
    due_html = f' <span class="muted">· {format_number(total_due)} € zu zahlen</span>' if total_due else ""
    cards = "".join(_render_person(person) for person in people)
    return f'<details class="group" data-key="group:people"><summary>Pro Person ({len(people)}){due_html}</summary>{cards}</details>'


def _render_person(person: PersonSummary) -> str:
    """Render the amounts of one person, which open the list of orders."""
    badges = []
    if person.due_eur:
        is_incomplete = any(_is_cost_incomplete(order) for order in person.due_orders)
        warning = f' <span title="{_COST_WARNING}">⚠️</span>' if is_incomplete else ""
        badges.append(f'<span class="badge due">{format_number(person.due_eur)} € zu zahlen{warning}</span>')
    if person.unpriced:
        badges.append(f'<span class="badge due">{person.unpriced} ohne Preis</span>')
    if person.upcoming_eur:
        badges.append(f'<span class="badge" title="Bisher bekannter Preis der Aufträge, die noch nicht gedruckt sind">{format_number(person.upcoming_eur)} € noch nicht gedruckt</span>')
    if person.paid_eur:
        badges.append(f'<span class="badge settled">{format_number(person.paid_eur)} € bezahlt</span>')
    count = f"{len(person.orders)} {'Auftrag' if len(person.orders) == 1 else 'Aufträge'}"
    rows = "".join(_render_person_order(order) for order in person.orders)
    return (
        f'<details class="person" data-key="person:{html.escape(person.key, quote=True)}"><summary><strong>{html.escape(person.name)}</strong>'
        f'<span class="muted">{count}</span>{"".join(badges)}</summary>{rows}{_render_pay_button(person)}</details>'
    )


def _render_pay_button(person: PersonSummary) -> str:
    """Render a button that marks the due orders of a person as paid, after a question."""
    if not person.due_orders:
        return ""
    count = len(person.due_orders)
    question = f"{count} {'gedruckten Auftrag' if count == 1 else 'gedruckte Aufträge'} von {person.name} ({format_number(person.due_eur)} €) als bezahlt markieren?"
    if person.unpriced:
        question += f" Ohne Preis: {person.unpriced}."
    ids = "".join(f'<input type="hidden" name="order_id" value="{html.escape(order["id"], quote=True)}">' for order in person.due_orders)
    return f'<form class="keep-position" method="post" action="{PATH_PAY}" data-confirm="{html.escape(question, quote=True)}">{ids}<button type="submit">Alles bezahlt</button></form>'


def _render_person_order(order: Order) -> str:
    """Render one line with status and price, linked to the order if it is on the page."""
    name = html.escape(order["name"])
    if order.get("hidden"):
        name_html = f'<span>{name} <span class="muted">(ausgeblendet)</span></span>'
    else:
        name_html = f'<span><a class="jump" href="#{html.escape(order["id"], quote=True)}">{name}</a></span>'
    price = order_price(order)
    price_text = "ohne Preis" if price is None else f"{format_number(price)} €"
    if price is not None and _is_cost_incomplete(order):
        price_text += f' <span title="{_COST_WARNING}">⚠️</span>'
    status = STATUS_LABELS.get(order.get("status", STATUS_OPEN), "")
    paid = "bezahlt" if order.get("paid") else "nicht bezahlt"
    return f'<div class="person-order">{name_html}<span class="muted">{status} · {paid}</span><span>{price_text}</span></div>'


def _is_cost_incomplete(order: Order) -> bool:
    """Tell whether the calculated price of an order is too low because something is missing."""
    if order.get("price_eur") is not None or order_price(order) is None:
        return False
    entries = order.get("prints", ())
    return not all(entry["cost_is_complete"] for entry in entries) or (order.get("status") == STATUS_PRINTED and not entries)


def _render_groups(orders: Sequence[Order], unassigned_jobs: Sequence[PrintJob]) -> str:
    """Render the visible orders by status, printed ones collapsed."""
    if not orders:
        return '<div class="empty">Noch keine Aufträge. Neue Anfragen aus dem Formular erscheinen nach etwa 10 Minuten.</div>'
    parts = []
    for status, label in STATUS_LABELS.items():
        group = sorted((o for o in orders if o.get("status") == status), key=lambda o: o.get("submitted_at", ""), reverse=status == STATUS_PRINTED)
        if group:
            is_open = "" if status == STATUS_PRINTED else " open"
            cards = "".join(_render_order(order, unassigned_jobs) for order in group)
            unpaid = sum(1 for order in group if not order.get("paid")) if status == STATUS_PRINTED else 0
            unpaid_html = f' <span class="muted">· {unpaid} nicht bezahlt</span>' if unpaid else ""
            parts.append(f'<details class="group" data-key="group:{status}"{is_open}><summary>{label} ({len(group)}){unpaid_html}</summary>{cards}</details>')
    return "".join(parts)


def _render_order(order: Order, unassigned_jobs: Sequence[PrintJob]) -> str:
    """Render one order: a short line that opens the editable details.

    Changes are saved as soon as a field is left.
    """
    order_id = html.escape(order["id"], quote=True)
    status = order.get("status", STATUS_OPEN)
    price = order.get("price_eur")
    price_text = "" if price is None else format_number(price)
    parts_cost = order.get("parts_cost_eur")
    parts_cost_text = "" if parts_cost is None else format_number(parts_cost)
    automatic_price = order_price({**order, "price_eur": None})
    price_hint = "" if automatic_price is None else f"auto {format_number(automatic_price)}"
    suggestions = print_matching.list_suggestions(order, unassigned_jobs)
    material = order.get("color_material")
    material_html = f"<span>Farbe / Material: <strong>{html.escape(material)}</strong></span>" if material else ""
    options = "".join(f'<option value="{key}"{" selected" if key == status else ""}>{label}</option>' for key, label in STATUS_LABELS.items())
    return f"""
  <details class="order {html.escape(status, quote=True)}{" paid" if order.get("paid") else ""}" id="{order_id}" data-key="order:{order_id}">
    {_render_summary(order, bool(suggestions))}<div class="body">
    <form class="order-form" id="form-{order_id}" method="post" action="{PATH_UPDATE}">
      <input type="hidden" name="order_id" value="{order_id}">
      <div class="name">
        <label>Auftrag: <input type="text" name="name" value="{html.escape(order["name"], quote=True)}" maxlength="40" autocomplete="off"></label>
        <button type="button" class="copy" title="Name für den Druck kopieren">Kopieren</button>
        <label>Für: <input type="text" name="first_name" value="{html.escape(order.get("first_name", ""), quote=True)}" maxlength="40" autocomplete="off"></label>
        <span class="muted">{_format_time(order.get("submitted_at", ""))}</span>
      </div>
      <div class="specs"><span>Stückzahl: <strong>{int(order.get("quantity", 1))}</strong></span>{material_html}</div>
      {_render_model(order)}{_render_text("Anmerkung", order.get("note"))}
      <div class="parts"><span>Zusatzteile:</span>
        <input type="text" name="extra_parts" value="{html.escape(order.get("extra_parts", ""), quote=True)}" aria-label="Zusatzteile" placeholder="z. B. Lampenkit oder Schrauben" maxlength="{MAX_PARTS_LENGTH}" autocomplete="off">
        <label>Kosten (€) <input type="text" name="parts_cost" value="{parts_cost_text}" placeholder="0,00" title="Kommt zu den Kosten der Drucke dazu" inputmode="decimal" autocomplete="off"></label>
        <label><input type="checkbox" name="parts_to_order"{" checked" if order.get("parts_to_order") else ""}> noch bestellen</label>
      </div>
    </form>
    <div class="controls">
      <label>Status <select name="status" form="form-{order_id}">{options}</select></label>
      <label>Preis (€) <input type="text" name="price" form="form-{order_id}" value="{price_text}" placeholder="{price_hint}" title="Leer: Kosten der Drucke und der Zusatzteile. Ein eigener Preis gilt für alles zusammen." inputmode="decimal" autocomplete="off"></label>
      <label title="Der Auftrag ist gedruckt, sobald so viele Drucke gelungen sind">Drucke nötig <input type="text" name="prints_needed" form="form-{order_id}" value="{int(order.get("prints_needed", 1))}" inputmode="numeric" maxlength="2" autocomplete="off"></label>
      <label>Bezahlt <input type="checkbox" name="paid" form="form-{order_id}"{" checked" if order.get("paid") else ""}></label>
      <div class="actions"><a href="{PATH_EDIT}?id={quote(order["id"], safe="")}">Bearbeiten</a>{_render_button(PATH_HIDE, order_id, "Ausblenden")}</div>
    </div>{_render_prints(order, suggestions, unassigned_jobs)}</div>
  </details>"""


def _render_prints(order: Order, suggestions: Sequence[PrintJob], unassigned_jobs: Sequence[PrintJob]) -> str:
    """Render the assigned prints and the selection to assign another one."""
    order_id = html.escape(order["id"], quote=True)
    entries = order.get("prints", ())
    rows = []
    for entry in entries:
        failed = "" if entry["succeeded"] else " · abgebrochen"
        warning = "" if entry["cost_is_complete"] else f' <span title="{_COST_WARNING}">⚠️</span>'
        rows.append(
            f'<form class="print keep-position" method="post" action="{PATH_REMOVE_PRINT}"><span>{html.escape(entry["name"])}</span>'
            f'<span class="muted">{html.escape(_format_print_time(entry["start"]))}{failed} · {entry["grams"]:.0f} g</span><span>{format_number(entry["cost_eur"])} €{warning}</span>'
            f'<input type="hidden" name="order_id" value="{order_id}"><input type="hidden" name="print_key" value="{html.escape(entry["key"], quote=True)}">'
            '<button type="submit" title="Der Druck wird danach nicht mehr automatisch zugeordnet">Entfernen</button></form>'
        )
    suggested_keys = {job.key for job in suggestions}
    others = [job for job in unassigned_jobs if job.key not in suggested_keys]
    options = _render_print_options("Passt vielleicht", suggestions) + _render_print_options("Letzte Drucke", others)
    selection = (
        f'<form class="assign keep-position" method="post" action="{PATH_ASSIGN}"><input type="hidden" name="order_id" value="{order_id}">'
        f'<select name="print_key" aria-label="Druck" required><option value="">Druck auswählen …</option>{options}</select><button type="submit">Zuordnen</button></form>'
        if options
        else ""
    )
    progress = f"<span>Drucke: {count_successful_prints(order)} von {int(order.get('prints_needed', 1))}</span>"
    return f'<div class="prints">{progress}{"".join(rows)}{selection}</div>'


def _render_print_options(label: str, jobs: Sequence[PrintJob]) -> str:
    """Render the newest prints as a group of a selection list."""
    options = "".join(
        f'<option value="{html.escape(job.key, quote=True)}">{html.escape(_format_print_time(job.start))} · {html.escape(job.name)}{"" if job.succeeded else " (abgebrochen)"}</option>'
        for job in jobs[:MAX_LISTED_PRINTS]
    )
    return f'<optgroup label="{label}">{options}</optgroup>' if options else ""


def _render_summary(order: Order, has_suggestions: bool) -> str:
    """Render the headline of an order, which opens and closes the details."""
    facts = [order.get("first_name", ""), f"{int(order.get('quantity', 1))} Stück", order.get("color_material", "")]
    short = html.escape(" · ".join(fact for fact in facts if fact), quote=True)
    badges = []
    if order.get("parts_to_order"):
        badges.append('<span class="badge to-order">noch bestellen</span>')
    if has_suggestions:
        badges.append('<span class="badge suggestion">passender Druck?</span>')
    if order.get("prints") and order.get("status") != STATUS_PRINTED:
        badges.append(f'<span class="badge">{count_successful_prints(order)} von {int(order.get("prints_needed", 1))} gedruckt</span>')
    price = order_price(order)
    if price is not None:
        warning = f' <span title="{_COST_WARNING}">⚠️</span>' if _is_cost_incomplete(order) else ""
        badges.append(f'<span class="badge">{format_number(price)} €{warning}</span>')
    if order.get("paid"):
        badges.append('<span class="badge">bezahlt</span>')
    return f'<summary><strong>{html.escape(order["name"])}</strong><span class="short" title="{short}">{short}</span>{"".join(badges)}</summary>'


def _render_hidden_order(order: Order) -> str:
    """Render a hidden order with buttons to restore or delete it."""
    order_id = html.escape(order["id"], quote=True)
    return f"""
  <div class="order hidden-order"><div><strong>{html.escape(order["name"])}</strong>
    <div class="muted">{html.escape(order.get("first_name", ""))} · {_format_time(order.get("submitted_at", ""))}</div></div>
    {_render_button(PATH_RESTORE, order_id, "Wiederherstellen")}
    {_render_button(PATH_DELETE, order_id, "Löschen", f'Auftrag „{order["name"]}“ endgültig löschen? Das lässt sich nicht rückgängig machen.')}</div>"""


def _render_button(path: str, escaped_order_id: str, label: str, question: str = "") -> str:
    """Render a button that posts the order ID to a path, after a question if given."""
    confirm = f' data-confirm="{html.escape(question, quote=True)}"' if question else ""
    danger = ' class="danger"' if question else ""
    return (
        f'<form method="post" action="{path}"{confirm}><input type="hidden" name="order_id" value="{escaped_order_id}">'
        f'<button type="submit"{danger}>{label}</button></form>'
    )


def _render_model(order: Order) -> str:
    """Render the model link or, without a link, the description."""
    link = order.get("model_link") or ""
    link_html = ""
    if link:
        safe_link = web_link(link)
        host = (urlsplit(safe_link).hostname or "").removeprefix("www.")
        shown = (
            f'<a href="{html.escape(safe_link, quote=True)}" target="_blank" rel="noopener noreferrer">Modell auf {html.escape(host)} öffnen</a>'
            if safe_link
            else f"<b>Link:</b> {html.escape(link)}"
        )
        link_html = f'<div class="text">{shown}</div>'
    return link_html + _render_text("Beschreibung", order.get("description"))


def _render_text(label: str, text: str | None) -> str:
    """Render a free text with clickable web links, or nothing if it is empty."""
    if not text:
        return ""
    parts = []
    for part in _URL_IN_TEXT.split(text):
        escaped = html.escape(part, quote=True)
        parts.append(f'<a href="{escaped}" target="_blank" rel="noopener noreferrer">{escaped}</a>' if _URL_IN_TEXT.fullmatch(part) else escaped)
    return f'<div class="text"><b>{label}:</b> {"".join(parts)}</div>'


def format_number(value: float) -> str:
    """Format an amount with two decimals and a comma.

    Parameters
    ----------
    value : float
        Amount in EUR.

    Returns
    -------
    str
        For example ``2,50``. The unit is not included.
    """
    return f"{value:.2f}".replace(".", ",")


def _format_print_time(start: str) -> str:
    """Shorten the local start time of a print to day, month and time."""
    try:
        return datetime.strptime(start, "%Y-%m-%d %H:%M:%S").strftime("%d.%m. %H:%M")
    except ValueError:
        return start


def _format_time(submitted_at: str) -> str:
    """Convert a UTC time into local German notation."""
    try:
        return datetime.fromisoformat(submitted_at).astimezone().strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return ""
