# print-orders

Web UI for a home 3D printer. It shows the print history with filament and
electricity cost. The tab "Aufträge" shows print requests from friends, collected
with a Google Form. Status, price and payment are stored only on your machine.

It uses the Python standard library only and has two data sources:

- **Job log:** `jobs.jsonl`, written by
  [this OpenSpoolMan fork](https://github.com/mllr-f/openspoolman) after every
  print. The original OpenSpoolMan does not write this file.
- **Spool prices:** the API of [Spoolman](https://github.com/Donkie/Spoolman).

> **There is no login, and the UI can delete history entries.** Run it only in
> your local network. It needs outgoing connections only, so do not forward a
> port to it. Changes sent by other websites are rejected. A reverse proxy must
> therefore pass on the original `Host` header.

## Installation

You need Docker with the compose plugin, a running Spoolman, and the IP address,
serial number and access code of your Bambu Lab printer.

### 1. OpenSpoolMan fork

```bash
git clone https://github.com/mllr-f/openspoolman.git
cd openspoolman
cp config.env.template config.env
nano config.env
mkdir -p data logs
docker compose up -d --build
cd ..
```

Set the printer values and `SPOOLMAN_BASE_URL` in `config.env`. The job log also
needs `AUTO_SPEND=True` and `TRACK_LAYER_USAGE=True`. OpenSpoolMan then runs on
`http://<host>:8000`.

### 2. print-orders

Clone it next to the `openspoolman` folder:

```bash
git clone https://github.com/mllr-f/print-orders.git
cd print-orders
cp .env.example .env
nano .env
mkdir -p data
docker compose up -d
```

The UI runs on `http://<host>:8085`. The defaults in `.env` fit if Spoolman runs
on the same machine on port 7912 and both folders are next to each other. The
history stays empty until the first tracked print has finished.

If your user ID is not 1000 (check with `id -u`), set `PUID` and `PGID` in `.env`.
That user needs write access to both data folders.

### Update

```bash
git pull
docker compose up -d --force-recreate
```

## Moving from the `cost-history` service

Earlier versions of the fork contained this UI as the service `cost-history`. Do
these steps before you update the fork. Start in the `openspoolman` folder:

```bash
# Back up, then stop the old UI. OpenSpoolMan keeps running.
cp -a data ../openspoolman-data.backup-$(date +%F)
docker compose stop cost-history
docker compose rm -f cost-history

# Install print-orders
cd ..
git clone https://github.com/mllr-f/print-orders.git
cd print-orders
cp .env.example .env
nano .env
mkdir -p data

# Take over settings, projects and hidden entries.
# "No such file" only means that you have not used that feature.
cp ../openspoolman/data/cost_settings.json data/
cp ../openspoolman/data/projects.json data/
cp ../openspoolman/data/hidden_jobs.json data/
docker compose up -d
```

If `openspoolman/.env` contains `SPOOLMAN_URL`, `KWH_PRICE` or `PRINTER_WATTS`,
copy those values to the new `.env`.

Once the history looks right on port 8085, run `git pull` in the `openspoolman`
folder. To go back before that, run `docker compose down` in `print-orders` and
`docker compose up -d cost-history` in `openspoolman`.

## Order form

`google/create_order_form.gs` creates the Google Form and a separate spreadsheet
with only the columns print-orders needs. This step is optional.

The form first asks whether there is a link to a model. With a link, the link is
required. Without one, a description of the idea is required instead.

1. Open <https://script.google.com> with a private Google account and create a
   new project. Work or university accounts may limit forms to their own members.
2. Replace the content of the editor with `google/create_order_form.gs` and save.
3. Select `createOrderForm`, click **Run** and grant access. Google warns about
   an unverified app because it is your own script.
4. The execution log shows three links: the form for your friends, the form
   editor and the export spreadsheet.
5. Send a test request through the form in a private browser window. It must work
   without a login, and a new row must appear in the export spreadsheet.
6. In the export spreadsheet, choose **File > Share > Publish to web**, select the
   sheet `orders` and the format **Comma-separated values (.csv)**, and publish.

7. Set the link as `ORDERS_CSV_URL` in `.env` and run `docker compose up -d`.
   `docker compose logs print-orders` then shows the number of imported orders.

New requests are imported every 5 minutes into `data/orders.json`. Google caches
the CSV too, so a request can take about 10 minutes to arrive. The import only
adds orders. Editing or deleting an answer in Google does not change an order
that has already been imported.

Every order gets a unique name: the one from the form, otherwise one derived from
the model link, otherwise `Auftrag <first name>`.

In the tab, changes are saved as soon as you leave a field. Parts that are not
printed, such as screws, can be added there too. "Neuer Auftrag" adds an order
without the form, and "Bearbeiten" changes its details, for example the link. Use the button
"Kopieren" to give the print the same name as the order. Hidden orders can be
restored or deleted. Deleting removes everything except the ID, which is needed so
that the order is not imported again. The answer in Google Forms is not deleted.

At most 20 new requests are imported at a time, and none while 200 orders are
unfinished. This protects the list from spam. The tab shows a notice if requests
are waiting or if the import has failed. To stop spam, turn off "Accepting
responses" in the form, delete the spam answers there and run `updateExport` once in
the Apps Script project. The export is otherwise only rewritten when someone submits
the form.

**Updating the form:** replace the code in the same Apps Script project with the
new version of the file and run `updateForm`. The links stay the same.

Anyone who has the CSV link can read the requests. Keep it out of git, issues and
screenshots. To leave a field out of the CSV, set `exported: false` for it in the
script before you run it.

## Assigning prints to orders

A finished print is assigned to an order automatically if it has the same name.
Bambu Studio names a print `<project>_<plate>`, so there are two ways:

- **Save the project (3mf) under the name of the order.** All its plates are then
  assigned to the order, whatever they are called. Use this for several plates.
- **Give the plate the name of the order**, for example in someone else's project.
  A number at the end is allowed.

Case, punctuation and `.gcode.3mf` do not matter. If the name of the order is a
single word, both names must be equal, because `Box` would also match
`Box_with_text`. Otherwise the order shows "passender Druck?" and you can assign the
print there. If several orders match, the longest name wins.

Only successful prints that ended after the request are assigned automatically, and
none to orders that are hidden or both printed and paid. Prints that you have hidden
in the history are ignored. In an opened order you can assign any other print, also a
failed one, and remove wrong ones. A removed print is not assigned automatically
again.

The order is "In Arbeit" after the first print and "Gedruckt" as soon as the number
in "Drucke nötig" is reached (1 by default). If you set the status by hand, it stays
until the next print is assigned.

The price is the cost of all assigned prints plus the cost of the extra parts, unless
you enter another one. A price that you enter covers everything. The cost of a print
is stored when a print is assigned, so later price changes in Spoolman do not alter
it. A cost is marked with ⚠️ if the price of the spool or the used filament is
missing, or if a printed order has costs for parts but no assigned print.

New prints are assigned when you open one of the pages. If Spoolman does not answer,
this is done on a later visit.

## Amounts per person

"Pro Person" at the top of the orders tab adds up the prices for every first name:

| Label | Orders |
| --- | --- |
| zu zahlen | Printed, not paid |
| noch nicht gedruckt | Not printed and not paid. Only the price known so far |
| bezahlt | Marked as paid, printed or not |
| ohne Preis | Number of printed and unpaid orders without a price |

Upper and lower case do not matter. If two people have the same first name, change
one of them in the order, for example to `Alex B`. Hidden orders only count if they
are printed, deleted ones never count.

"Alles bezahlt" marks all printed orders of a person as paid.

## Data and privacy

| Location | Content |
| --- | --- |
| `.env` | Local addresses, settings and the private CSV link |
| `data/` | Electricity settings, project names, hidden entries, orders |
| `openspoolman/data/jobs.jsonl` | Print log, written by the fork |

`.env` and `data/` are ignored by git. Include them in your backup.

## Job log format

One JSON object per line:

```json
{"start": "2026-01-31 18:00:00", "done_at": "2026-01-31 20:00:00", "name": "Benchy", "end": "FINISH", "used": [{"spool": 1, "g": 12.5}]}
```

`spool` is the Spoolman spool ID and `g` the used filament in grams. Times are
local time. The fork writes this file and print-orders reads it, so a change to
the format affects both repositories.

## Tests

```bash
python -m unittest discover -s tests
```

## Credits

Parts of the code were written with AI assistance (Gemini, Claude). License: MIT.
