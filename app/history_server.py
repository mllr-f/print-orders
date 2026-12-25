import csv
import html
import io
import json
import logging
import os
import re
import threading
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import order_form
import orders
import orders_page
import print_matching

JOBS_PATH = os.environ.get("JOBS_PATH", "/app/data/jobs.jsonl")
SETTINGS_PATH = os.environ.get("SETTINGS_PATH", "/app/data/cost_settings.json")
PROJECTS_PATH = os.environ.get("PROJECTS_PATH", "/app/data/projects.json")
HIDDEN_PATH = os.environ.get("HIDDEN_PATH", "/app/data/hidden_jobs.json")
ORDERS_PATH = os.environ.get("ORDERS_PATH", "/app/data/orders.json")
ORDERS_CSV_URL = os.environ.get("ORDERS_CSV_URL", "").strip()
ORDER_STORE = orders.OrderStore(Path(ORDERS_PATH))
SPOOLMAN_URL = os.environ.get("SPOOLMAN_URL", "http://spoolman:8000/api/v1").rstrip("/")
DEFAULT_KWH_PRICE = float(os.environ.get("KWH_PRICE", "0.30"))
DEFAULT_PRINTER_WATTS = float(os.environ.get("PRINTER_WATTS", "120"))
PORT = int(os.environ.get("PORT", "8085"))
CONNECTION_TIMEOUT = 30  # s, closes connections that a browser opens but does not use

# Changes read, modify and write whole files, so only one may run at a time.
CHANGE_LOCK = threading.Lock()


