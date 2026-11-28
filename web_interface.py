from flask import Flask, render_template, request, jsonify, send_file, Response
import os
import sys
import csv
import json
import re
import logging
import math
import shutil
import secrets
import threading
import tempfile
from pathlib import Path
from uuid import uuid4
logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO').upper())
from werkzeug.utils import secure_filename
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from main import parse_pdf
from module_12_csv_import import import_generated_csv
from module_13_date_supplements import RatePeriodError, age_band_key, rate_periods
from module_14_guide_accommodation import GUIDE_ACCOMMODATION_NAME, guide_accommodation_rate
from module_15_child_occupancy import add_child_occupancy_notes
from module_16_rate_values import RATE_FIELDS, base_rate_values, rate_gap_bands, room_rate_per_person, single_supplement_for_room

def normalise_date(s):
    """Accept DD/MM/YYYY or YYYY-MM-DD, return DD/MM/YYYY for CSV output."""
    s = (s or '').strip()
    m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{4})$', s)
    if m:
        return f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}"
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})$', s)
    if m:
        return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return s


def safe_file_stem(value, fallback='contract'):
    """Return a Windows-safe filename stem without path separators."""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '_', (value or '').strip())
    stem = re.sub(r'\s+', '_', stem)
    stem = re.sub(r'_+', '_', stem).strip(' ._')
    return (stem or fallback)[:40]


# Base directory = folder containing web_interface.py (always absolute)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# HTML templates live in the templates/ subfolder.
app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, 'templates'),
            static_folder=None)
app.secret_key = os.environ.get('APP_SECRET_KEY') or secrets.token_hex(32)

UPLOAD_FOLDER  = os.path.join(BASE_DIR, 'uploads')
OUTPUT_FOLDER  = os.path.join(BASE_DIR, 'outputs')
ALLOWED_EXTENSIONS = {'pdf'}

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

app.config['UPLOAD_FOLDER']      = UPLOAD_FOLDER
app.config['OUTPUT_FOLDER']      = OUTPUT_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('APP_HTTPS', '').lower() in {'1', 'true', 'yes'},
)

APP_USERNAME = os.environ.get('APP_USERNAME', '').strip()
APP_PASSWORD = os.environ.get('APP_PASSWORD', '')

CONTRACTS_INDEX_FILE = 'contracts_index.json'
_contracts_index_lock = threading.RLock()


@app.before_request
def authenticate_request():
    """Protect office data with HTTP Basic authentication when credentials are set."""
    if not APP_USERNAME or not APP_PASSWORD:
        return None
    auth = request.authorization
    valid = (
        auth is not None
        and secrets.compare_digest(auth.username or '', APP_USERNAME)
        and secrets.compare_digest(auth.password or '', APP_PASSWORD)
    )
    if not valid:
        return Response('Authentication required', 401,
                        {'WWW-Authenticate': 'Basic realm="Hotel Contract Parser"'})


@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; font-src 'self' data:; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none'"
    )
    return response


def safe_child(base, *parts):
    """Resolve a path and reject traversal outside its configured data directory."""
    root = Path(base).resolve()
    candidate = root.joinpath(*parts).resolve()
    if candidate == root or root not in candidate.parents:
        raise ValueError('Invalid path')
    return candidate


def error_response(message, exc):
    app.logger.exception(message)
    return jsonify({'error': message}), 500


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def allowed_csv_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() == 'csv'


def _contracts_index_path():
    return os.path.join(app.config['OUTPUT_FOLDER'], CONTRACTS_INDEX_FILE)


