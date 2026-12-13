import csv
import html
import io
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

JOBS_PATH = os.environ.get("JOBS_PATH", "/app/data/jobs.jsonl")
SETTINGS_PATH = os.environ.get("SETTINGS_PATH", "/app/data/cost_settings.json")
PROJECTS_PATH = os.environ.get("PROJECTS_PATH", "/app/data/projects.json")
HIDDEN_PATH = os.environ.get("HIDDEN_PATH", "/app/data/hidden_jobs.json")
SPOOLMAN_URL = os.environ.get("SPOOLMAN_URL", "http://spoolman:8000/api/v1").rstrip("/")
DEFAULT_KWH_PRICE = float(os.environ.get("KWH_PRICE", "0.30"))
DEFAULT_PRINTER_WATTS = float(os.environ.get("PRINTER_WATTS", "120"))
PORT = int(os.environ.get("PORT", "8085"))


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
            spools[sid] = {"per_g": per_g, "label": label, "has_price": price is not None}
        return spools
    except Exception:
        return {}


def parse_jobs(kwh_price, printer_watts):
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
            missing_price = False

            for u in j.get("used") or []:
                g = float(u.get("g") or 0.0)
                sid = u.get("spool")
                total_g += g
                info = spools.get(sid)
                if info:
                    fil_cost += g * info["per_g"]
                    spool_labels.append(f"{info['label']} ({g:.1f}g)")
                    if not info["has_price"]:
                        missing_price = True
                else:
                    spool_labels.append(f"Spule #{sid if sid is not None else '?'} ({g:.1f}g)")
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
                "fil_cost": fil_cost,
                "power_cost": power_cost,
                "total_cost": fil_cost + power_cost,
                "missing_price": missing_price,
            })

    rows.reverse()
    return rows


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        params = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        redirect_to = params.get("redirect", ["/"])[0]
        if not redirect_to.startswith("/"):
            redirect_to = "/"

        if self.path == "/delete":
            job_key = params.get("job_key", [""])[0]
            if job_key:
                hide_job(job_key)
        elif self.path == "/reset":
            reset_all_history()
            redirect_to = "/"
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

        self.send_response(303)
        self.send_header("Location", redirect_to)
        self.end_headers()

    def render_row(self, r, current_url):
        badge = "ok" if r["status"] == "FINISH" else "fail"
        warn = ' <span title="In Spoolman ist für diese Spule kein Preis hinterlegt">⚠️</span>' if r["missing_price"] else ""
        safe_name = html.escape(r["name"], quote=True)
        safe_key = html.escape(r["job_key"], quote=True)
        safe_proj = html.escape(r["project"], quote=True)
        safe_redir = html.escape(current_url, quote=True)
        return f"""
        <tr>
          <td>{html.escape(r['start'])}</td>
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
          <td class="muted">{html.escape(r['spools'])}{warn}</td>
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
            tr_html = [self.render_row(r, current_url) for r in rows]
            content_html = f"<table>{table_header}<tbody>{''.join(tr_html) if tr_html else '<tr><td colspan=\"11\">Keine sichtbaren Drucke vorhanden.</td></tr>'}</tbody></table>"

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
</style></head><body><div class="wrap">
  <datalist id="project-list">{datalist_html}</datalist>
  <div class="top">
    <h1>Druckkosten-Historie</h1>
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
  </div>
  <div class="toolbar">
    <div class="tabs">
      <a class="tab {'active' if view_mode != 'projects' else ''}" href="{flat_url}">Alle Drucke</a>
      <a class="tab {'active' if view_mode == 'projects' else ''}" href="{proj_url}">Nach Projekten gruppiert</a>
    </div>
    <form class="filter-form" method="get" action="/">
      <input type="hidden" name="view" value="{html.escape(view_mode, quote=True)}">
      <label for="proj-filter">Projekt filtern:</label>
      <select id="proj-filter" name="project" onchange="this.form.submit()">{''.join(proj_options)}</select>
    </form>
  </div>
  {content_html}
</div></body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode("utf-8"))


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
