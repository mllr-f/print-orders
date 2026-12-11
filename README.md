# Print cost history

Small standalone web UI (Python standard library only) that reads the job log
written by this fork (`data/jobs.jsonl`) and shows print history with filament
cost (from Spoolman spool prices), electricity cost, projects and CSV export.

Started as the `cost-history` service in `compose.yaml`, available on port 8085.

Settings (environment variables): `JOBS_PATH`, `SPOOLMAN_URL`, `KWH_PRICE`,
`PRINTER_WATTS`, `PORT`, `SETTINGS_PATH`, `PROJECTS_PATH`, `HIDDEN_PATH`.

There is no authentication and the UI can delete history entries. Run it only
inside your local network.

The code was written with AI assistance (Gemini).
