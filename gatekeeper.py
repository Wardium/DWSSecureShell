from flask import Flask, request, render_template, redirect, url_for, make_response, jsonify
import argparse
import json
import os
import logging
import sys
import uuid
import subprocess
import socket
from concurrent.futures import ThreadPoolExecutor
import requests
from datetime import datetime, timedelta

# Define your allowed whitelist
ALLOWED_ORIGINS = [
    "https://teamexist.com",
    "https://www.teamexist.com",
    "https://cloud.teamexist.com",
    "https://auth.teamexist.com"
]

# Servers to ping when /api/offlinestatus is called
# Supports plain IPs ("192.168.2.111"), TCP ("192.168.2.91:5000"), or URLs ("http://...")
MONITORED_SERVERS = [
    "192.168.2.143:22",
    "192.168.2.91:22",
    "192.168.2.134:22"
]

# --- LOGGING SETUP ---
logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

app = Flask(__name__)
app.secret_key = 'weqr1234'

# --- CONFIGURATION ---
USER_PASSWORD = "weqr1234"
ADMIN_PASSWORD = "dws13125851313241086670"
DATA_FILE = 'data/access_log.json'
DATA_RETENTION_DAYS = 4
MAX_EVENTS = 120
MAX_FAILED_HISTORY = 250
TIME_FMT = "%Y-%m-%d %H:%M:%S"
WATCH_IDLE_HOURS = 2

TRUSTED_IPS = [
    "127.0.0.1",
    "192.168.2.91",
    "172.18.0.1"
]

FAILED_EVENT_TYPES = {"REJECT", "LOGIN_FAIL", "VERIFY_FAIL", "ADMIN_BAN"}


