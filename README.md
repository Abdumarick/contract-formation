# Hotel Contract Parser

Turn hotel and lodge rate contracts into CRM-ready CSV files. The web app can extract rates from a PDF, open a generated CSV for editing, or start a contract from scratch. The Library stores saved contracts and their downloads.

## Requirements

- Python **3.10 or newer** and `pip`. This release was tested on Python 3.14. The Pillow version in `requirements.txt` requires Python 3.10 or newer.
- Install the Python packages in [`requirements.txt`](requirements.txt) in a virtual environment.
- Install **Poppler** and **Tesseract OCR** for scanned PDFs. The server process must be able to run `pdfinfo`, `pdftoppm`, and `tesseract` from its `PATH`. Manual entry, CSV import, and text-based PDFs can run without the OCR executables.
- Give the app process read and write access to `uploads/` and `outputs/` beside `web_interface.py`. Use persistent storage and back up both folders on a host. Include hidden `.revisions` folders in `outputs/`.

## Run locally on Windows

Run these commands in PowerShell from the project folder. If you already have a working `.venv`, use its Python directly.

```powershell
py -3 --version
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m waitress --listen=127.0.0.1:8081 --threads=4 web_interface:app
```

Open [the local app](http://127.0.0.1:8081/). Keep the terminal open while using the app and press `Ctrl+C` to stop it. For OCR, add the Poppler and Tesseract executable folders to `PATH`, reopen PowerShell, and run these checks.

```powershell
pdfinfo -v
pdftoppm -v
tesseract --version
```

### Share on a trusted office network

1. From the project folder, run `.\run_web.bat` and supply the app username and password when prompted. The script starts Waitress on port `8081` for LAN access.
2. Run `ipconfig` on the host PC. Use the IPv4 address of the active Wi-Fi or Ethernet connection in `http://<host-ip>:8081/`.
3. In Windows Firewall, allow inbound TCP `8081` on the **Private** profile for the office subnet. The host must remain on, awake, and connected. Share the URL and login with authorized staff on that network.

## Run on Linux

On a Debian or Ubuntu server, install the system packages with administrator access and create the virtual environment from the project folder.

```bash
sudo apt update
sudo apt install python3 python3-venv poppler-utils tesseract-ocr
python3 --version
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Run the package and virtual-environment commands with your host's selected Python interpreter if your provider manages Python or operating-system packages. Confirm that interpreter is at least Python 3.10. For a local Linux test, run `.venv/bin/python -m waitress --listen=127.0.0.1:8081 --threads=4 web_interface:app`. A public host should serve **HTTPS** through its existing web server or platform proxy and start the Flask app as `web_interface:app`. [See the deployment guide for service and proxy examples.](DEPLOYMENT.md)

### Environment settings

Set these using your hosting panel, service environment file, or launch environment. Keep production values outside Git and restart the app after changes.

| Setting | Purpose |
| --- | --- |
| `APP_USERNAME`, `APP_PASSWORD` | Set both for shared browser sign-in. The app applies this login to pages, downloads, and API requests. |
| `APP_SECRET_KEY` | Use a stable random production value. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `APP_HTTPS=true` | Marks session cookies as HTTPS-only. The public HTTPS connection still needs a valid certificate at the web server or hosting proxy. |
| `LOG_LEVEL=INFO` | Normal logging level. Check the current app service logs when diagnosing a startup or upload error. |
| `APP_HOST`, `APP_PORT` | Used by `python web_interface.py`. With Waitress, set the bind address and port through its launch arguments. |

The app accepts PDF and generated CSV uploads. Its total request limit is **16 MiB**. Configure the public proxy to accept that size and allow enough time for scanned-PDF OCR. On a public host, serve the application through the proxy and protect `uploads/` and `outputs/` from direct web-server downloads.

## Use the app

1. Start with a PDF, a previously generated CSV, or manual entry. Review extracted room names, rate basis, capacities, season dates, and age bands before generating a CSV.
2. Add room and season rates. Enter `0` for an intentional complimentary rate. Resolve missing rates and overlapping season dates using the form warnings.
3. Set up any applicable Festival Supplements. **Selected seasons** applies to every date range assigned to the checked seasons. **Exact dates** opens its calendar in the season schedule's covered months. A festival amount applies only to covered rooms, age bands, and nights. Full season ranges stay intact, and partial coverage splits only the CSV rate lines that change. The charge also increases an applicable single supplement.
4. Add Guide / Driver Accommodation as a **Fixed price** or a **Percentage of room rate**. Percentage mode uses the selected room's rate from the room table for each covered season. Set the charge per person or per group, the group count where applicable, and the date coverage.
5. Open **Review** to preview a room across check-in and check-out dates with guest counts by age band. The room and festival subtotal covers the nights stayed. Per-guest details show the single supplement. The checkout day is excluded.
6. Generate and download the CSV. Use the **Library** to reopen a saved contract, filter the list, or manage selected entries. Use **Save Changes** to update a reopened contract. Previous successful downloads have their own revisions. Room and season adjustments can retain their applied history with the draft or saved contract.

The fixed and percentage child own-room policy is carried in the CSV room description. Calculating it in a separate TMS field requires a TMS column and mapping. Drafts and reusable form templates are stored in the browser. Saved contracts live on the server.

## Update the existing host

The deployment guide records `ratesapp.kiwoitoafricasafaris.co.tz` and `~/public_html/ratesapp.kiwoitoafricasafaris.co.tz` as the hosted site and application folder. Confirm the active application root and Python runtime in your hosting panel before uploading. The same folder should contain `web_interface.py` and `templates/`.

1. **Record the current release and back up the host.** Save a private copy of the existing app code, `uploads/`, `outputs/` including `.revisions`, and any host-specific startup and environment settings. For an existing SSH deployment at the documented path, run the following during a quiet period to back up the application folder and its data outside the public web root.

   ```bash
   cd "$HOME/public_html/ratesapp.kiwoitoafricasafaris.co.tz" || exit 1
   test -f web_interface.py && test -d templates || exit 1
   backup=$(mktemp -d "$HOME/ratesapp-backup.XXXXXXXX") || exit 1
   tar --exclude='./.git' --exclude='./.venv' --exclude='./__pycache__' \
     -czf "$backup/app-and-data.tar.gz" . || exit 1
   tar -tzf "$backup/app-and-data.tar.gz" >/dev/null || exit 1
   printf 'Backup saved in %s\n' "$backup"
   ```

   In a panel without SSH, download a private backup or take a hosting snapshot. Verify the backup completed before deploying.

2. **Upload the code.** Upload the source ZIP into the existing application root and extract it so `web_interface.py` and `templates/index.html` replace the existing app files at their current paths. The source ZIP contains the app modules, templates, launchers, tests, and documentation. Host environment files, the existing virtual environment, deployment entry points such as `passenger_wsgi.py`, and production `uploads/` and `outputs/` belong to the host.

   If your host already deploys from Git, run `git fetch origin main` and inspect `git diff --name-status HEAD..origin/main`. The current app commits contain source files. Older repository history tracks some runtime files, so use the source ZIP if the comparison includes `uploads/` or `outputs/`, or if the host has uncommitted production data. If the changes are limited to the intended app and documentation files and the checkout is clean, `git merge --ff-only origin/main` updates it. Run the following to build a source-only archive from a checked-out release.

   ```bash
   git archive --format=zip --output=../rate-app-update.zip HEAD -- \
     '*.py' templates requirements.txt README.md DEPLOYMENT.md run_web.bat start_web_interface.bat
   ```

3. **Check the environment and restart the existing service.** The latest app changes have no dependency-file changes. For a fresh environment or missing packages, run `python -m pip install -r requirements.txt` with the host app's interpreter. Restart the existing Python app in your hosting dashboard or through its current service manager. For example, `sudo systemctl restart hotel-parser` applies only to the service named in the sample Linux configuration. A host already using Gunicorn or Passenger can keep its existing launcher and Flask entry point.

4. **Verify the hosted release.** Open the public HTTPS site and sign in. Check the Library and a previously saved download. In a test contract, select two festival seasons, open **Exact dates** for a 2027 schedule, generate a CSV with a percentage guide rate, and check that the exported figures match. Test scanned PDF upload if your team uses OCR.

5. **Roll back if needed.** Restore the previous application code or release and restart the same service. Keep the current data directories when rolling back application code. Restore the data backup separately only if the data itself needs recovery.

## Files changed since the last app update

The following application changes are in `4e8b85a` relative to the previously published app commit `e27d100`.

| File | Change |
| --- | --- |
| `templates/index.html` | Added multi-season festival selection, made the exact-date calendar follow the season schedule, improved overlap warnings, and added guide price type and reference-room controls. |
| `module_13_date_supplements.py` | Applies charges to selected seasons or exact dates and identifies overlapping or uncovered nights. Retains compatibility with contracts saved using date-range links. |
| `module_14_guide_accommodation.py` | Calculates fixed or percentage guide rates by season and preserves per-person, per-group, and date coverage settings. |
| `module_12_csv_import.py` | Restores the guide percentage and reference room pricing when reopening a generated CSV. |
| `module_16_rate_values.py` | Shares the room-rate calculation between CSV import and export. |
| `web_interface.py` | Exports the resulting guide rates and keeps season date boundaries for unaffected room and age-band prices. |
| `test_contract_workflow.py` | Verifies multi-season festivals, partial and full-year coverage, and fixed and percentage guide pricing through CSV export and re-import. |

The deployment handoff also updates `README.md` with setup, usage, and host upgrade instructions and aligns `DEPLOYMENT.md` with that upgrade procedure.

If your host predates `e27d100`, the source ZIP also brings the earlier Library filters and multi-select deletion, contract revisions, CSV pricing restoration, child own-room policy, Festival Supplements with single-supplement pricing, multi-night quote preview, and room and season adjustment history. The earlier update also changed `templates/library.html` and added `module_15_child_occupancy.py`. The older baseline was `992174f`.

## Verify locally

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -v
```

On Linux, use `.venv/bin/python -B -m unittest discover -v`. Review the browser form and CSV with a sample contract before replacing host code. For installation, HTTPS, and service configuration details, see [DEPLOYMENT.md](DEPLOYMENT.md).