def load_settings():
    kwh_price = DEFAULT_KWH_PRICE
    printer_watts = DEFAULT_PRINTER_WATTS
    if os.path.exists(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            kwh_price = float(data.get("kwh_price", kwh_price))
            printer_watts = float(data.get("printer_watts", printer_watts))
        except Exception:
            pass
    return kwh_price, printer_watts


def save_settings(kwh_price, printer_watts):
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump({"kwh_price": kwh_price, "printer_watts": printer_watts}, f, indent=2)


def load_projects():
    if os.path.exists(PROJECTS_PATH):
        try:
            with open(PROJECTS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_project_assignment(job_key, project_name):
    projects = load_projects()
    projects[job_key] = project_name.strip()
    with open(PROJECTS_PATH, "w", encoding="utf-8") as f:
        json.dump(projects, f, indent=2, ensure_ascii=False)


def load_hidden_jobs():
    if os.path.exists(HIDDEN_PATH):
        try:
            with open(HIDDEN_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return set(data)
        except Exception:
            pass
    return set()


def hide_job(job_key):
    hidden = load_hidden_jobs()
    hidden.add(job_key)
    with open(HIDDEN_PATH, "w", encoding="utf-8") as f:
        json.dump(sorted(hidden), f, indent=2, ensure_ascii=False)


def hide_jobs(keys):
    hidden = load_hidden_jobs()
    hidden.update(k for k in keys if k)
    with open(HIDDEN_PATH, "w", encoding="utf-8") as f:
        json.dump(sorted(hidden), f, indent=2, ensure_ascii=False)


def unhide_jobs(keys):
    hidden = load_hidden_jobs()
    hidden.difference_update(keys)
    with open(HIDDEN_PATH, "w", encoding="utf-8") as f:
        json.dump(sorted(hidden), f, indent=2, ensure_ascii=False)


def reset_all_history():
    with open(JOBS_PATH, "w", encoding="utf-8") as f:
        f.write("")
    with open(HIDDEN_PATH, "w", encoding="utf-8") as f:
        json.dump([], f)
    with open(PROJECTS_PATH, "w", encoding="utf-8") as f:
        json.dump({}, f)


def guess_project(model_name, known_projects=None):
    clean = re.sub(r"\.(gcode\.)?3mf$", "", model_name, flags=re.IGNORECASE).strip()
    m = re.match(r"^(.+?)[ _-]+plate[ _-]?\d+$", clean, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    if known_projects:
        for proj in sorted(known_projects, key=len, reverse=True):
            if proj and re.match(rf"^{re.escape(proj)}(?:[ _-]+|$)", clean, flags=re.IGNORECASE):
                return proj
    return ""


def format_duration(total_sec):
    sec = max(0, int(total_sec))
    h, rem = divmod(sec, 3600)
    m, _ = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def fetch_spools():
    try:
        req = urllib.request.Request(f"{SPOOLMAN_URL}/spool?allow_archived=true", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        spools = {}
        for s in data:
            sid = s.get("id")
            fil = s.get("filament") or {}
            price = s.get("price") if s.get("price") is not None else fil.get("price")
            weight = s.get("initial_weight") or fil.get("weight") or 1000.0
            per_g = (float(price) / float(weight)) if (price is not None and float(weight) > 0) else 0.0
            vendor = (fil.get("vendor") or {}).get("name", "")
            mat = fil.get("material", "")
            name = fil.get("name", f"Spule #{sid}")
            label = f"#{sid} {vendor} {name} ({mat})".strip()
            short = f"#{sid} {name}" + (f" · {mat}" if mat else "")
            color = (fil.get("color_hex") or "")[:6]
            spools[sid] = {"per_g": per_g, "label": label, "has_price": price is not None, "short": short, "color": color}
        return spools
    except Exception:
        return {}


def parse_jobs(kwh_price, printer_watts, spools=None):
    if spools is None:
        spools = fetch_spools()
    saved_projects = load_projects()
    hidden_jobs = load_hidden_jobs()
    rows = []
    if not os.path.exists(JOBS_PATH):
        return rows

    raw_jobs = []
    with open(JOBS_PATH, "r", encoding="utf-8") as f:
        for idx, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                j = json.loads(line)
                raw_jobs.append((idx, j))
            except Exception:
                continue

    known_projects = {p for p in saved_projects.values() if p}
    for _, j in raw_jobs:
        gp = guess_project(j.get("name") or "")
        if gp:
            known_projects.add(gp)

    for idx, j in raw_jobs:
            start_s = j.get("start", "")
            done_s = j.get("done_at", "")
            job_name = j.get("name") or "Unbenannt"
            job_key = f"{start_s}|{job_name}"
            project = saved_projects[job_key] if job_key in saved_projects else guess_project(job_name, known_projects)

            sec = 0
            duration_h = 0.0
            duration_str = "-"
            try:
                t0 = datetime.strptime(start_s, "%Y-%m-%d %H:%M:%S")
                t1 = datetime.strptime(done_s, "%Y-%m-%d %H:%M:%S")
                sec = max(0, int((t1 - t0).total_seconds()))
                duration_h = sec / 3600.0
                duration_str = format_duration(sec)
            except Exception:
                pass

            total_g = 0.0
            fil_cost = 0.0
            spool_labels = []
            spool_items = []
            missing_price = False

            for u in j.get("used") or []:
                g = float(u.get("g") or 0.0)
                sid = u.get("spool")
                total_g += g
                info = spools.get(sid)
                if info:
                    fil_cost += g * info["per_g"]
                    spool_labels.append(f"{info['label']} ({g:.1f}g)")
                    spool_items.append({"color": info["color"], "text": info["short"], "g": g})
                    if not info["has_price"]:
                        missing_price = True
                else:
                    spool_labels.append(f"Spule #{sid if sid is not None else '?'} ({g:.1f}g)")
                    spool_items.append({"color": "", "text": f"Spule #{sid if sid is not None else '?'}", "g": g})
                    missing_price = True

            power_cost = (duration_h * (printer_watts / 1000.0)) * kwh_price
            rows.append({
                "line_idx": idx,
                "job_key": job_key,
                "hidden": job_key in hidden_jobs,
                "project": project,
                "start": start_s,
                "name": job_name,
                "status": j.get("end") or "-",
                "duration_sec": sec,
                "duration_str": duration_str,
                "grams": total_g,
                "spools": ", ".join(spool_labels) if spool_labels else "-",
                "spool_items": spool_items,
                "fil_cost": fil_cost,
                "power_cost": power_cost,
                "total_cost": fil_cost + power_cost,
                "missing_price": missing_price,
            })

    rows.reverse()
    return rows


def load_print_jobs(spools):
    """Return the visible prints of the history for the orders tab.

    Parameters
    ----------
    spools : dict
        Result of `fetch_spools`. With an empty one, the costs are incomplete.

    Returns
    -------
    list of PrintJob
        Without prints that have no valid start time.
    """
    jobs = []
    for row in parse_jobs(*load_settings(), spools):
        start = _parse_start(row["start"])
        if start is None or row["hidden"]:
            continue
        jobs.append(print_matching.PrintJob(
            key=row["job_key"],
            name=row["name"],
            start=row["start"],
            finished_at=(start + timedelta(seconds=row["duration_sec"])).astimezone(),
            succeeded=row["status"] == "FINISH",
            grams=row["grams"],
            cost_eur=row["total_cost"],
            cost_is_complete=not row["missing_price"] and row["grams"] > 0,
        ))
    return jobs


def load_priced_print_jobs():
    """Return the visible prints with their cost.

    Raises
    ------
    PricesUnavailable
        If Spoolman does not answer or has no spools.
    """
    spools = fetch_spools()
    if not spools:
        raise print_matching.PricesUnavailable
    return load_print_jobs(spools)


def assign_new_prints():
    """Assign new prints to the orders with the same name.

    Runs before a page is shown. Spoolman is only asked if there is something to
    assign. Problems are logged, so that the page still works.
    """
    logger = logging.getLogger(__name__)
    try:
        if not print_matching.find_matches(ORDER_STORE.load(), load_print_jobs({})):
            return
        jobs = load_priced_print_jobs()
        count = ORDER_STORE.modify(lambda stored_orders: print_matching.assign_matches(stored_orders, jobs))
        logger.info("Assigned %d print(s) to orders", count)
    except print_matching.PricesUnavailable:
        logger.warning("Prints are not assigned yet because Spoolman does not answer")
    except (OSError, ValueError) as error:
        logger.error("Cannot assign prints: %s", error)


import re as _re
from datetime import timedelta

MONTHS_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]
_HEX6 = _re.compile(r"^[0-9a-fA-F]{6}$")

EXTRA_CSS = (
    "  th, td { padding: 7px 10px; }\n"
    "  tbody tr:hover { background: #263244; }\n"
    "  .proj-form input { background: transparent; border-color: transparent; width: 130px; }\n"
    "  tr:hover .proj-form input, .proj-form input:focus { background: #111827; border-color: #374151; }\n"
    "  .proj-form input::placeholder { color: #6b7280; }\n"
    "  .del-btn { opacity: 0; transition: opacity .12s; }\n"
    "  tr:hover .del-btn, .del-btn:focus { opacity: 1; }\n"
    "  @media (hover: none) { .del-btn { opacity: 1; } }\n"
    "  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; border: 1px solid #6b7280; vertical-align: middle; }\n"
    "  .sp { white-space: normal; }\n"
    "  .tgroup { margin-bottom: 12px; border: 1px solid #374151; border-radius: 10px; overflow: hidden; background: #1f2937; }\n"
    "  .tgroup > summary { cursor: pointer; list-style: none; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; padding: 10px 16px; background: #0f172a; font-weight: 700; }\n"
    "  .tgroup > summary::-webkit-details-marker { display: none; }\n"
    "  .gt::before { content: '\\25B8  '; color: #9ca3af; }\n"
    "  .tgroup[open] .gt::before { content: '\\25BE  '; }\n"
    "  .gm { color: #9ca3af; font-weight: 400; font-size: 0.85rem; }\n"
    "  .gm strong { color: #34d399; }\n"
    "  .tgroup table { border-radius: 0; }\n"
    "  .searchbox { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 220px; }\n"
    "  .searchbox input { flex: 1; max-width: 340px; background: #1f2937; color: #f3f4f6; border: 1px solid #4b5563; border-radius: 7px; padding: 6px 10px; font-size: 0.88rem; }\n"
    "  .mini { background: #1f2937; color: #9ca3af; border: 1px solid #4b5563; border-radius: 7px; padding: 6px 10px; font-size: 0.82rem; cursor: pointer; }\n"
    "  .mini:hover { color: #f3f4f6; }\n"
    "  tr.bundle { cursor: pointer; background: #222c3d; }\n"
    "  tr.bundle td:nth-child(3)::before { content: '\\25B8  '; color: #9ca3af; }\n"
    "  tr.bundle.open td:nth-child(3)::before { content: '\\25BE  '; }\n"
    "  tr.bchild { display: none; }\n"
    "  tr.bchild.show { display: table-row; }\n"
    "  tr.bchild td { background: #18212f; font-size: 0.85rem; }\n"
    "  tr.bchild td:first-child { padding-left: 26px; }\n"
    "  td:nth-child(2), td:nth-child(3), td:nth-child(7) { overflow-wrap: anywhere; }\n"
    "  td:nth-child(2) { max-width: 150px; }\n"
    "  .tgroup { overflow-x: auto; }\n"
    "  tr.pbundle { cursor: pointer; background: #1c2a44; }\n"
    "  tr.pbundle td:nth-child(2)::before { content: '\\25B8  '; color: #9ca3af; }\n"
    "  tr.pbundle.open td:nth-child(2)::before { content: '\\25BE  '; }\n"
    "  tr.phide { display: none !important; }\n"
    "  body.searching tr.phide:not(.bchild):not([style*='display: none']) { display: table-row !important; }\n"
    "  tr[data-p] td:first-child { padding-left: 26px; }\n"
    "  td:first-child { position: relative; }\n"
    "  .rowsel, .grpsel { display: none; position: absolute; left: 8px; top: 11px; margin: 0; cursor: pointer; }\n"
    "  body.selmode .rowsel, body.selmode .grpsel { display: block; }\n"
    "  body.selmode td:first-child { padding-left: 30px; }\n"
    "  body.selmode tr[data-p] td:first-child, body.selmode tr.bchild td:first-child { padding-left: 46px; }\n"
    "  .mini.on { background: #3b82f6; color: #fff; border-color: #3b82f6; }\n"
    "  .dt { display: inline-block; }\n"
    "  .selbar { position: fixed; left: 50%; transform: translateX(-50%); bottom: 18px; background: #0f172a; border: 1px solid #3b82f6; border-radius: 10px; padding: 10px 16px; box-shadow: 0 6px 24px rgba(0,0,0,.5); z-index: 20; }\n"
    "  .selbar[hidden] { display: none; }\n"
    "  .selbar form { display: flex; gap: 12px; align-items: center; margin: 0; }\n"
)

EXTRA_JS = (
    "(function(){\n"
    "  var q = document.getElementById('q');\n"
    "  var groups = [].slice.call(document.querySelectorAll('details.tgroup'));\n"
    "  function key(d){ return 'hist:' + d.getAttribute('data-gid'); }\n"
    "  function want(d){ var v = null; try { v = localStorage.getItem(key(d)); } catch(e) {} if (v === '1') return true; if (v === '0') return false; return d.hasAttribute('data-open'); }\n"
    "  function save(d, on){ try { localStorage.setItem(key(d), on ? '1' : '0'); } catch(e) {} }\n"
    "  groups.forEach(function(d){ d.open = want(d); d.querySelector('summary').addEventListener('click', function(){ save(d, !d.open); }); });\n"
    "  function apply(){\n"
    "    var t = q.value.trim().toLowerCase();\n"
    "    document.body.classList.toggle('searching', !!t);\n"
    "    document.querySelectorAll('tr[data-search]').forEach(function(r){ r.style.display = (!t || r.getAttribute('data-search').indexOf(t) > -1) ? '' : 'none'; });\n"
    "    document.querySelectorAll('details.tgroup, .group-box').forEach(function(c){\n"
    "      var all = c.querySelectorAll('tr[data-search]'); if (!all.length) return;\n"
    "      var vis = 0; all.forEach(function(r){ if (r.style.display !== 'none') vis++; });\n"
    "      c.style.display = (!t || vis > 0) ? '' : 'none';\n"
    "      if (c.tagName === 'DETAILS') { c.open = t ? vis > 0 : want(c); }\n"
    "    });\n"
    "  }\n"
    "  document.querySelectorAll('tr.bundle').forEach(function(b){ b.addEventListener('click', function(){ var id = b.getAttribute('data-bid'); var on = !b.classList.contains('open'); b.classList.toggle('open', on); document.querySelectorAll('tr.bchild[data-b=' + id + ']').forEach(function(r){ r.classList.toggle('show', on); }); }); });\n"
    "  document.querySelectorAll('tr[data-p]').forEach(function(r){ r.classList.add('phide'); });\n"
    "  document.querySelectorAll('tr.pbundle').forEach(function(b){ b.addEventListener('click', function(){ var id = b.getAttribute('data-pid'); var on = !b.classList.contains('open'); b.classList.toggle('open', on); document.querySelectorAll('tr[data-p=' + id + ']').forEach(function(r){ r.classList.toggle('phide', !on); }); }); });\n"
    "  function selRows(){ return [].slice.call(document.querySelectorAll('input.rowsel:checked')); }\n"
    "  function updBar(){ var rs = selRows(), sum = 0; rs.forEach(function(c){ sum += parseFloat(c.getAttribute('data-cost')) || 0; }); document.getElementById('selbar').hidden = rs.length === 0; document.getElementById('selinfo').textContent = rs.length + ' ausgewählt · ' + sum.toFixed(2) + ' €'; }\n"
    "  document.querySelectorAll('input.rowsel').forEach(function(c){ c.addEventListener('change', updBar); });\n"
    "  document.querySelectorAll('input.grpsel').forEach(function(g){ g.addEventListener('click', function(e){ e.stopPropagation(); }); g.addEventListener('change', function(){ var tr = g.closest('tr'); var id = tr.getAttribute('data-bid'); var sel = id ? 'tr.bchild[data-b=' + id + '] input.rowsel' : 'tr[data-p=' + tr.getAttribute('data-pid') + '] input.rowsel'; document.querySelectorAll(sel).forEach(function(c){ if (c.closest('tr').style.display !== 'none') c.checked = g.checked; }); updBar(); }); });\n"
    "  document.getElementById('selclear').addEventListener('click', function(){ document.querySelectorAll('input.rowsel, input.grpsel').forEach(function(c){ c.checked = false; }); updBar(); });\n"
    "  document.getElementById('selform').addEventListener('submit', function(e){ var rs = selRows(); if (!rs.length) { e.preventDefault(); return; } var sum = 0; rs.forEach(function(c){ sum += parseFloat(c.getAttribute('data-cost')) || 0; }); if (!confirm(rs.length + ' Einträge (' + sum.toFixed(2) + ' €) aus der Liste entfernen? Die All-Time-Statistik bleibt erhalten, unter Ausgeblendete lassen sie sich wiederherstellen.')) { e.preventDefault(); return; } var f = e.target; f.querySelectorAll('input[name=job_key]').forEach(function(x){ x.remove(); }); rs.forEach(function(c){ var h = document.createElement('input'); h.type = 'hidden'; h.name = 'job_key'; h.value = c.value; f.appendChild(h); }); });\n"
    "  document.getElementById('selmode').addEventListener('click', function(){ var on = !document.body.classList.contains('selmode'); document.body.classList.toggle('selmode', on); this.classList.toggle('on', on); this.textContent = on ? 'Auswahl beenden' : 'Auswählen'; if (!on) { document.querySelectorAll('input.rowsel, input.grpsel').forEach(function(c){ c.checked = false; }); updBar(); } });\n"
    "  q.addEventListener('input', apply);\n"
    "  document.getElementById('expand').addEventListener('click', function(){ groups.forEach(function(d){ d.open = true; save(d, true); }); });\n"
    "  document.getElementById('collapse').addEventListener('click', function(){ groups.forEach(function(d){ d.open = false; save(d, false); }); });\n"
    "})();\n"
)


def _parse_start(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def group_rows_by_time(rows, now=None):
    now = now or datetime.now()
    cutoff = now - timedelta(days=7)
    recent, months, unknown = [], {}, []
    for r in rows:
        t = _parse_start(r.get("start", ""))
        if t is None:
            unknown.append(r)
        elif t >= cutoff:
            recent.append(r)
        else:
            months.setdefault((t.year, t.month), []).append(r)
    groups = []
    if recent:
        groups.append(("Letzte 7 Tage", recent, True))
    for ym in sorted(months, reverse=True):
        label = f"{MONTHS_DE[ym[1] - 1]} {ym[0]}"
        if ym == (now.year, now.month):
            label += " (älter als 7 Tage)"
        groups.append((label, months[ym], False))
    if unknown:
        groups.append(("Ohne Datum", unknown, False))
    return groups


def render_bundle(items, b):
    first = items[0]
    starts = sorted(x["start"] for x in items)
    statuses = {x["status"] for x in items}
    if len(statuses) == 1:
        st = next(iter(statuses))
        cls = "ok" if st == "FINISH" else "fail"
        badge = f"<span class='badge {cls}'>{html.escape(st)}</span>"
    else:
        badge = "<span class='badge fail'>gemischt</span>"
    dur = format_duration(sum(x["duration_sec"] for x in items))
    g = sum(x["grams"] for x in items)
    fc = sum(x["fil_cost"] for x in items)
    pc = sum(x["power_cost"] for x in items)
    tc = sum(x["total_cost"] for x in items)
    warn = " ⚠️" if any(x["missing_price"] for x in items) else ""
    search = html.escape(f"{first['name']} {first['project']} {first['spools']}".lower(), quote=True)
    return (
        f"<tr class='bundle' data-bid='{b}' data-search='{search}'>"
        f"<td><input type='checkbox' class='grpsel' title='Alle auswählen'><span class='dt'>{html.escape(starts[-1])}</span><br><span class='muted'>seit {html.escape(starts[0][:10])}</span></td>"
        f"<td style='color:#93c5fd'>{html.escape(first['project'])}</td>"
        f"<td><strong>{len(items)}× {html.escape(first['name'])}</strong></td>"
        f"<td>{badge}</td><td>{html.escape(dur)}</td><td>{g:.2f} g</td>"
        f"<td class='muted'>{render_spools_html(first.get('spool_items') or [])}{warn}</td>"
        f"<td>{fc:.2f} €</td><td>{pc:.2f} €</td><td><strong>{tc:.2f} €</strong></td><td></td></tr>"
    )


def _model_parts(rows_, row_fn, ids):
    order, buckets = [], {}
    for x in rows_:
        k = (x["name"], x["project"], tuple(i["text"] for i in (x.get("spool_items") or [])))
        if k not in buckets:
            buckets[k] = []
            order.append(k)
        buckets[k].append(x)
    parts = []
    for k in order:
        items = buckets[k]
        if len(items) == 1:
            parts.append(row_fn(items[0]))
            continue
        ids[0] += 1
        b = "b%d" % ids[0]
        parts.append(render_bundle(items, b))
        for x in items:
            parts.append(row_fn(x).replace("<tr data-search=", '<tr class="bchild" data-b="%s" data-search=' % b, 1))
    return parts, len(order)


def render_project_bundle(items, pid, n_models):
    starts = sorted(x["start"] for x in items)
    fails = sum(1 for x in items if x["status"] != "FINISH")
    badge = f"<span class='badge fail'>{fails} fehlgeschlagen</span>" if fails else ""
    dur = format_duration(sum(x["duration_sec"] for x in items))
    g = sum(x["grams"] for x in items)
    fc = sum(x["fil_cost"] for x in items)
    pc = sum(x["power_cost"] for x in items)
    tc = sum(x["total_cost"] for x in items)
    warn = " ⚠️" if any(x["missing_price"] for x in items) else ""
    proj = items[0]["project"]
    search = html.escape((proj + " " + " ".join(sorted({x["name"] for x in items})) + " " + " ".join(x["spools"] for x in items)).lower(), quote=True)
    return (
        f"<tr class='pbundle' data-pid='{pid}' data-search='{search}'>"
        f"<td><input type='checkbox' class='grpsel' title='Alle auswählen'><span class='dt'>{html.escape(starts[-1])}</span><br><span class='muted'>seit {html.escape(starts[0][:10])}</span></td>"
        f"<td style='color:#93c5fd'><strong>{html.escape(proj)}</strong></td>"
        f"<td><strong>{len(items)} Drucke · {n_models} Modelle</strong>{warn}</td>"
        f"<td>{badge}</td><td>{html.escape(dur)}</td><td>{g:.2f} g</td><td></td>"
        f"<td>{fc:.2f} €</td><td>{pc:.2f} €</td><td><strong>{tc:.2f} €</strong></td><td></td></tr>"
    )


def render_time_groups(groups, row_fn, table_header):
    out = []
    ids = [0]
    pcount = 0
    for label, grp, is_open in groups:
        g = sum(x["grams"] for x in grp)
        c = sum(x["total_cost"] for x in grp)
        order, buckets = [], {}
        for x in grp:
            k = x["project"] or ""
            if k not in buckets:
                buckets[k] = []
                order.append(k)
            buckets[k].append(x)
        parts = []
        for k in order:
            items = buckets[k]
            sub, n_models = _model_parts(items, row_fn, ids)
            if k and n_models >= 2:
                pcount += 1
                pid = "p%d" % pcount
                parts.append(render_project_bundle(items, pid, n_models))
                parts.extend(p_.replace("<tr", '<tr data-p="%s"' % pid, 1) for p_ in sub)
            else:
                parts.extend(sub)
        inner = "".join(parts)
        attrs = " open data-open='1'" if is_open else ""
        out.append(
            f"<details class='tgroup' data-gid='{html.escape(label, quote=True)}'{attrs}>"
            f"<summary><span class='gt'>{html.escape(label)}</span>"
            f"<span class='gm'>{len(grp)} Drucke · {g:.1f} g · <strong>{c:.2f} €</strong></span></summary>"
            f"<table>{table_header}<tbody>{inner}</tbody></table></details>"
        )
    return "".join(out)


def render_spools_html(items):
    multi = len(items) > 1
    parts = []
    for it in items:
        color = it.get("color") or ""
        dot = f"<span class='dot' style='background:#{color}'></span>" if _HEX6.match(color) else ""
        txt = html.escape(it["text"]) + (f" · {it['g']:.1f} g" if multi else "")
        parts.append(f"<span class='sp'>{dot}{txt}</span>")
    return "<br>".join(parts) if parts else "-"


class Handler(BaseHTTPRequestHandler):
    timeout = CONNECTION_TIMEOUT

    def log_message(self, format, *args):
        return

    def send_orders_page(self, qs):
        """Answer with the orders tab. A damaged order file is shown as an error."""
        error = qs.get("error", [""])[0]
        assign_new_prints()
        try:
            all_orders, jobs = ORDER_STORE.load(), load_print_jobs({})
        except (OSError, ValueError) as load_error:
            logging.getLogger(__name__).error("Cannot load orders: %s", load_error)
            all_orders, jobs, error = [], [], orders_page.ERROR_STORAGE
        self.send_page(orders_page.render_orders_page(all_orders, show_hidden="hidden" in qs, error=error, import_status=ORDER_STORE.import_status, jobs=jobs))

    def send_page(self, page):
        """Answer with an HTML page."""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode("utf-8"))

    def is_foreign_request(self):
        """Tell whether a page from another website has sent this request.

        Browsers attach these headers and a website cannot change them. Requests
        without them come from tools such as curl, not from a website.
        """
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site is not None:
            return fetch_site not in ("same-origin", "none")
        origin = self.headers.get("Origin")
        return origin is not None and urllib.parse.urlsplit(origin).netloc.lower() != self.headers.get("Host", "").lower()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        params = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        redirect_to = params.get("redirect", ["/"])[0]
        if not redirect_to.startswith("/"):
            redirect_to = "/"

        if self.is_foreign_request():
            logging.getLogger(__name__).warning("Rejected a change that was sent by another website")
            self.send_error(403, "Changes are only accepted from this page")
            return

        if self.path in order_form.FORM_PATHS:
            page = order_form.handle_form_post(ORDER_STORE, self.path, params)
            if page is not None:
                self.send_page(page)
                return
            redirect_to = "/orders"

        with CHANGE_LOCK:
            redirect_to = self.apply_change(params, redirect_to)

        self.send_response(303)
        self.send_header("Location", redirect_to)
        self.end_headers()

    def apply_change(self, params, redirect_to):
        """Store the change that was posted and return the path to redirect to."""
        if self.path == "/delete":
            job_key = params.get("job_key", [""])[0]
            if job_key:
                hide_job(job_key)
        elif self.path == "/delete_many":
            hide_jobs(params.get("job_key", []))
        elif self.path == "/restore":
            unhide_jobs(params.get("job_key", []))
        elif self.path == "/reset":
            reset_all_history()
            redirect_to = "/"
        elif self.path in orders_page.POST_PATHS:
            redirect_to = orders_page.handle_post(ORDER_STORE, self.path, params, load_priced_print_jobs)
        elif self.path == "/project":
            job_key = params.get("job_key", [""])[0]
            if job_key:
                save_project_assignment(job_key, params.get("project", [""])[0])
        elif self.path == "/settings":
            try:
                p = max(0.0, float(params.get("kwh_price", [""])[0].replace(",", ".").strip()))
                w = max(0.0, float(params.get("printer_watts", [""])[0].replace(",", ".").strip()))
                save_settings(p, w)
            except Exception:
                pass
        return redirect_to

    def render_row(self, r, current_url):
        badge = "ok" if r["status"] == "FINISH" else "fail"
        warn = ' <span title="In Spoolman ist für diese Spule kein Preis hinterlegt">⚠️</span>' if r["missing_price"] else ""
        safe_name = html.escape(r["name"], quote=True)
        safe_key = html.escape(r["job_key"], quote=True)
        safe_proj = html.escape(r["project"], quote=True)
        safe_redir = html.escape(current_url, quote=True)
        search = html.escape(f"{r['name']} {r['project']} {r['spools']}".lower(), quote=True)
        spool_title = html.escape(r["spools"], quote=True)
        spools_html = render_spools_html(r.get("spool_items") or [])
        return f"""
        <tr data-search="{search}">
          <td><input type="checkbox" class="rowsel" value="{safe_key}" data-cost="{r['total_cost']:.4f}" title="Auswählen"><span class="dt">{html.escape(r['start'])}</span></td>
          <td>
            <form method="post" action="/project" class="proj-form">
              <input type="hidden" name="job_key" value="{safe_key}">
              <input type="hidden" name="redirect" value="{safe_redir}">
              <input type="text" name="project" list="project-list" value="{safe_proj}" placeholder="+ Projekt" onchange="this.form.submit()">
            </form>
          </td>
          <td><strong>{html.escape(r['name'])}</strong></td>
          <td><span class="badge {badge}">{html.escape(r['status'])}</span></td>
          <td>{html.escape(r['duration_str'])}</td>
          <td>{r['grams']:.2f} g</td>
          <td class="muted" title="{spool_title}">{spools_html}{warn}</td>
          <td>{r['fil_cost']:.2f} €</td>
          <td>{r['power_cost']:.2f} €</td>
          <td><strong>{r['total_cost']:.2f} €</strong></td>
          <td style="text-align:right;">
            <form method="post" action="/delete" style="margin:0;" onsubmit="return confirm('Eintrag &quot;{safe_name}&quot; aus der Liste entfernen? (All-Time-Statistik bleibt erhalten)');">
              <input type="hidden" name="job_key" value="{safe_key}">
              <input type="hidden" name="redirect" value="{safe_redir}">
              <button type="submit" class="del-btn" title="Aus Liste entfernen (All-Time bleibt erhalten)">🗑️</button>
            </form>
          </td>
        </tr>"""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        view_mode = qs.get("view", ["flat"])[0]
        selected_project = qs.get("project", ["ALL"])[0]

        if parsed.path == "/orders":
            self.send_orders_page(qs)
            return
        if parsed.path in order_form.FORM_PATHS:
            page = order_form.open_form(ORDER_STORE, parsed.path, qs.get("id", [""])[0])
            if page is None:
                self.send_orders_page({"error": [orders_page.ERROR_MISSING]})
            else:
                self.send_page(page)
            return

        assign_new_prints()
        kwh_price, printer_watts = load_settings()
        all_rows = parse_jobs(kwh_price, printer_watts)
        visible_rows = [r for r in all_rows if not r["hidden"]]

        if parsed.path == "/export.csv":
            buf = io.StringIO()
            w = csv.writer(buf, delimiter=";")
            w.writerow(["Datum", "Projekt", "Modell", "Status", "Dauer", "Gramm", "Spulen", "Filament_EUR", "Strom_EUR", "Gesamt_EUR"])
            for r in visible_rows:
                w.writerow([
                    r["start"], r["project"], r["name"], r["status"], r["duration_str"],
                    f"{r['grams']:.2f}".replace(".", ","), r["spools"],
                    f"{r['fil_cost']:.2f}".replace(".", ","),
                    f"{r['power_cost']:.2f}".replace(".", ","),
                    f"{r['total_cost']:.2f}".replace(".", ","),
                ])
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="bambu_print_history.csv"')
            self.end_headers()
            self.wfile.write(buf.getvalue().encode("utf-8-sig"))
            return

        if parsed.path == "/hidden":
            hidden_rows = [r for r in all_rows if r["hidden"]]
            trs = []
            for r in hidden_rows:
                trs.append(
                    "<tr><td><input type='checkbox' class='hsel' name='job_key' value='" + html.escape(r["job_key"], quote=True) + "'></td>"
                    f"<td>{html.escape(r['start'])}</td><td>{html.escape(r['project'])}</td><td>{html.escape(r['name'])}</td>"
                    f"<td>{html.escape(r['status'])}</td><td>{r['grams']:.1f} g</td><td>{r['total_cost']:.2f} €</td></tr>"
                )
            page_h = (
                "<!doctype html><html lang='de'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Ausgeblendete Drucke</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#111827;color:#f3f4f6;margin:0;padding:24px}.wrap{max-width:1100px;margin:0 auto}"
                "table{width:100%;border-collapse:collapse;background:#1f2937}th,td{padding:8px 10px;text-align:left;border-bottom:1px solid #374151;font-size:.9rem}th{background:#0f172a;color:#9ca3af}"
                "a{color:#93c5fd;text-decoration:none}button{background:#3b82f6;color:#fff;border:0;border-radius:7px;padding:8px 14px;font-weight:600;cursor:pointer}"
                "button.sec{background:#1f2937;color:#9ca3af;border:1px solid #4b5563}.bar{display:flex;gap:10px;align-items:center;margin:14px 0}.muted{color:#9ca3af}</style></head><body><div class='wrap'>"
                "<h1 style='font-size:1.4rem'>Ausgeblendete Drucke</h1><a href='/'>← Zurück zur Historie</a>"
                f"<p class='muted'>{len(hidden_rows)} ausgeblendet. Sie zählen weiterhin in der All-Time-Statistik.</p>"
                "<form method='post' action='/restore'><input type='hidden' name='redirect' value='/hidden'>"
                "<div class='bar'><button type='submit'>Ausgewählte wiederherstellen</button>"
                "<button type='button' class='sec' id='all'>Alle auswählen</button></div>"
                "<table><thead><tr><th></th><th>Start</th><th>Projekt</th><th>Modell</th><th>Status</th><th>Gewicht</th><th>Gesamt</th></tr></thead><tbody>"
                + ("".join(trs) if trs else "<tr><td colspan='7'>Keine ausgeblendeten Drucke.</td></tr>")
                + "</tbody></table></form></div>"
                "<script>document.getElementById('all').onclick=function(){[].forEach.call(document.querySelectorAll('.hsel'),function(c){c.checked=true;});};</script>"
                "</body></html>"
            )
            data_h = page_h.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(data_h)
            return

        distinct_projects = sorted({r["project"] for r in visible_rows if r["project"]})
        datalist_html = "".join(f'<option value="{html.escape(p, quote=True)}">' for p in distinct_projects)

        if selected_project == "NONE":
            rows = [r for r in visible_rows if not r["project"]]
            stat_rows = rows
        elif selected_project != "ALL":
            rows = [r for r in visible_rows if r["project"] == selected_project]
            stat_rows = rows
        else:
            rows = visible_rows
            stat_rows = all_rows

        since_str = ""
        valid_starts = [r["start"] for r in stat_rows if r.get("start")]
        if valid_starts:
            oldest_raw = min(valid_starts)
            try:
                since_str = datetime.strptime(oldest_raw, "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y")
            except Exception:
                since_str = oldest_raw[:10]

        if selected_project == "ALL":
            scope_tag = f" (All-Time seit {since_str})" if since_str else " (All-Time)"
        else:
            scope_tag = f" (seit {since_str})" if since_str else ""

        sum_g = sum(r["grams"] for r in stat_rows)
        sum_fil = sum(r["fil_cost"] for r in stat_rows)
        sum_pwr = sum(r["power_cost"] for r in stat_rows)
        sum_tot = sum(r["total_cost"] for r in stat_rows)
        _cut30 = datetime.now() - timedelta(days=30)
        _r30 = [r for r in stat_rows if (_parse_start(r.get("start", "")) or datetime.min) >= _cut30]
        n30 = len(_r30)
        g30 = sum(r["grams"] for r in _r30)
        c30 = sum(r["total_cost"] for r in _r30)
        current_url = self.path if self.path.startswith("/") else "/"
        table_header = "<thead><tr><th>Start</th><th>Projekt</th><th>Modell</th><th>Status</th><th>Dauer</th><th>Gewicht</th><th>Spule(n)</th><th>Filament</th><th>Strom</th><th>Gesamt</th><th></th></tr></thead>"

        if view_mode == "projects":
            groups = {}
            for r in rows:
                groups.setdefault(r["project"] or "Ohne Projekt", []).append(r)
            sorted_groups = sorted(groups.items(), key=lambda x: (x[0] == "Ohne Projekt", x[0].lower()))
            summary_rows, sections = [], []
            for g_name, g_rows in sorted_groups:
                g_gram = sum(x["grams"] for x in g_rows)
                g_fil = sum(x["fil_cost"] for x in g_rows)
                g_pwr = sum(x["power_cost"] for x in g_rows)
                g_tot = sum(x["total_cost"] for x in g_rows)
                g_dur = format_duration(sum(x["duration_sec"] for x in g_rows))
                f_link = f"/?view=projects&project={urllib.parse.quote('NONE' if g_name == 'Ohne Projekt' else g_name)}"
                summary_rows.append(f"<tr><td><a class='proj-link' href='{f_link}'>📁 {html.escape(g_name)}</a></td><td>{len(g_rows)}</td><td>{g_dur}</td><td><strong>{g_gram:.1f} g</strong></td><td>{g_fil:.2f} €</td><td>{g_pwr:.2f} €</td><td class='group-total'><strong>{g_tot:.2f} €</strong></td></tr>")
                inner = "".join(self.render_row(r, current_url) for r in g_rows)
                sections.append(f"<div class='group-box'><div class='group-head'><div><span class='group-title'>📁 {html.escape(g_name)}</span><span class='group-meta'>{len(g_rows)} Drucke · {g_dur}</span></div><div class='group-costs'><span>Verbrauch: <strong>{g_gram:.1f} g</strong></span><span>Filament: <strong>{g_fil:.2f} €</strong></span><span>Strom: <strong>{g_pwr:.2f} €</strong></span><span class='group-total'>Gesamtpreis: <strong>{g_tot:.2f} €</strong></span></div></div><table>{table_header}<tbody>{inner}</tbody></table></div>")
            if sections:
                content_html = f"<div class='group-box'><div class='group-head'><span class='group-title'>📊 Projekt-Übersicht (Gesamtverbrauch & Gesamtpreis)</span></div><table><thead><tr><th>Projekt</th><th>Drucke</th><th>Gesamtdauer</th><th>Gesamtverbrauch</th><th>Filament</th><th>Strom</th><th>Gesamtpreis</th></tr></thead><tbody>{''.join(summary_rows)}</tbody></table></div>" + "".join(sections)
            else:
                content_html = '<div class="empty">Keine sichtbaren Drucke vorhanden.</div>'
        else:
            groups_t = group_rows_by_time(rows)
            if groups_t:
                content_html = render_time_groups(groups_t, lambda x: self.render_row(x, current_url), table_header)
            else:
                content_html = '<div class="empty">Keine sichtbaren Drucke vorhanden.</div>'

        proj_options = [f'<option value="ALL"{" selected" if selected_project == "ALL" else ""}>Alle Projekte</option>']
        for p in distinct_projects:
            proj_options.append(f'<option value="{html.escape(p, quote=True)}"{" selected" if selected_project == p else ""}>{html.escape(p)}</option>')
        if any(not r["project"] for r in visible_rows):
            proj_options.append(f'<option value="NONE"{" selected" if selected_project == "NONE" else ""}>Ohne Projekt</option>')

        flat_url = f"/?view=flat&project={urllib.parse.quote(selected_project)}"
        proj_url = f"/?view=projects&project={urllib.parse.quote(selected_project)}"

        page = f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Druckkosten-Historie</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #111827; color: #f3f4f6; margin: 0; padding: 24px; }}
  .wrap {{ max-width: 1380px; margin: 0 auto; }}
  .top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; }}
  h1 {{ margin: 0; font-size: 1.4rem; }}
  .actions {{ display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }}
  .settings-form {{ display: flex; align-items: center; flex-wrap: wrap; gap: 8px; background: #1f2937; padding: 6px 12px; border-radius: 8px; border: 1px solid #374151; font-size: 0.88rem; }}
  .settings-form label {{ color: #9ca3af; display: flex; align-items: center; gap: 5px; }}
  .settings-form input {{ width: 68px; background: #111827; color: #f3f4f6; border: 1px solid #4b5563; border-radius: 5px; padding: 4px 6px; font-size: 0.88rem; text-align: right; }}
  .save-btn {{ background: #3b82f6; color: #ffffff; border: none; font-weight: 600; padding: 5px 10px; border-radius: 6px; cursor: pointer; font-size: 0.85rem; }}
  .btn {{ background: #10b981; color: #064e3b; font-weight: 600; text-decoration: none; padding: 8px 14px; border-radius: 8px; font-size: 0.9rem; }}
  .reset-btn {{ background: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; font-weight: 600; padding: 8px 12px; border-radius: 8px; font-size: 0.88rem; cursor: pointer; }}
  .reset-btn:hover {{ background: #991b1b; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .card {{ background: #1f2937; padding: 14px 16px; border-radius: 10px; border: 1px solid #374151; }}
  .card small {{ color: #9ca3af; display: block; margin-bottom: 4px; }}
  .card strong {{ font-size: 1.3rem; }}
  .toolbar {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }}
  .tabs {{ display: inline-flex; background: #1f2937; border: 1px solid #374151; border-radius: 8px; overflow: hidden; }}
  .tab {{ padding: 7px 14px; text-decoration: none; color: #9ca3af; font-size: 0.88rem; font-weight: 600; }}
  .tab.active {{ background: #3b82f6; color: #ffffff; }}
  .filter-form {{ display: flex; align-items: center; gap: 8px; font-size: 0.88rem; color: #9ca3af; }}
  .filter-form select {{ background: #1f2937; color: #f3f4f6; border: 1px solid #4b5563; border-radius: 7px; padding: 6px 10px; font-size: 0.88rem; }}
  table {{ width: 100%; border-collapse: collapse; background: #1f2937; border-radius: 10px; overflow: hidden; }}
  th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid #374151; font-size: 0.9rem; }}
  th {{ background: #0f172a; color: #9ca3af; font-weight: 600; }}
  .proj-form {{ margin: 0; }}
  .proj-form input {{ width: 135px; background: #111827; color: #93c5fd; border: 1px solid #374151; border-radius: 6px; padding: 4px 8px; font-size: 0.85rem; }}
  .proj-link {{ color: #93c5fd; text-decoration: none; font-weight: 600; }}
  .group-box {{ margin-bottom: 20px; border: 1px solid #374151; border-radius: 10px; overflow: hidden; background: #1f2937; }}
  .group-box table {{ border-radius: 0; }}
  .group-head {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; padding: 12px 16px; background: #0f172a; border-bottom: 1px solid #374151; }}
  .group-title {{ font-weight: 700; font-size: 1.02rem; color: #f9fafb; margin-right: 10px; }}
  .group-meta {{ color: #9ca3af; font-size: 0.85rem; }}
  .group-costs {{ display: flex; align-items: center; flex-wrap: wrap; gap: 14px; font-size: 0.88rem; color: #d1d5db; }}
  .group-total {{ color: #34d399; font-size: 0.95rem; }}
  .muted {{ color: #9ca3af; font-size: 0.84rem; }}
  .badge {{ padding: 2px 8px; border-radius: 999px; font-size: 0.78rem; font-weight: 600; }}
  .ok {{ background: #065f46; color: #a7f3d0; }}
  .fail {{ background: #7f1d1d; color: #fecaca; }}
  .del-btn {{ background: transparent; border: 1px solid #4b5563; color: #fca5a5; border-radius: 6px; padding: 4px 8px; cursor: pointer; font-size: 0.85rem; }}
  .empty {{ background: #1f2937; padding: 20px; border-radius: 10px; border: 1px solid #374151; }}
{EXTRA_CSS}</style></head><body><div class="wrap">
  <datalist id="project-list">{datalist_html}</datalist>
  <div class="top">
    <div class="actions">
      <h1>Druckkosten-Historie</h1>
      {orders_page.render_navigation("history", orders_page.count_open_orders(ORDER_STORE))}
    </div>
    <div class="actions">
      <form class="settings-form" method="post" action="/settings">
        <input type="hidden" name="redirect" value="{html.escape(current_url, quote=True)}">
        <label>Strompreis: <input type="number" step="0.01" min="0" name="kwh_price" value="{kwh_price:.2f}"> €/kWh</label>
        <label>Leistung: <input type="number" step="1" min="0" name="printer_watts" value="{printer_watts:.0f}"> W</label>
        <button type="submit" class="save-btn">Speichern</button>
      </form>
      <a class="btn" href="/export.csv">CSV herunterladen</a>
      <form method="post" action="/reset" style="margin:0;" onsubmit="return confirm('Wirklich die komplette All-Time-Historie und alle aufgezeichneten Drucke unwiderruflich löschen?');">
        <button type="submit" class="reset-btn">Historie zurücksetzen</button>
      </form>
    </div>
  </div>
  <div class="cards">
    <div class="card"><small>Drucke gesamt{scope_tag}</small><strong>{len(stat_rows)}</strong></div>
    <div class="card"><small>Filament verbraucht{scope_tag}</small><strong>{sum_g:.1f} g</strong></div>
    <div class="card"><small>Filamentkosten{scope_tag}</small><strong>{sum_fil:.2f} €</strong></div>
    <div class="card"><small>Stromkosten ({kwh_price:.2f} €/kWh · {printer_watts:.0f} W)</small><strong>{sum_pwr:.2f} €</strong></div>
    <div class="card"><small>Gesamtkosten{scope_tag}</small><strong>{sum_tot:.2f} €</strong></div>
    <div class="card"><small>Letzte 30 Tage</small><strong>{c30:.2f} €</strong><div class="muted">{n30} Drucke · {g30:.0f} g</div></div>
  </div>
  <div class="toolbar">
    <div class="tabs">
      <a class="tab {'active' if view_mode != 'projects' else ''}" href="{flat_url}">Alle Drucke</a>
      <a class="tab {'active' if view_mode == 'projects' else ''}" href="{proj_url}">Nach Projekten gruppiert</a>
    </div>
    <div class="searchbox">
      <input type="search" id="q" placeholder="Suche: Modell, Projekt, Spule …" autocomplete="off">
      <button type="button" class="mini" id="expand">Alles auf</button>
      <button type="button" class="mini" id="collapse">Alles zu</button>
      <button type="button" class="mini" id="selmode">Auswählen</button>
      <a class="mini" href="/hidden" style="text-decoration:none;">Ausgeblendete ({sum(1 for r in all_rows if r['hidden'])})</a>
    </div>
    <form class="filter-form" method="get" action="/">
      <input type="hidden" name="view" value="{html.escape(view_mode, quote=True)}">
      <label for="proj-filter">Projekt filtern:</label>
      <select id="proj-filter" name="project" onchange="this.form.submit()">{''.join(proj_options)}</select>
    </form>
  </div>
  {content_html}
  <div id="selbar" class="selbar" hidden>
    <form id="selform" method="post" action="/delete_many">
      <input type="hidden" name="redirect" value="{html.escape(current_url, quote=True)}">
      <span id="selinfo"></span>
      <button type="submit" class="reset-btn">Auswahl löschen</button>
      <button type="button" class="mini" id="selclear">Abbrechen</button>
    </form>
  </div>
</div><script>{EXTRA_JS}</script></body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode("utf-8"))


def create_server(address):
    """Create the web server for a (host, port) address.

    It uses one thread per connection. Browsers open spare connections in
    advance, and a single idle one would block a server without threads.
    """
    return ThreadingHTTPServer(address, Handler)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    orders.start_import_thread(ORDER_STORE, ORDERS_CSV_URL)
    create_server(("0.0.0.0", PORT)).serve_forever()