def _write_contracts_index(contracts, directories=None):
    """Atomically replace the library index so readers never see a partial file."""
    path = _contracts_index_path()
    temp_path = path + '.tmp'
    if directories is None:
        directories = [
            d for d in os.listdir(app.config['OUTPUT_FOLDER'])
            if os.path.isdir(os.path.join(app.config['OUTPUT_FOLDER'], d))
        ]
    payload = {'version': 1, 'directories': directories, 'contracts': contracts}
    with open(temp_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(temp_path, path)


def _update_contracts_index(meta=None, remove_output_dir=None):
    """Best-effort index update; contract save/delete must not depend on it."""
    try:
        with _contracts_index_lock:
            path = _contracts_index_path()
            if not os.path.exists(path):
                return
            with open(path, encoding='utf-8') as f:
                payload = json.load(f)
            if not isinstance(payload, dict) or not isinstance(payload.get('contracts'), list):
                return
            contracts = payload['contracts']
            target = remove_output_dir or (meta or {}).get('output_dir')
            contracts = [c for c in contracts if c.get('output_dir') != target]
            if meta is not None:
                contracts.append(meta)
            contracts.sort(key=lambda c: c.get('output_dir', ''), reverse=True)
            _write_contracts_index(contracts)
    except Exception:
        app.logger.exception('Could not update contracts library index; it will be rebuilt on next load')


def _read_contract_meta(folder):
    path = safe_child(folder, 'meta.json')
    if path.is_file():
        with path.open(encoding='utf-8') as stream:
            return json.load(stream)
    return {}


def _contract_revision(folder, token):
    if not isinstance(token, str) or not re.fullmatch(r'[0-9a-f]{32}', token):
        raise ValueError('Invalid contract revision')
    return safe_child(folder, '.revisions', token)


def _write_active_meta(folder, meta):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder,
                                         prefix='.meta-', suffix='.tmp', delete=False) as stream:
            temp_path = Path(stream.name)
            json.dump(meta, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, folder / 'meta.json')
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _save_manual_contract(data, rows):
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    token = uuid4().hex
    existing_dir = (data.get('save_to_output_dir') or '').strip()
    root = Path(app.config['OUTPUT_FOLDER']).resolve()
    name = existing_dir or f'manual_{stamp}_{token}'
    if any(part in name for part in ('/', '\\', '..', ':')):
        raise ValueError('Invalid saved contract folder')
    folder = safe_child(root, name)
    if folder != root / name:
        raise ValueError('Invalid saved contract folder')

    with _contracts_index_lock:
        if existing_dir:
            if not folder.is_dir():
                raise FileNotFoundError(name)
        else:
            folder.mkdir()
        revision = _contract_revision(folder, token)
        filename = f"{safe_file_stem(data['hotel_name'])}_{stamp}_{token}.csv"
        csv_path = revision / filename
        form_path = revision / 'entry_data.json'
        meta = {
            'source': 'manual',
            'hotel_name': data['hotel_name'].strip(),
            'hotel_group': data.get('hotel_group') or 'Single',
            'location': data.get('location_name') or '',
            'csv_file': filename,
            'xlsx_file': None,
            'row_count': len(rows),
            'created_at': datetime.now().isoformat(),
            'output_dir': name,
            'contract_year': data.get('contract_year', ''),
            'base_plan': data.get('base_plan', ''),
            'revision': token,
        }
        revision.mkdir(parents=True)
        try:
            with csv_path.open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=CSV_COLUMNS)
                writer.writeheader()
                writer.writerows(rows)
                stream.flush()
                os.fsync(stream.fileno())
            with form_path.open('w', encoding='utf-8') as stream:
                saved = dict(data)
                saved.pop('save_to_output_dir', None)
                json.dump(saved, stream, indent=2, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            # Invalidate the derived cache before switching the active revision.
            Path(_contracts_index_path()).unlink(missing_ok=True)
            _write_active_meta(folder, meta)
        except Exception:
            csv_path.unlink(missing_ok=True)
            form_path.unlink(missing_ok=True)
            revision.rmdir()
            if not existing_dir:
                revision.parent.rmdir()
                folder.rmdir()
            raise
        return meta


def _stay_preview(periods, arrival, departure):
    """Return consecutive nights, including gaps, with checkout excluded."""
    result = []

    def add_period(first, stop, rates):
        result.append({
            'start': date.fromordinal(first).isoformat(),
            'end': date.fromordinal(stop - 1).isoformat(),
            'nights': stop - first,
            'rates': rates,
        })

    next_night = arrival
    for (first, stop), rates in sorted(periods.items()):
        if first > next_night:
            add_period(next_night, first, [])
        add_period(first, stop, rates)
        next_night = stop
    if next_night < departure:
        add_period(next_night, departure, [])
    return result


# ── CSV column order (matches CRM schema) ────────────────────────────────────
CSV_COLUMNS = [
    'location_name', 'hotel_name', 'hotel_group', 'hotel_desc',
    'inside_restricted_area', 'margin', 'ignore_proposal_margin',
    'currency', 'room_name', 'room_desc', 'max_cap',
    'min_age', 'max_age', 'min_pax', 'max_pax',
    'cost', 'single_supplement', 'hb_supplement', 'fb_supplement',
    'start_date', 'end_date',
]
SEASON_OVERRIDE_FIELDS = {'cost', 'single_supp', 'hb_supp', 'fb_supp'}


# ─────────────────────────────────────────────────────────────────────────────
@app.route('/')
def index():
    return render_template('index.html')


# ── PDF upload (original) ─────────────────────────────────────────────────────
@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file selected'}), 400

    file = request.files['file']
    if not file.filename or not allowed_file(file.filename):
        return jsonify({'error': 'Only PDF files are allowed'}), 400

    try:
        filename  = secure_filename(file.filename)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        token = uuid4().hex
        staging = Path(app.config['UPLOAD_FOLDER'], token)
        staging.mkdir()
        filepath = str(staging / f'{timestamp}_{filename}')
        file.save(filepath)

        output_name   = f'output_{timestamp}_{token}'
        output_dir    = os.path.join(app.config['OUTPUT_FOLDER'], output_name)
        year_override = request.form.get('year', '').strip() or None

        result = parse_pdf(pdf_path=filepath, output_dir=output_dir, year_override=year_override)

        # Reformat dates in the generated CSV to DD/MM/YYYY
        csv_path = result['csv']
        rows_data = []
        if os.path.exists(csv_path):
            with open(csv_path, newline='', encoding='utf-8') as f:
                rows_data = list(csv.DictReader(f))
            for row in rows_data:
                if row.get('start_date'): row['start_date'] = normalise_date(row['start_date'])
                if row.get('end_date'):   row['end_date']   = normalise_date(row['end_date'])
            with open(csv_path, 'w', newline='', encoding='utf-8') as f:
                writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
                writer.writeheader()
                writer.writerows(rows_data)

        # Save metadata for contracts library
        first = rows_data[0] if rows_data else {}
        meta = {
            'source':       'pdf',
            'original_pdf': filename,
            'hotel_name':   first.get('hotel_name', ''),
            'hotel_group':  first.get('hotel_group', '') or 'Single',
            'location':     first.get('location_name', '') or '',
            'csv_file':     os.path.basename(csv_path),
            'xlsx_file':    os.path.basename(result['xlsx']) if result.get('xlsx') else None,
            'row_count':    len(rows_data),
            'created_at':   datetime.now().isoformat(),
            'output_dir':   output_name,
        }
        with open(os.path.join(output_dir, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump(meta, f, indent=2)
        indexed_meta = dict(meta)
        indexed_meta['has_entry_data'] = False
        _update_contracts_index(meta=indexed_meta)

        return jsonify({
            'success':    True,
            'message':    'PDF processed successfully!',
            'csv_file':   os.path.basename(csv_path),
            'output_dir': output_name,
            'excel_file': os.path.basename(result['xlsx']) if result.get('xlsx') else None,
        })
    except Exception as e:
        return error_response('Error processing PDF', e)


@app.post('/manual/preview', endpoint='preview_manual_rates')
@app.route('/manual', methods=['POST'])
def manual_entry():
    """
    Accepts JSON from the manual entry form (rate table design) and writes a CRM-ready CSV.

    Expected JSON shape:
    {
        hotel_name, contract_year, base_plan, hotel_desc, notes,
        season_rows:  [{sid, name}, ...],
        room_cols:    [{colId, name, max_cap, cost_basis}, ...],
        cost_matrix:  {sid: {colId: cost}, ...},
        date_ranges:  [{sid, start, end}, ...],
        age_bands:    [{label, min_age, max_age, discount, notes}, ...],
        hb_supplement, fb_supplement,
        meal_costs:   {breakfast, lunch, dinner},
        extra_supplements: [{name, override_type, override_types, ...}, ...],
        guide_accommodation: {amount, price_type, room_id, basis, group_count, coverage, season_ids, start, end} or null,
    }

    Single supplement rule
    ----------------------
    cost_pp  = room_cost / max_cap          (always divide by capacity)
    sgl_supp = cost_pp                      (what one person pays per night)
    Applied to child and adult only; infant always 0.
    """
    try:
        data = request.get_json(force=True)
        if not data:
            return jsonify({'error': 'No JSON data received'}), 400

        hotel_name  = data.get('hotel_name', '').strip()
        location_name = data.get('location_name', '').strip()
        hotel_desc  = data.get('hotel_desc', '')
        room_desc   = data.get('room_desc', '')
        inside_restricted_area = data.get('inside_restricted_area', 'FALSE') or 'FALSE'
        ignore_proposal_margin = data.get('ignore_proposal_margin', 'FALSE') or 'FALSE'
        season_rows = data.get('season_rows', [])   # [{sid, name}]
        room_cols   = data.get('room_cols',   [])   # [{colId, name, max_cap, cost_basis}]
        cost_matrix = data.get('cost_matrix', {})   # {sid: {colId: cost}}
        date_ranges = data.get('date_ranges', [])   # [{sid, start, end}]
        age_bands   = data.get('age_bands',   [])
        extra_supplements = data.get('extra_supplements', [])
        hb_global   = float(data.get('hb_supplement', 0))
        fb_global   = float(data.get('fb_supplement', 0))

        if not hotel_name:
            return jsonify({'error': 'Hotel name is required.', 'field': 'hotel_name'}), 400
        if not season_rows:
            return jsonify({'error': 'Add at least one season row in the rate table.', 'field': 'season_rows'}), 400
        if not room_cols:
            return jsonify({'error': 'Add at least one room column in the rate table.', 'field': 'room_cols'}), 400
        if not date_ranges:
            return jsonify({'error': 'Add at least one date range.', 'field': 'date_ranges'}), 400

        # sid → season name lookup
        season_name_map = {s['sid']: s['name'] for s in season_rows}
        app.logger.debug(f"[manual] season_name_map={season_name_map}")
        app.logger.debug(f"[manual] age_bands={age_bands}")
        app.logger.debug(f"[manual] extra_supplements={extra_supplements}")

        # Use age bands exactly as entered — no auto-injection of infant or any preset
        if not age_bands:
            return jsonify({'error': 'Add at least one age band.', 'field': 'age_bands'}), 400
        season_overrides = []
        for index, supplement in enumerate(extra_supplements):
            override_type = supplement.get('override_type')
            if override_type == 'season_override':
                fields = supplement.get('override_types')
                if (not isinstance(fields, list) or not fields
                        or any(not isinstance(field, str) or field not in SEASON_OVERRIDE_FIELDS for field in fields)):
                    name = supplement.get('name') or 'the extra supplement'
                    return jsonify({'error': f'Choose valid override fields for {name}.',
                                    'field': 'extra_supplements', 'index': index}), 400
                season_overrides.append((fields, supplement))
            elif isinstance(override_type, str) and override_type in SEASON_OVERRIDE_FIELDS:
                season_overrides.append(((override_type,), supplement))
        season_overrides.sort(key=lambda rule: bool(rule[1].get('csv_exact')))

        error_field = 'child_occupancy'
        try:
            room_desc = add_child_occupancy_notes(room_desc, age_bands)
            error_field = 'date_ranges'
            periods = rate_periods(
                date_ranges,
                extra_supplements,
                {room.get('colId', '') for room in room_cols},
                {age_band_key(band.get('label', 'adult'), int(band.get('min_age', 0)),
                              int(band.get('max_age', 99))) for band in age_bands},
                season_name_map,
            )
            error_field = 'guide_accommodation'
            guide_rates = guide_accommodation_rate(data.get('guide_accommodation'), date_ranges, cost_matrix, room_cols)
            if guide_rates and any(room.get('name', '').strip().casefold() == GUIDE_ACCOMMODATION_NAME.casefold()
                                  for room in room_cols):
                error_field = 'room_cols'
                raise ValueError('A room already uses the name Guide / Driver Accommodation. '
                                 'Rename that room before adding a separate guide / driver rate.')
        except RatePeriodError as exc:
            return jsonify({'error': str(exc), 'field': exc.field, 'index': exc.index}), 400
        except ValueError as exc:
            return jsonify({'error': str(exc), 'field': error_field}), 400

        csv_gaps = rate_gap_bands(data)
        active_bands = {(int(band.get('min_age', 0)), int(band.get('max_age', 99))) for band in age_bands}
        skipped_cells = set()
        for sid in dict.fromkeys(period[0] for period in periods):
            for room in room_cols:
                col_id = room['colId']
                cost = (cost_matrix.get(sid) or {}).get(col_id)
                if cost in (None, '') and active_bands <= csv_gaps.get((sid, col_id), set()):
                    skipped_cells.add((sid, col_id))
                    continue
                try:
                    valid_rate = not isinstance(cost, bool) and math.isfinite(float(cost)) and float(cost) >= 0
                except (TypeError, ValueError, OverflowError):
                    valid_rate = False
                if not valid_rate:
                    return jsonify({
                        'error': f"Enter a valid rate for {room['name']} in {season_name_map[sid]}. "
                                 'Enter 0 for a complimentary rate.',
                        'field': 'cost_matrix', 'sid': sid, 'col_id': col_id,
                    }), 400

        previewing = request.endpoint == 'preview_manual_rates'
        preview_periods = {}
        if previewing:
            room_id = request.args.get('room')
            stay = 'check_in' in request.args or 'check_out' in request.args
            try:
                arrival = date.fromisoformat(request.args.get('check_in' if stay else 'date', '')).toordinal()
                departure = (date.fromisoformat(request.args.get('check_out', '')).toordinal()
                             if stay else arrival + 1)
            except ValueError:
                return jsonify({'error': 'Choose valid check-in and check-out dates.' if stay
                                else 'Choose a valid night to preview.'}), 400
            if departure <= arrival:
                return jsonify({'error': 'Check-out must be after check-in.'}), 400
            room_cols = [room for room in room_cols if room['colId'] == room_id]
            if not room_cols:
                return jsonify({'error': 'Choose a room to preview.'}), 400

        rows = []
        for room in room_cols:
            room_name    = room.get('name', 'Room')
            max_cap      = max(int(room.get('max_cap', 1)), 1)
            col_id       = room.get('colId', '')
            previous_rows = {}

            for sid, start, end, active_charges, starts_range in periods:
                if starts_range:
                    previous_rows.clear()
                cell = (sid, col_id)
                if cell in skipped_cells:
                    continue
                if previewing:
                    first = max(arrival, datetime.strptime(start, '%d/%m/%Y').toordinal())
                    stop = min(departure, datetime.strptime(end, '%d/%m/%Y').toordinal() + 1)
                    if first >= stop:
                        continue
                    preview_rates = preview_periods.setdefault((first, stop), [])
                start_date = normalise_date(start)
                end_date = normalise_date(end)

                raw_cost = float(cost_matrix[sid][col_id])

                cost_pp = room_rate_per_person(raw_cost, room)

                sgl_supp = single_supplement_for_room(cost_pp, room)

                # Check if any extra supplement overrides single/hb/fb for this room
                def get_extra_override(otype, band_label, band_min, band_max, *, csv_only=False):
                    for fields, xs in season_overrides:
                        if otype not in fields: continue
                        exact = xs.get('csv_exact')
                        if csv_only and not exact: continue
                        xs_rooms = xs.get('rooms') or ([xs.get('room')] if xs.get('room') else [])
                        xs_bands = xs.get('bands') or ([xs.get('band')] if xs.get('band') else [])
                        xs_rooms = [r for r in xs_rooms if r]
                        xs_bands = [b for b in xs_bands if b]
                        if exact:
                            if col_id not in (xs.get('room_ids') or []) or not xs_bands: continue
                        elif xs_rooms and room_name not in xs_rooms: continue
                        # Band matching: values look like "child_13_16"; empty list means all bands.
                        if xs_bands:
                            band_matches = False
                            for xs_band in xs_bands:
                                parts = xs_band.split('_')
                                band_type = parts[0]
                                if band_type != band_label:
                                    continue
                                if len(parts) >= 3 and band_min is not None and band_max is not None:
                                    try:
                                        if int(parts[1]) != band_min or int(parts[2]) != band_max:
                                            continue
                                    except (ValueError, IndexError):
                                        pass
                                band_matches = True
                                break
                            if not band_matches:
                                continue
                        season_amounts = xs.get('season_amounts', [])
                        if season_amounts:
                            match = next((sa for sa in season_amounts if
                                          (sa.get('season_id') == sid if exact else
                                           sa.get('season', '') == season_name_map[sid])), None)
                            if not match:
                                continue
                            amt      = float(match.get('amount', 0) or 0)
                            amt_type = match.get('amount_type', 'usd')
                        else:
                            continue
                        if amt_type == 'pct':
                            return round(cost_pp * amt / 100.0, 2)
                        return amt
                    return None

                for band_index, band in enumerate(age_bands):
                    label         = band.get('label', 'adult')
                    min_age       = int(band.get('min_age', 0))
                    max_age       = int(band.get('max_age', 99))
                    discount      = float(band.get('discount', 100))
                    gaps = csv_gaps.get(cell, set())
                    if (min_age, max_age) in gaps and not active_bands <= gaps:
                        continue
                    prices = base_rate_values(cost_pp, sgl_supp, band, hb_global, fb_global)
                    for key, field in RATE_FIELDS.items():
                        override = get_extra_override(key, label, min_age, max_age,
                                                      csv_only=discount == 0 and key in ('cost', 'single_supp'))
                        if override is not None:
                            prices[field] = override
                    row_cost = prices['cost']
                    band_key = age_band_key(label, min_age, max_age)
                    night_charge = sum(amounts.get(band_key, 0)
                                       for rooms, amounts in active_charges if col_id in rooms)
                    single_supplement = prices['single_supplement']
                    if single_supplement > 0 and night_charge:
                        single_supplement = round(single_supplement + night_charge, 2)

                    row = {
                        'location_name':          location_name,
                        'hotel_name':             hotel_name,
                        'hotel_group':            '',
                        'hotel_desc':             hotel_desc,
                        'inside_restricted_area': inside_restricted_area,
                        'margin':                 0,
                        'ignore_proposal_margin': ignore_proposal_margin,
                        'currency':               'USD',
                        'room_name':              room_name,
                        'room_desc':              room_desc,
                        'max_cap':                max_cap,
                        'min_age':                min_age,
                        'max_age':                max_age,
                        'min_pax':                1,
                        'max_pax':                max_cap,
                        'cost':                   round(row_cost + night_charge, 2) if night_charge else row_cost,
                        'single_supplement':      single_supplement,
                        'hb_supplement':          prices['hb_supplement'],
                        'fb_supplement':          prices['fb_supplement'],
                        'start_date':             start_date,
                        'end_date':               end_date,
                    }
                    if previewing:
                        preview_rates.append({
                            'label': label, 'min_age': min_age, 'max_age': max_age,
                            'base': row_cost, 'festival': night_charge, 'final': row['cost'],
                            'single_supplement': single_supplement,
                        })
                    else:
                        # Keep each original season range intact wherever the exported prices agree.
                        previous = previous_rows.get(band_index)
                        if previous and all(previous[field] == row[field] for field in RATE_FIELDS.values()):
                            previous['end_date'] = end_date
                        else:
                            rows.append(row)
                            previous_rows[band_index] = row

        if previewing:
            if not stay:
                return jsonify({'success': True, 'currency': 'USD',
                                'rates': preview_periods.get((arrival, departure), [])})
            return jsonify({'success': True, 'currency': 'USD', 'nights': departure - arrival,
                            'periods': _stay_preview(preview_periods, arrival, departure)})
        if not rows:
            return jsonify({'error': 'Enter at least one room rate for a covered date.', 'field': 'cost_matrix'}), 400
        if guide_rates:
            guide_row = {
                **rows[0],
                'room_name': GUIDE_ACCOMMODATION_NAME,
                'max_cap': 1,
                'min_age': 0,
                'max_age': 99,
                'min_pax': 1,
                'max_pax': 1,
                'single_supplement': 0,
                'hb_supplement': 0,
                'fb_supplement': 0,
            }
            rows.extend({**guide_row, **rate} for rate in guide_rates)

        try:
            meta = _save_manual_contract(data, rows)
        except FileNotFoundError:
            return jsonify({'error': 'Saved contract folder was not found.'}), 404
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400

        return jsonify({
            'success':    True,
            'hotel_name': hotel_name,
            'row_count':  len(rows),
            'csv_file':   meta['csv_file'],
            'output_dir': meta['output_dir'],
        })

    except Exception as e:
        return error_response('Error generating CSV', e)


# ── Parse PDF for manual form pre-fill ───────────────────────────────────────
@app.route('/parse_for_manual', methods=['POST'])
def parse_for_manual():
    """
    Parses a PDF and returns structured JSON to pre-populate the manual entry form.
    Does NOT write any CSV — just returns the extracted data for review.
    """
    if 'file' not in request.files:
        return jsonify({'error': 'No file selected'}), 400

    file = request.files['file']
    if not file.filename or not allowed_file(file.filename):
        return jsonify({'error': 'Only PDF files are allowed'}), 400

    try:
        from main import extract_for_manual

        filename  = secure_filename(file.filename)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filepath  = os.path.join(app.config['UPLOAD_FOLDER'], f'manual_{timestamp}_{filename}')
        file.save(filepath)

        year_override = request.form.get('year', '').strip() or None
        data = extract_for_manual(filepath, year_override=year_override)

        return jsonify({'success': True, **data})

    except Exception as e:
        return error_response('Could not parse PDF', e)


@app.route('/import_generated_csv', methods=['POST'])
def import_generated_csv_route():
    """Import an existing generated CRM CSV and return manual-editor JSON."""
    if 'file' not in request.files:
        return jsonify({'error': 'No CSV file selected'}), 400

    file = request.files['file']
    if not file.filename or not allowed_csv_file(file.filename):
        return jsonify({'error': 'Only CSV files are allowed'}), 400

    try:
        filename = secure_filename(file.filename)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        staging = Path(app.config['UPLOAD_FOLDER'], f'csv_import_{timestamp}_{uuid4().hex}')
        staging.mkdir()
        filepath = staging / filename
        file.save(filepath)

        data = import_generated_csv(filepath)
        return jsonify(data)

    except ValueError as e:
        return jsonify({'error': str(e)}), 422
    except Exception as e:
        return error_response('Could not import CSV', e)


# ── File download ─────────────────────────────────────────────────────────────
@app.route('/download/<output_dir>/<filename>')
def download_file(output_dir, filename):
    try:
        folder = safe_child(app.config['OUTPUT_FOLDER'], output_dir)
        file_path = safe_child(folder, filename)
        if not file_path.is_file():
            versioned = re.search(r'_([0-9a-f]{32})\.csv$', filename)
            if versioned:
                file_path = safe_child(_contract_revision(folder, versioned.group(1)), filename)
        if not file_path.is_file():
            return jsonify({'error': 'File not found'}), 404
        return send_file(file_path, as_attachment=True)
    except ValueError:
        return jsonify({'error': 'Invalid file path'}), 400
    except Exception as e:
        return error_response('Error downloading file', e)


# ── Logs ──────────────────────────────────────────────────────────────────────
@app.route('/logs/<output_dir>')
def view_logs(output_dir):
    try:
        if output_dir == 'latest':
            # Find most recent output folder
            dirs = sorted([
                d for d in os.listdir(app.config['OUTPUT_FOLDER'])
                if os.path.isdir(os.path.join(app.config['OUTPUT_FOLDER'], d))
            ], reverse=True)
            if not dirs:
                return jsonify({'text': 'No logs yet.'})
            output_dir = dirs[0]

        log_dir = safe_child(app.config['OUTPUT_FOLDER'], output_dir, 'logs')
        logs    = {}

        json_path = os.path.join(log_dir, 'audit_log.json')
        if os.path.exists(json_path):
            with open(json_path, encoding='utf-8') as f:
                logs['json'] = json.load(f)

        txt_path = os.path.join(log_dir, 'audit_log.txt')
        if os.path.exists(txt_path):
            with open(txt_path, encoding='utf-8') as f:
                logs['text'] = f.read()

        if not logs:
            logs['text'] = 'No logs available for this run.'

        return jsonify(logs)
    except ValueError:
        return jsonify({'error': 'Invalid folder'}), 400
    except Exception as e:
        return error_response('Error reading logs', e)



# ── Contracts Library ─────────────────────────────────────────────────────────
@app.route('/library')
def library():
    return render_template('library.html')


@app.route('/api/contracts')
def list_contracts():
    """Return the cached library index, rebuilding it with the legacy scan if needed."""
    with _contracts_index_lock:
        return _list_contracts()


def _list_contracts():
    out_dir = app.config['OUTPUT_FOLDER']
    contracts = []
    try:
        dirs = sorted([
            d for d in os.listdir(out_dir)
            if os.path.isdir(os.path.join(out_dir, d))
        ], reverse=True)
    except FileNotFoundError:
        return jsonify([])

    index_path = _contracts_index_path()
    try:
        with _contracts_index_lock:
            if os.path.exists(index_path):
                with open(index_path, encoding='utf-8') as f:
                    payload = json.load(f)
                if (isinstance(payload, dict)
                        and isinstance(payload.get('contracts'), list)
                        and set(payload.get('directories', [])) == set(dirs)):
                    return jsonify(payload['contracts'])
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        app.logger.warning('Contracts library index is invalid; rebuilding it', exc_info=True)

    for d in dirs:
        folder = os.path.join(out_dir, d)
        meta_file = os.path.join(folder, 'meta.json')

        if os.path.exists(meta_file):
            with open(meta_file, encoding='utf-8') as f:
                meta = json.load(f)
        else:
            # Legacy: read first row of any CSV in the folder
            csvs = [f for f in os.listdir(folder) if f.endswith('.csv')]
            if not csvs:
                continue
            csv_file = csvs[0]
            try:
                with open(os.path.join(folder, csv_file), newline='', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    first  = next(reader, {})
                meta = {
                    'source':      'legacy',
                    'hotel_name':  first.get('hotel_name', d),
                    'hotel_group': first.get('hotel_group', '') or 'Single',
                    'location':    first.get('location_name', '') or '',
                    'csv_file':    csv_file,
                    'xlsx_file':   None,
                    'row_count':   None,
                    'created_at':  None,
                    'output_dir':  d,
                    'contract_year': '',
                    'base_plan':   '',
                }
            except Exception:
                continue

        # Published revisions own the CSV and editor data. Older records keep their root layout.
        files = os.listdir(folder)
        meta['output_dir'] = d
        current = _contract_revision(folder, meta['revision']) if meta.get('revision') else Path(folder)
        if meta.get('revision'):
            csv_name = meta.get('csv_file')
            meta['csv_file'] = csv_name if csv_name and safe_child(current, csv_name).is_file() else None
        else:
            meta['csv_file'] = next((f for f in files if f.endswith('.csv')), meta.get('csv_file'))
        meta['xlsx_file']  = next((f for f in files if f.endswith(('.xlsx','.xls'))), meta.get('xlsx_file'))
        meta['has_entry_data'] = (current / 'entry_data.json').is_file()

        # Derive timestamp label from folder name
        parts = d.replace('manual_','').replace('output_','')
        try:
            meta['created_at'] = meta.get('created_at') or \
                datetime.strptime(parts[:15], '%Y%m%d_%H%M%S').isoformat()
        except Exception:
            pass

        contracts.append(meta)

    try:
        with _contracts_index_lock:
            _write_contracts_index(contracts, dirs)
    except OSError:
        app.logger.exception('Could not write contracts library index; using scan results')

    return jsonify(contracts)


@app.route('/api/contracts/<output_dir>', methods=['DELETE'])
def delete_contract(output_dir):
    """Delete an entire output folder."""
    if '/' in output_dir or '\\' in output_dir or '..' in output_dir:
        return jsonify({'error': 'Invalid folder name'}), 400
    try:
        folder = safe_child(app.config['OUTPUT_FOLDER'], output_dir)
    except ValueError:
        return jsonify({'error': 'Invalid folder name'}), 400
    with _contracts_index_lock:
        if not folder.is_dir():
            return jsonify({'error': 'Folder not found'}), 404
        shutil.rmtree(folder)
        _update_contracts_index(remove_output_dir=output_dir)
    return jsonify({'success': True})


@app.route('/api/contracts/<output_dir>/entry_data')
def get_entry_data(output_dir):
    """Load the saved form or offer an editable copy from a library CSV."""
    if '/' in output_dir or '\\' in output_dir or '..' in output_dir:
        return jsonify({'error': 'Invalid folder'}), 400
    try:
        folder = safe_child(app.config['OUTPUT_FOLDER'], output_dir)
        meta = _read_contract_meta(folder)
        current = _contract_revision(folder, meta['revision']) if meta.get('revision') else folder
        path = safe_child(current, 'entry_data.json')
    except ValueError:
        return jsonify({'error': 'Invalid folder'}), 400
    if path.is_file():
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        data['_output_dir'] = output_dir
        return jsonify(data)
    if request.args.get('from_csv') != '1' or not folder.is_dir():
        return jsonify({'error': 'No entry data saved for this contract'}), 404

    try:
        csv_files = [file for file in current.iterdir()
                     if file.suffix.lower() == '.csv' and not file.is_symlink() and file.is_file()]
        if not csv_files:
            return jsonify({'error': 'No CSV saved for this contract'}), 404
    except FileNotFoundError:
        return jsonify({'error': 'The saved contract is unavailable'}), 404
    except (OSError, ValueError) as exc:
        return error_response('Could not read the saved contract', exc)

    try:
        if not isinstance(meta, dict):
            meta = {}
        preferred = next((file for file in csv_files if file.name == meta.get('csv_file')), None)
        csv_path = preferred or max(csv_files, key=lambda file: (file.stat().st_mtime_ns, file.name))
        data = import_generated_csv(csv_path)
        for key in ('base_plan', 'contract_year'):
            if meta.get(key):
                data[key] = meta[key]
        data['_from_library_csv'] = True
        return jsonify(data)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 422
    except OSError as exc:
        return error_response('Could not read the saved CSV', exc)


if __name__ == '__main__':
    print('Starting Hotel Contract Parser...')
    print('Open: http://localhost:8081')
    if not APP_USERNAME or not APP_PASSWORD:
        app.logger.warning('APP_USERNAME/APP_PASSWORD are not set; access is not password protected.')
    app.run(debug=False, host=os.environ.get('APP_HOST', '127.0.0.1'),
            port=int(os.environ.get('APP_PORT', '8081')))