# --- HELPER FUNCTIONS FOR SERVER PINGING ---
def is_server_online(target):
    """Pings an IP, TCP IP:Port, or HTTP URL. Returns True if online, False if down."""
    target = target.strip()
    try:
        if target.startswith(('http://', 'https://')):
            resp = requests.get(target, timeout=1.5)
            return resp.status_code < 500

        if ':' in target:
            host, port = target.rsplit(':', 1)
            with socket.create_connection((host, int(port)), timeout=1.5):
                return True

        param = '-n' if os.name == 'nt' else '-c'
        wait_flag = '-w' if os.name == 'nt' else '-W'
        wait_val = '1000' if os.name == 'nt' else '1'

        res = subprocess.run(
            ['ping', param, '1', wait_flag, wait_val, target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2
        )
        return res.returncode == 0
    except Exception:
        return False


# --- HELPER FUNCTIONS FOR GEOLOCATION ---
def get_ip_location(ip, data=None):
    if ip.startswith(('192.168.', '10.', '127.', '172.')):
        return "Local Network"
    if data and ip in data.get('geo_cache', {}):
        return data['geo_cache'][ip]
    try:
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Firefox/123.0'}
        geo_resp = requests.get(
            f"http://ip-api.com/json/{ip}?fields=status,country,city",
            headers=headers,
            timeout=2
        ).json()
        if geo_resp.get('status') == 'success':
            loc = f"{geo_resp.get('city')}, {geo_resp.get('country')}"
            if data is not None:
                data.setdefault('geo_cache', {})[ip] = loc
            return loc
    except Exception:
        pass
    return "Unknown Location"


def get_gps_address(lat, lon):
    try:
        headers = {'User-Agent': 'DWSGatekeeperAuth/1.0'}
        url = f"https://nominatim.openstreetmap.org/reverse?format=json&lat={lat}&lon={lon}&zoom=18&addressdetails=1"
        res = requests.get(url, headers=headers, timeout=3).json()

        address = res.get('address', {})
        road = address.get('road', '')
        house_num = address.get('house_number', '')
        city = address.get('city') or address.get('town') or address.get('village', '')
        state = address.get('state', '')

        formatted = f"{house_num} {road}, {city}, {state}".strip().strip(',')
        return formatted if formatted else res.get('display_name', f"GPS: {lat}, {lon}")
    except Exception as e:
        logging.error(f"[Gatekeeper] Reverse Geocode error: {e}")
        return f"GPS: {lat[:7]}, {lon[:7]}"


# --- DATABASE MANAGEMENT & 4-DAY RETENTION ---
os.makedirs('data', exist_ok=True)


def default_db_structure():
    return {
        "allowed_ips": {},
        "banned_ips": {},
        "attempts": {},
        "active_sessions": {},
        "pending_logins": {},
        "known_ips": {},
        "geo_cache": {},
        "events": [],
        "failed_history": [],
        "last_event_id": 0
    }


def parse_timestamp(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        return datetime.strptime(ts_str, TIME_FMT)
    except ValueError:
        return None


def is_within_retention(ts_str, cutoff):
    dt = parse_timestamp(ts_str)
    return dt is not None and dt >= cutoff

def get_recently_active_sessions(data, idle_hours=WATCH_IDLE_HOURS):
    """Returns only active sessions that have pinged within idle_hours (watcher display only)."""
    cutoff = datetime.now() - timedelta(hours=idle_hours)
    recent = {}
    for sid, sess in data.get('active_sessions', {}).items():
        if not isinstance(sess, dict):
            continue
        last_activity = sess.get('last_seen') or sess.get('time')
        if is_within_retention(last_activity, cutoff):
            recent[sid] = sess
    return recent


def record_event(data, event_type, ip, route, status_code, detail="", location=None, user_agent=None, origin=None, session_id=None):
    """Appends a real network/auth event to the live queue and archives failed attempts for replay."""
    now_str = datetime.now().strftime(TIME_FMT)
    if not user_agent:
        user_agent = request.headers.get('User-Agent', 'Unknown Browser')
    short_ua = user_agent[:48] + "..." if len(user_agent) > 48 else user_agent

    if not location:
        existing_loc = data.get('known_ips', {}).get(ip, {}).get('location')
        location = existing_loc if existing_loc else ("📍 " + get_ip_location(ip, data))

    data.setdefault('known_ips', {})[ip] = {
        "ip": ip,
        "location": location,
        "device_info": short_ua,
        "last_route": route,
        "last_seen": now_str,
        "last_status": status_code
    }

    next_id = int(data.get('last_event_id', 0)) + 1
    data['last_event_id'] = next_id

    event_obj = {
        "id": next_id,
        "type": event_type,
        "ip": ip,
        "route": route,
        "status": status_code,
        "detail": detail,
        "location": location,
        "device_info": short_ua,
        "origin": origin or "",
        "session_id": session_id or "",
        "time": now_str
    }

    events = data.setdefault('events', [])
    events.append(event_obj)
    if len(events) > MAX_EVENTS:
        data['events'] = events[-MAX_EVENTS:]

    # Archive failed attempts (automatically pruned after DATA_RETENTION_DAYS)
    if event_type in FAILED_EVENT_TYPES:
        failed_hist = data.setdefault('failed_history', [])
        failed_hist.append(event_obj)
        if len(failed_hist) > MAX_FAILED_HISTORY:
            data['failed_history'] = failed_hist[-MAX_FAILED_HISTORY:]


def backfill_failed_history(data):
    """Seeds recent failed attempts (within retention window) into failed_history if missing."""
    cutoff = datetime.now() - timedelta(days=DATA_RETENTION_DAYS)
    failed_hist = data.setdefault('failed_history', [])
    existing_sigs = {
        (item.get('id', 0), item.get('ip'), item.get('time'), item.get('route'))
        for item in failed_hist
    }
    existing_ips = {item.get('ip') for item in failed_hist}
    changed = False

    # Backfill recent failures from events
    for ev in data.get('events', []):
        if ev.get('type') in FAILED_EVENT_TYPES and is_within_retention(ev.get('time'), cutoff):
            sig = (ev.get('id', 0), ev.get('ip'), ev.get('time'), ev.get('route'))
            if sig not in existing_sigs:
                failed_hist.append(ev)
                existing_sigs.add(sig)
                existing_ips.add(ev.get('ip'))
                changed = True

    # Backfill recent attempts
    for ip, info in data.get('attempts', {}).items():
        ts = info.get('time')
        if ip not in existing_ips and is_within_retention(ts, cutoff):
            failed_hist.append({
                "id": 0,
                "type": "REJECT",
                "ip": ip,
                "route": "/auth",
                "status": 401,
                "detail": f"Past attempt ({info.get('count', 1)}x)",
                "location": info.get('location', '📍 Unknown Location'),
                "device_info": "Recorded in access_log.json",
                "origin": "",
                "session_id": "",
                "time": ts
            })
            existing_ips.add(ip)
            changed = True

    # Backfill only recently banned IPs (older bans stay active in banned_ips without cluttering the storm)
    for ip, info in data.get('banned_ips', {}).items():
        ts = info.get('time')
        if ip not in existing_ips and is_within_retention(ts, cutoff):
            failed_hist.append({
                "id": 0,
                "type": "ADMIN_BAN",
                "ip": ip,
                "route": "/auth",
                "status": 403,
                "detail": "Banned IP address",
                "location": data.get('known_ips', {}).get(ip, {}).get('location', '📍 Unknown Location'),
                "device_info": "Banned in access_log.json",
                "origin": "",
                "session_id": "",
                "time": ts
            })
            existing_ips.add(ip)
            changed = True

    if len(failed_hist) > MAX_FAILED_HISTORY:
        data['failed_history'] = failed_hist[-MAX_FAILED_HISTORY:]
        changed = True

    return changed


def prune_old_data(data):
    """
    Prunes expired short-lived states (attempts, pending_logins) and all telemetry/history
    older than DATA_RETENTION_DAYS. Preserves active_sessions, allowed_ips, and banned_ips.
    Returns (data, stats_dict) where stats_dict['changed'] indicates if anything was modified.
    """
    now = datetime.now()
    cutoff = now - timedelta(days=DATA_RETENTION_DAYS)
    stats = {
        "changed": False,
        "attempts": 0,
        "pending_logins": 0,
        "events": 0,
        "failed_history": 0,
        "known_ips": 0,
        "geo_cache": 0
    }

    # 1. Expire short-lived attempt counters (> 5 minutes)
    for ip, info in list(data.get('attempts', {}).items()):
        last_attempt = parse_timestamp(info.get('time') if isinstance(info, dict) else None)
        if not last_attempt or (now - last_attempt > timedelta(minutes=5)):
            data['attempts'].pop(ip, None)
            stats['attempts'] += 1
            stats['changed'] = True

    # 2. Expire timed-out lock screen waits (> 75 seconds)
    expired_pending = []
    for ip, info in list(data.get('pending_logins', {}).items()):
        wait_start = parse_timestamp(info.get('time') if isinstance(info, dict) else None)
        if not wait_start or (now - wait_start > timedelta(seconds=75)):
            expired_pending.append((ip, info if isinstance(info, dict) else {}))

    for ip, info in expired_pending:
        data['pending_logins'].pop(ip, None)
        stats['pending_logins'] += 1
        stats['changed'] = True
        record_event(
            data,
            event_type="LOCK_ABANDON",
            ip=ip,
            route="/login",
            status_code=408,
            detail="Lock screen timed out / closed",
            location=info.get('location'),
            user_agent=info.get('device_info')
        )

    # 3. Prune live events older than DATA_RETENTION_DAYS
    orig_events = data.get('events', [])
    fresh_events = [ev for ev in orig_events if isinstance(ev, dict) and is_within_retention(ev.get('time'), cutoff)]
    if len(fresh_events) > MAX_EVENTS:
        fresh_events = fresh_events[-MAX_EVENTS:]
    if len(fresh_events) != len(orig_events):
        stats['events'] = len(orig_events) - len(fresh_events)
        data['events'] = fresh_events
        stats['changed'] = True

    # 4. Prune failed_history older than DATA_RETENTION_DAYS
    orig_failed = data.get('failed_history', [])
    fresh_failed = [ev for ev in orig_failed if isinstance(ev, dict) and is_within_retention(ev.get('time'), cutoff)]
    if len(fresh_failed) > MAX_FAILED_HISTORY:
        fresh_failed = fresh_failed[-MAX_FAILED_HISTORY:]
    if len(fresh_failed) != len(orig_failed):
        stats['failed_history'] = len(orig_failed) - len(fresh_failed)
        data['failed_history'] = fresh_failed
        stats['changed'] = True

    # 5. Prune known_ips older than DATA_RETENTION_DAYS (keep currently active/whitelisted/pending IPs)
    protected_ips = set(data.get('allowed_ips', {}).keys()) | set(data.get('pending_logins', {}).keys())
    for sess in data.get('active_sessions', {}).values():
        if isinstance(sess, dict) and sess.get('ip'):
            protected_ips.add(sess['ip'])

    for ip, info in list(data.get('known_ips', {}).items()):
        if ip in protected_ips:
            continue
        last_seen = info.get('last_seen') if isinstance(info, dict) else None
        if not is_within_retention(last_seen, cutoff):
            data['known_ips'].pop(ip, None)
            stats['known_ips'] += 1
            stats['changed'] = True

    # 6. Sweep orphaned geo_cache entries for IPs no longer referenced anywhere in the file
    referenced_ips = (
        protected_ips
        | set(data.get('known_ips', {}).keys())
        | set(data.get('banned_ips', {}).keys())
        | set(data.get('attempts', {}).keys())
        | {ev.get('ip') for ev in data.get('events', []) if ev.get('ip')}
        | {ev.get('ip') for ev in data.get('failed_history', []) if ev.get('ip')}
    )
    for ip in list(data.get('geo_cache', {}).keys()):
        if ip not in referenced_ips:
            data['geo_cache'].pop(ip, None)
            stats['geo_cache'] += 1
            stats['changed'] = True

    return data, stats


def load_data(return_stats=False):
    defaults = default_db_structure()

    if not os.path.exists(DATA_FILE):
        return (defaults, {"changed": False}) if return_stats else defaults

    try:
        with open(DATA_FILE, 'r') as f:
            data = json.load(f)
    except Exception as e:
        logging.warning(f"[Gatekeeper] Database corrupted or empty ({e}). Rebuilding clean state...")
        return (defaults, {"changed": True}) if return_stats else defaults

    if not isinstance(data, dict):
        return (defaults, {"changed": True}) if return_stats else defaults

    schema_changed = False
    for key, default_val in defaults.items():
        if key not in data or not isinstance(data[key], type(default_val)):
            data[key] = default_val
            schema_changed = True

    backfilled = backfill_failed_history(data)
    data, stats = prune_old_data(data)
    if schema_changed or backfilled:
        stats['changed'] = True

    return (data, stats) if return_stats else data


def save_data(data):
    data, _ = prune_old_data(data)
    temp_file = f"{DATA_FILE}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_file, 'w') as f:
            json.dump(data, f, indent=4)
        os.replace(temp_file, DATA_FILE)
    except Exception as e:
        logging.error(f"[Gatekeeper] Failed to save database atomically: {e}")
        if os.path.exists(temp_file):
            os.remove(temp_file)


def prune_database_file():
    """Immediately loads, prunes >4-day-old records from data/access_log.json, and saves atomically."""
    if not os.path.exists(DATA_FILE):
        logging.info(f"[Gatekeeper] No existing {DATA_FILE} to prune; starting clean.")
        return
    data, stats = load_data(return_stats=True)
    if stats.get('changed'):
        save_data(data)
        logging.info(
            f"[Gatekeeper] Pruned {DATA_FILE} ({DATA_RETENTION_DAYS}d retention): "
            f"-{stats.get('events', 0)} events, "
            f"-{stats.get('failed_history', 0)} failed_history, "
            f"-{stats.get('known_ips', 0)} known_ips, "
            f"-{stats.get('geo_cache', 0)} geo_cache, "
            f"-{stats.get('attempts', 0)} attempts."
        )
    else:
        logging.info(f"[Gatekeeper] {DATA_FILE} is already clean within the {DATA_RETENTION_DAYS}-day retention window.")


def get_client_ip():
    forwarded_ip = request.headers.get('X-Original-Remote-Addr')
    if not forwarded_ip:
        forwarded_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    return (forwarded_ip or "127.0.0.1").split(',')[0].strip()


def should_emit_pass_event(data, ip, cooldown_sec=4):
    now = datetime.now()
    for ev in reversed(data.get('events', [])):
        if ev.get('ip') == ip and ev.get('type') in ('AUTH_OK', 'VERIFY_OK'):
            ev_time = parse_timestamp(ev.get('time'))
            if ev_time and (now - ev_time).total_seconds() < cooldown_sec:
                return False
            break
    return True


# --- ROUTES ---

@app.route('/')
def index():
    return redirect(url_for('login'))


@app.route('/watch')
@app.route('/homebase')
def watch_homebase():
    """Zero-options real-time HomeBase visualizer."""
    return render_template('watch.html')


@app.route('/api/offlinestatus', methods=['GET', 'OPTIONS'])
def api_offline_status():
    """Pings all MONITORED_SERVERS in parallel and returns how many are offline."""
    origin = request.headers.get('Origin')

    if request.method == 'OPTIONS':
        response = make_response()
        if origin in ALLOWED_ORIGINS:
            response.headers.add("Access-Control-Allow-Origin", origin)
            response.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
            response.headers.add("Access-Control-Allow-Headers", "Content-Type")
            response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

    if origin and origin not in ALLOWED_ORIGINS:
        return jsonify({"error": "Origin not allowed"}), 403

    if not MONITORED_SERVERS:
        results = []
    else:
        with ThreadPoolExecutor(max_workers=len(MONITORED_SERVERS)) as executor:
            results = list(executor.map(is_server_online, MONITORED_SERVERS))

    offline_servers = [srv for srv, online in zip(MONITORED_SERVERS, results) if not online]
    offline_count = len(offline_servers)

    if request.args.get('raw') == '1':
        response = make_response(str(offline_count), 200)
        response.mimetype = "text/plain"
    else:
        response = jsonify({
            "offline": offline_count,
            "total": len(MONITORED_SERVERS),
            "online": len(MONITORED_SERVERS) - offline_count,
            "offline_servers": offline_servers
        })

    if origin in ALLOWED_ORIGINS:
        response.headers.add("Access-Control-Allow-Origin", origin)
        response.headers.add("Access-Control-Allow-Credentials", "true")

    return response


@app.route('/api/telemetry', methods=['GET', 'OPTIONS'])
def api_telemetry():
    """Real-time data feed for the /watch visualizer."""
    origin = request.headers.get('Origin')
    if request.method == 'OPTIONS':
        response = make_response()
        if origin in ALLOWED_ORIGINS:
            response.headers.add("Access-Control-Allow-Origin", origin)
            response.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
            response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

    since_id = request.args.get('since', default=0, type=int)
    data, stats = load_data(return_stats=True)
    if stats.get('changed'):
        save_data(data)

    new_events = [ev for ev in data.get('events', []) if ev.get('id', 0) > since_id]

    payload = {
        "server_time": datetime.now().strftime(TIME_FMT),
        "retention_days": DATA_RETENTION_DAYS,
        "last_event_id": data.get('last_event_id', 0),
        "active_sessions": get_recently_active_sessions(data),
        "allowed_ips": data.get('allowed_ips', {}),
        "banned_ips": data.get('banned_ips', {}),
        "attempts": data.get('attempts', {}),
        "pending_logins": data.get('pending_logins', {}),
        "known_ips": data.get('known_ips', {}),
        "failed_history": data.get('failed_history', []),
        "events": new_events
    }

    response = jsonify(payload)
    if origin in ALLOWED_ORIGINS:
        response.headers.add("Access-Control-Allow-Origin", origin)
        response.headers.add("Access-Control-Allow-Credentials", "true")
    return response


@app.route('/api/login_leave', methods=['POST'])
def api_login_leave():
    ip = get_client_ip()
    data = load_data()
    if ip in data.get('pending_logins', {}):
        info = data['pending_logins'].pop(ip, {})
        record_event(
            data,
            event_type="LOCK_ABANDON",
            ip=ip,
            route="/login",
            status_code=499,
            detail="Closed lock screen tab",
            location=info.get('location'),
            user_agent=info.get('device_info')
        )
        save_data(data)
    return jsonify({"status": "ok"})


@app.route('/auth')
def auth():
    ip = get_client_ip()
    target_url = request.headers.get('X-Original-URI', 'Unknown URL')

    if any(target_url.startswith(p) for p in ('/watch', '/homebase', '/api/telemetry', '/api/login_leave', '/api/offlinestatus')):
        return "OK", 200

    data = load_data()

    if ip in TRUSTED_IPS or ip.startswith(('172.', '10.', '192.168.')):
        session_id = request.cookies.get('dws_auth')
        updated = False
        if session_id and session_id in data['active_sessions']:
            data['active_sessions'][session_id]['last_seen'] = datetime.now().strftime(TIME_FMT)
            data['active_sessions'][session_id]['last_uri'] = target_url
            updated = True
        if should_emit_pass_event(data, ip, cooldown_sec=6):
            record_event(
                data,
                event_type="AUTH_OK",
                ip=ip,
                route="/auth",
                status_code=200,
                detail=f"Trusted LAN -> {target_url}",
                location="📍 Local Network",
                session_id=session_id if (session_id and session_id in data['active_sessions']) else None
            )
            updated = True
        if updated:
            save_data(data)
        return "OK", 200

    if ip in data['banned_ips']:
        record_event(
            data,
            event_type="REJECT",
            ip=ip,
            route="/auth",
            status_code=403,
            detail=f"Banned IP blocked -> {target_url}"
        )
        save_data(data)
        return "Banned", 403

    session_id = request.cookies.get('dws_auth')
    if ip in data['allowed_ips'] or (session_id and session_id in data['active_sessions']):
        if session_id and session_id in data['active_sessions']:
            data['active_sessions'][session_id]['last_seen'] = datetime.now().strftime(TIME_FMT)
            data['active_sessions'][session_id]['last_uri'] = target_url
        if should_emit_pass_event(data, ip, cooldown_sec=4):
            record_event(
                data,
                event_type="AUTH_OK",
                ip=ip,
                route="/auth",
                status_code=200,
                detail=f"Authorized -> {target_url}",
                session_id=session_id
            )
        save_data(data)
        return "OK", 200

    loc_str = "📍 " + get_ip_location(ip, data)
    if ip not in data['attempts']:
        data['attempts'][ip] = {
            "time": datetime.now().strftime(TIME_FMT),
            "count": 1,
            "location": loc_str
        }
    else:
        data['attempts'][ip]['count'] += 1
        data['attempts'][ip]['time'] = datetime.now().strftime(TIME_FMT)

    record_event(
        data,
        event_type="REJECT",
        ip=ip,
        route="/auth",
        status_code=401,
        detail=f"Stopped by Gatekeeper -> {target_url}",
        location=loc_str
    )
    save_data(data)
    return "Unauthorized", 401


@app.route('/login', methods=['GET', 'POST'])
def login():
    redirect_url = request.args.get('redirect', '')
    ip = get_client_ip()
    data = load_data()
    user_agent = request.headers.get('User-Agent', 'Unknown Browser')
    short_ua = user_agent[:40] + "..." if len(user_agent) > 40 else user_agent

    session_id = request.cookies.get('dws_auth')
    invalid_cookie = bool(session_id and session_id not in data['active_sessions'])

    if request.method == 'POST':
        password = request.form.get('password')
        if password == USER_PASSWORD:
            new_session_id = str(uuid.uuid4())
            lat = request.form.get('lat')
            lon = request.form.get('lon')

            if lat and lon and lat.strip() and lon.strip():
                location_str = "🎯 " + get_gps_address(lat, lon)
            else:
                location_str = "📍 " + get_ip_location(ip, data)

            now_str = datetime.now().strftime(TIME_FMT)
            data['active_sessions'][new_session_id] = {
                "ip": ip,
                "time": now_str,
                "last_seen": now_str,
                "location": location_str,
                "device_info": short_ua
            }

            data['attempts'].pop(ip, None)
            data['pending_logins'].pop(ip, None)

            record_event(
                data,
                event_type="LOGIN_SUCCESS",
                ip=ip,
                route="/login",
                status_code=200,
                detail="Lock screen password accepted",
                location=location_str,
                user_agent=user_agent,
                session_id=new_session_id
            )
            save_data(data)

            logging.info(f"[Gatekeeper] LOGIN SUCCESS -> Issued Session ID to {ip} ({location_str})")

            resp = make_response(redirect(redirect_url if redirect_url else '/'))
            resp.set_cookie('dws_auth', new_session_id, max_age=60*60*24*365, domain='.teamexist.com', samesite='None', secure=True)
            return resp
        else:
            loc_str = "📍 " + get_ip_location(ip, data)
            if ip not in data['attempts']:
                data['attempts'][ip] = {"time": datetime.now().strftime(TIME_FMT), "count": 1, "location": loc_str}
            else:
                data['attempts'][ip]['count'] += 1
                data['attempts'][ip]['time'] = datetime.now().strftime(TIME_FMT)

            data['pending_logins'].pop(ip, None)
            record_event(
                data,
                event_type="LOGIN_FAIL",
                ip=ip,
                route="/login",
                status_code=401,
                detail="Wrong password on lock screen",
                location=loc_str,
                user_agent=user_agent
            )
            save_data(data)
            logging.warning(f"[Gatekeeper] LOGIN FAILED -> Bad password from {ip}")

    else:
        loc_str = "📍 " + get_ip_location(ip, data)
        data['pending_logins'][ip] = {
            "ip": ip,
            "time": datetime.now().strftime(TIME_FMT),
            "location": loc_str,
            "device_info": short_ua,
            "redirect_url": redirect_url
        }
        record_event(
            data,
            event_type="LOCK_WAIT",
            ip=ip,
            route="/login",
            status_code=200,
            detail=f"Waiting at lock screen ({redirect_url or 'direct'})",
            location=loc_str,
            user_agent=user_agent
        )
        save_data(data)

    resp = make_response(render_template('login.html', redirect_url=redirect_url))

    if invalid_cookie:
        resp.set_cookie('dws_auth', '', expires=0, domain='.teamexist.com', samesite='None', secure=True)
        logging.info(f"[Gatekeeper] Deleted revoked cookie from browser at IP: {ip}")

    return resp


def check_token(token):
    print(f"[Gatekeeper] 3. Checking token string: {token}", flush=True)

    if not token:
        print("[Gatekeeper] -> Result: FAILED. No token was provided by the browser.", flush=True)
        return False

    try:
        with open(DATA_FILE, "r") as file:
            log_data = json.load(file)

        active_sessions = log_data.get("active_sessions", {})

        if token in active_sessions:
            session_info = active_sessions[token]
            matched_ip = session_info.get('ip', 'Unknown IP')
            print(f"[Gatekeeper] -> Result: SUCCESS. Token matched active session for IP: {matched_ip}", flush=True)
            return True
        else:
            print("[Gatekeeper] -> Result: FAILED. Token not found in active_sessions dictionary.", flush=True)

    except FileNotFoundError:
        print(f"[Gatekeeper] -> Error: Could not find {DATA_FILE}", flush=True)
    except json.JSONDecodeError:
        print(f"[Gatekeeper] -> Error: {DATA_FILE} contains invalid JSON", flush=True)

    return False


@app.route('/api/verify', methods=['POST', 'OPTIONS'])
def verify_access():
    print("\n[Gatekeeper] 1. --- New Authorization Request ---", flush=True)

    origin = request.headers.get('Origin')

    if request.method == 'OPTIONS':
        response = make_response()
        if origin in ALLOWED_ORIGINS:
            response.headers.add("Access-Control-Allow-Origin", origin)
            response.headers.add("Access-Control-Allow-Headers", "Content-Type")
            response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
            response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

    client_ip = get_client_ip()
    print(f"[Gatekeeper] 2. Request from IP: {client_ip} | Origin: {origin}", flush=True)

    session_token = request.cookies.get('dws_auth')
    has_cookie = session_token is not None
    is_valid = check_token(session_token)
    data = load_data()

    if is_valid:
        print("[Gatekeeper] 4. Access GRANTED.", flush=True)
        if session_token in data.get('active_sessions', {}):
            data['active_sessions'][session_token]['last_seen'] = datetime.now().strftime(TIME_FMT)
        record_event(
            data,
            event_type="VERIFY_OK",
            ip=client_ip,
            route="/api/verify",
            status_code=200,
            detail=f"API Verify OK ({origin or 'direct'})",
            origin=origin,
            session_id=session_token
        )
        save_data(data)

        response = jsonify({
            "authorized": True,
            "dashboard_url": "https://cloud.teamexist.com",
            "debug": {
                "cookie_received": has_cookie,
                "origin_seen": origin,
                "status": "Valid dws_auth token!"
            }
        })
    else:
        reason = "Cookie 'dws_auth' was received, but check_token() returned False." if has_cookie else "No 'dws_auth' cookie was sent by the browser."
        print(f"[Gatekeeper] 4. Access DENIED. ({reason})", flush=True)
        record_event(
            data,
            event_type="VERIFY_FAIL",
            ip=client_ip,
            route="/api/verify",
            status_code=401,
            detail=reason,
            origin=origin
        )
        save_data(data)

        response = jsonify({
            "authorized": False,
            "debug": {
                "cookie_received": has_cookie,
                "origin_seen": origin,
                "reason": reason
            }
        })

    if origin in ALLOWED_ORIGINS:
        response.headers.add("Access-Control-Allow-Origin", origin)
        response.headers.add("Access-Control-Allow-Credentials", "true")

    return response


# --- API AUTHENTICATION ROUTES ---

@app.route('/api/login', methods=['POST', 'OPTIONS'])
def api_login():
    origin = request.headers.get('Origin')

    if request.method == 'OPTIONS':
        response = make_response()
        if origin in ALLOWED_ORIGINS:
            response.headers.add("Access-Control-Allow-Origin", origin)
            response.headers.add("Access-Control-Allow-Headers", "Content-Type")
            response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
            response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

    req_data = request.get_json(silent=True) or {}
    password = req_data.get('password')
    ip = get_client_ip()
    data = load_data()
    user_agent = request.headers.get('User-Agent', 'Unknown Browser')

    if password == USER_PASSWORD:
        new_session_id = str(uuid.uuid4())
        lat = req_data.get('lat')
        lon = req_data.get('lon')

        if lat and lon and str(lat).strip() and str(lon).strip():
            location_str = "🎯 " + get_gps_address(str(lat), str(lon))
        else:
            location_str = "📍 " + get_ip_location(ip, data)

        now_str = datetime.now().strftime(TIME_FMT)
        data['active_sessions'][new_session_id] = {
            "ip": ip,
            "time": now_str,
            "last_seen": now_str,
            "location": location_str,
            "device_info": user_agent[:40] + "..." if len(user_agent) > 40 else user_agent
        }

        data['attempts'].pop(ip, None)
        data['pending_logins'].pop(ip, None)

        record_event(
            data,
            event_type="LOGIN_SUCCESS",
            ip=ip,
            route="/api/login",
            status_code=200,
            detail=f"API Login Accepted ({origin or 'direct'})",
            location=location_str,
            user_agent=user_agent,
            origin=origin,
            session_id=new_session_id
        )
        save_data(data)

        logging.info(f"[Gatekeeper] API LOGIN SUCCESS -> Issued Session ID to {ip}")

        response = jsonify({
            "status": "success",
            "message": "Authentication successful",
            "token": new_session_id
        })
        response.set_cookie('dws_auth', new_session_id, max_age=60*60*24*365, domain='.teamexist.com', samesite='None', secure=True)

    else:
        loc_str = "📍 " + get_ip_location(ip, data)
        if ip not in data['attempts']:
            data['attempts'][ip] = {"time": datetime.now().strftime(TIME_FMT), "count": 1, "location": loc_str}
        else:
            data['attempts'][ip]['count'] += 1
            data['attempts'][ip]['time'] = datetime.now().strftime(TIME_FMT)

        data['pending_logins'].pop(ip, None)
        record_event(
            data,
            event_type="LOGIN_FAIL",
            ip=ip,
            route="/api/login",
            status_code=401,
            detail=f"API Login Failed: Bad password ({origin or 'direct'})",
            location=loc_str,
            user_agent=user_agent,
            origin=origin
        )
        save_data(data)

        logging.warning(f"[Gatekeeper] API LOGIN FAILED -> Bad password from {ip}")
        response = jsonify({"status": "error", "message": "Invalid password"})
        response.status_code = 401

    if origin in ALLOWED_ORIGINS:
        response.headers.add("Access-Control-Allow-Origin", origin)
        response.headers.add("Access-Control-Allow-Credentials", "true")

    return response


@app.route('/api/status', methods=['GET', 'OPTIONS'])
def api_status():
    origin = request.headers.get('Origin')

    if request.method == 'OPTIONS':
        response = make_response()
        if origin in ALLOWED_ORIGINS:
            response.headers.add("Access-Control-Allow-Origin", origin)
            response.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
            response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

    ip = get_client_ip()
    session_token = request.cookies.get('dws_auth')
    is_valid = check_token(session_token)
    data = load_data()

    if is_valid:
        if session_token in data.get('active_sessions', {}):
            data['active_sessions'][session_token]['last_seen'] = datetime.now().strftime(TIME_FMT)
        if should_emit_pass_event(data, ip, cooldown_sec=4):
            record_event(
                data,
                event_type="VERIFY_OK",
                ip=ip,
                route="/api/status",
                status_code=200,
                detail=f"Status Check: Logged In ({origin or 'direct'})",
                origin=origin,
                session_id=session_token
            )
        save_data(data)
        
    else:
        record_event(
            data,
            event_type="VERIFY_FAIL",
            ip=ip,
            route="/api/status",
            status_code=401,
            detail=f"Status Check: Not Logged In ({origin or 'direct'})",
            origin=origin
        )
        save_data(data)

    response = jsonify({"logged_in": is_valid})

    if origin in ALLOWED_ORIGINS:
        response.headers.add("Access-Control-Allow-Origin", origin)
        response.headers.add("Access-Control-Allow-Credentials", "true")

    return response


@app.route('/api/logout', methods=['POST', 'OPTIONS'])
def api_logout():
    origin = request.headers.get('Origin')

    if request.method == 'OPTIONS':
        response = make_response()
        if origin in ALLOWED_ORIGINS:
            response.headers.add("Access-Control-Allow-Origin", origin)
            response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
            response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

    ip = get_client_ip()
    session_token = request.cookies.get('dws_auth')
    data = load_data()

    if session_token and session_token in data['active_sessions']:
        sess = data['active_sessions'].pop(session_token, {})
        record_event(
            data,
            event_type="LOGOUT",
            ip=sess.get('ip', ip),
            route="/api/logout",
            status_code=200,
            detail="User logged out -> Session closed",
            location=sess.get('location'),
            origin=origin,
            session_id=session_token
        )
        save_data(data)
        logging.info(f"[Gatekeeper] API LOGOUT -> Revoked Session ID: {session_token}")

    response = jsonify({"status": "success", "message": "Logged out successfully"})
    response.set_cookie('dws_auth', '', expires=0, domain='.teamexist.com', samesite='None', secure=True)

    if origin in ALLOWED_ORIGINS:
        response.headers.add("Access-Control-Allow-Origin", origin)
        response.headers.add("Access-Control-Allow-Credentials", "true")

    return response


@app.route('/admin', methods=['GET', 'POST'])
def admin():
    if request.method == 'POST':
        if request.form.get('password') == ADMIN_PASSWORD:
            resp = make_response(redirect(url_for('admin')))
            resp.set_cookie('dws_admin', 'granted', max_age=60*60*24, domain='.teamexist.com', samesite='None', secure=True)
            return resp

    if request.cookies.get('dws_admin') != 'granted':
        return render_template('login.html', is_admin=True)

    return render_template('admin.html', data=load_data())


@app.route('/api/action', methods=['POST'])
def admin_action():
    if request.cookies.get('dws_admin') != 'granted':
        return jsonify({"error": "Unauthorized"}), 401

    action = request.json.get('action')
    target_ip = request.json.get('ip')
    session_id = request.json.get('session_id')
    name = request.json.get('name', 'Manually Added')

    data = load_data()

    if action == 'revoke_session' and session_id in data['active_sessions']:
        sess = data['active_sessions'].pop(session_id)
        record_event(
            data,
            event_type="REVOKE",
            ip=sess.get('ip', 'Unknown'),
            route="/api/action",
            status_code=200,
            detail=f"Admin revoked session {session_id[:8]}",
            location=sess.get('location'),
            session_id=session_id
        )
        logging.info(f"[Gatekeeper] Revoked Active Session: {session_id}")

    elif action == 'allow':
        data['allowed_ips'][target_ip] = {"name": name, "time": datetime.now().strftime(TIME_FMT)}
        data['attempts'].pop(target_ip, None)
        data['pending_logins'].pop(target_ip, None)
        record_event(
            data,
            event_type="ADMIN_ALLOW",
            ip=target_ip,
            route="/api/action",
            status_code=200,
            detail=f"Admin whitelisted IP ({name})"
        )

    elif action == 'revoke':
        if target_ip in data['allowed_ips']:
            del data['allowed_ips'][target_ip]
            record_event(
                data,
                event_type="REVOKE",
                ip=target_ip,
                route="/api/action",
                status_code=200,
                detail="Admin removed IP from whitelist"
            )

    elif action == 'ban':
        data['banned_ips'][target_ip] = {"time": datetime.now().strftime(TIME_FMT)}
        data['allowed_ips'].pop(target_ip, None)
        data['attempts'].pop(target_ip, None)
        data['pending_logins'].pop(target_ip, None)
        record_event(
            data,
            event_type="ADMIN_BAN",
            ip=target_ip,
            route="/api/action",
            status_code=403,
            detail="Admin banned IP address"
        )

    save_data(data)
    return jsonify({"status": "success"})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="DWS Gatekeeper Auth Server")
    parser.add_argument('--prune', action='store_true', help="Prune records older than retention window and exit")
    args = parser.parse_args()

    # Clean up any records older than DATA_RETENTION_DAYS immediately on launch
    prune_database_file()

    if args.prune:
        sys.exit(0)

    logging.info(f"[Gatekeeper] Gatekeeper Auth Module is ONLINE on port 5050 ({DATA_RETENTION_DAYS}d log retention).")
    app.run(host='0.0.0.0', port=5050)
