#!/usr/bin/env python3
"""Local data server for the OBS stream overlay.

Serves overlay.html and a single /data.json that merges:
  - USGS 11120000 (Atascadero Creek nr Goleta) gage height + discharge
  - Ecowitt weather station sensors read from Home Assistant

Keeps the HA token out of the browser source and sidesteps CORS.
Stdlib only, no dependencies.

  Put HA_TOKEN in .env next to this file, then: python3 server.py
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_dotenv(path):
  """Minimal .env loader. Real environment variables win over the file."""
  try:
    lines = path.read_text().splitlines()
  except FileNotFoundError:
    return
  for line in lines:
    line = line.strip()
    if not line or line.startswith('#') or '=' not in line:
      continue
    key, _, val = line.partition('=')
    val = val.strip().strip('"').strip("'")
    if val:
      os.environ.setdefault(key.strip(), val)


load_dotenv(ROOT / '.env')
PORT = int(os.environ.get('PORT', '8765'))
HA_URL = os.environ.get('HA_URL', 'http://homeassistant.local:8123').rstrip('/')
HA_TOKEN = os.environ.get('HA_TOKEN', '')
USGS_SITE = os.environ.get('USGS_SITE', '11120000')

# Gauge readings are 5 min apart, so asking USGS more often than that gains nothing.
# The overlay countdown follows the 60s weather cycle.
USGS_TTL = 300
HA_TTL = 60

# Overlay key -> HA friendly_name. Matched by name so you don't need entity IDs.
WEATHER_SENSORS = {
  'temp': 'Ecowitt Weather Station Outdoor Temperature',
  'humidity': 'Ecowitt Weather Station Humidity',
  'rain_rate': 'Ecowitt Weather Station Rain Rate Piezo',
  'rain_hour': 'Ecowitt Weather Station Hourly Rain Piezo',
  'rain_event': 'Ecowitt Weather Station Event Rain Piezo',
  'rain_day': 'Ecowitt Weather Station Daily Rain Piezo',
  'rain_24h': 'Ecowitt Weather Station 24h Rain Piezo',
  'wind': 'Ecowitt Weather Station Wind Speed',
  'gust': 'Ecowitt Weather Station Wind Gust',
  'wind_dir': 'Ecowitt Weather Station Wind Direction',
  'pressure': 'Ecowitt Weather Station Relative Pressure',
  'gust_max': 'Ecowitt Weather Station Max Daily Wind Gust',
}

USGS_NO_DATA = -999999.0
STATION_PREFIX = 'Ecowitt Weather Station'
# HA sensor for the streaming camera's day/night state (Reolink integration).
CAMERA_DAY_NIGHT = os.environ.get('CAMERA_DAY_NIGHT', 'Creek Camera Day night state')
CAMERA_ENTITY = os.environ.get('CAMERA_ENTITY', 'camera.creek_camera')

_cache = {}
_lock = threading.Lock()
CACHE_FILE = ROOT / '.cache' / 'last_good.json'


def load_saved_cache():
  """Restore the last good readings so a restart during an outage still has data.
  They keep their original fetch time, so they refetch right away and show as stale."""
  try:
    saved = json.loads(CACHE_FILE.read_text())
  except FileNotFoundError:
    return
  except (OSError, ValueError) as e:
    log(f'ignoring unreadable {CACHE_FILE.name}: {e}')
    return
  with _lock:
    _cache.update(saved)
  log('restored last good data for: ' + ', '.join(saved))


def save_cache():
  with _lock:
    snapshot = json.dumps(_cache)
  try:
    CACHE_FILE.parent.mkdir(exist_ok=True)
    tmp = CACHE_FILE.with_suffix('.tmp')
    tmp.write_text(snapshot)
    tmp.replace(CACHE_FILE)
  except OSError as e:
    log(f'could not save {CACHE_FILE.name}: {e}')


def log(*args):
  print(time.strftime('%H:%M:%S'), *args, file=sys.stderr, flush=True)


def fetch_json(url, headers=None, timeout=15):
  req = urllib.request.Request(url, headers={'User-Agent': 'stream-gauge-overlay/1.0', **(headers or {})})
  with urllib.request.urlopen(req, timeout=timeout) as resp:
    return json.load(resp)


def cached(key, ttl, fn):
  """Return (data, fetched_at, next_at). On failure, serve the last good copy marked stale."""
  now = time.time()
  with _lock:
    hit = _cache.get(key)
  if hit and now - hit['at'] < ttl:
    return hit['data'], hit['at'], hit['at'] + ttl
  try:
    data = fn()
    with _lock:
      _cache[key] = {'at': now, 'data': data}
    save_cache()
    return data, now, now + ttl
  except Exception as e:
    log(f'{key} fetch failed: {e}')
    retry = now + min(ttl, 30)
    if hit:
      return {**hit['data'], 'stale': True, 'error': str(e)}, hit['at'], retry
    return {'error': str(e)}, None, retry


def parse_series(ts):
  points = []
  for v in ts['values'][0]['value']:
    try:
      val = float(v['value'])
    except (TypeError, ValueError):
      continue
    if val == USGS_NO_DATA:
      continue
    points.append({'t': v['dateTime'], 'v': val})
  return points


def load_usgs_ogc():
  """USGS Water Data OGC API: newer, faster, and posts readings sooner than the legacy service."""
  url = (
    'https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items'
    f'?monitoring_location_id=USGS-{USGS_SITE}&parameter_code=00065,00060&time=P1D&f=json&limit=2000'
  )
  raw = fetch_json(url, timeout=20)
  out = {'site': USGS_SITE, 'source': 'ogc', 'stage': [], 'flow': []}
  for f in raw.get('features', []):
    p = f.get('properties', {})
    key = {'00065': 'stage', '00060': 'flow'}.get(p.get('parameter_code'))
    if not key or p.get('value') is None:
      continue
    try:
      val = float(p['value'])
    except (TypeError, ValueError):
      continue
    if val == USGS_NO_DATA:
      continue
    out[key].append({'t': p['time'], 'v': val})
  if not out['stage']:
    raise RuntimeError('OGC API returned no gauge height readings')
  for key in ('stage', 'flow'):
    out[key].sort(key=lambda r: r['t'])
  return out


def load_usgs_legacy():
  url = (
    'https://waterservices.usgs.gov/nwis/iv/'
    f'?sites={USGS_SITE}&parameterCd=00065,00060&period=PT24H&format=json'
  )
  raw = fetch_json(url, timeout=20)
  out = {'site': USGS_SITE, 'source': 'legacy', 'stage': [], 'flow': []}
  for ts in raw['value']['timeSeries']:
    code = ts['variable']['variableCode'][0]['value']
    key = 'stage' if code == '00065' else 'flow' if code == '00060' else None
    if key:
      out[key] = parse_series(ts)
  return out


def load_usgs():
  try:
    return load_usgs_ogc()
  except Exception as e:
    log(f'USGS OGC API failed ({e}), trying legacy service')
    return load_usgs_legacy()


def load_weather():
  if not HA_TOKEN:
    raise RuntimeError('HA_TOKEN not set')
  states = fetch_json(f'{HA_URL}/api/states', headers={'Authorization': f'Bearer {HA_TOKEN}'})
  by_name = {s['attributes'].get('friendly_name', ''): s for s in states}
  out = {}
  for key, name in WEATHER_SENSORS.items():
    s = by_name.get(name)
    if not s:
      out[key] = None
      continue
    try:
      val = float(s['state'])
    except (TypeError, ValueError):
      val = None
    out[key] = {'v': val, 'unit': s['attributes'].get('unit_of_measurement', ''), 't': s.get('last_updated')}
  # When the station last reported anything. HA bumps last_reported on every update,
  # even when the value is unchanged, so this catches a station that went quiet.
  reported = [
    s.get('last_reported') or s.get('last_updated')
    for name, s in by_name.items() if name.startswith(STATION_PREFIX)
  ]
  out['reported'] = max((r for r in reported if r), default=None)

  # Camera day/night state: the overlay goes dark whenever the camera is in night vision.
  # led_day means the spotlight is on at night, so it still counts as night.
  cam = by_name.get(CAMERA_DAY_NIGHT)
  if cam and cam['state'] in ('day', 'night', 'led_day'):
    out['camera'] = 'day' if cam['state'] == 'day' else 'night'

  missing = [name for k, name in WEATHER_SENSORS.items() if out.get(k) is None]
  if missing:
    log('HA sensors not found or non-numeric:', ', '.join(missing))

  # 24h history for the graphed sensors. A failure here keeps the live numbers.
  out['history'] = {}
  for key, how in HISTORY_SENSORS.items():
    s = by_name.get(WEATHER_SENSORS[key])
    if not s:
      continue
    try:
      out['history'][key] = load_history(s['entity_id'], how)
    except Exception as e:
      log(f'history for {key} failed: {e}')

  # Today's low and high, since local midnight.
  t = by_name.get(WEATHER_SENSORS['temp'])
  if t:
    try:
      vals = [v for _, v in fetch_history_rows(t['entity_id'], local_midnight())]
      if out['temp'] and out['temp']['v'] is not None:
        vals.append(out['temp']['v'])
      if vals:
        out['temp_low'], out['temp_high'] = min(vals), max(vals)
    except Exception as e:
      log(f'temperature range failed: {e}')
  return out


def local_midnight():
  now = time.localtime()
  return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))


# Graphed sensors and how to squash each 10-min bucket: peak rate, latest total.
HISTORY_SENSORS = {'rain_rate': 'max', 'rain_event': 'last'}
BUCKET_SECS = 600


def fetch_history_rows(entity_id, since):
  """[(epoch, value)] for one HA entity since an epoch time, numeric states only."""
  start = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(since))
  url = (
    f'{HA_URL}/api/history/period/{start}'
    f'?filter_entity_id={entity_id}&minimal_response&no_attributes'
  )
  raw = fetch_json(url, headers={'Authorization': f'Bearer {HA_TOKEN}'}, timeout=20)
  out = []
  for r in raw[0] if raw else []:
    try:
      v = float(r['state'])
    except (TypeError, ValueError, KeyError):
      continue
    ts = r.get('last_changed') or r.get('last_updated')
    if ts:
      out.append((datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp(), v))
  return out


def load_history(entity_id, how):
  buckets = {}
  for epoch, v in fetch_history_rows(entity_id, time.time() - 86400):
    b = int(epoch // BUCKET_SECS) * BUCKET_SECS
    if how == 'max':
      buckets[b] = max(buckets.get(b, v), v)
    else:
      buckets[b] = v
  if not buckets:
    return []
  # HA only records changes, so carry each value forward through quiet buckets.
  first = min(buckets)
  now_b = int(time.time() // BUCKET_SECS) * BUCKET_SECS
  out, last = [], None
  for b in range(first, now_b + 1, BUCKET_SECS):
    last = buckets.get(b, last)
    out.append({'t': b * 1000, 'v': last})
  return out


STATIC = {
  '/': ('overlay.html', 'text/html; charset=utf-8'),
  '/overlay.html': ('overlay.html', 'text/html; charset=utf-8'),
  '/preview': ('preview.html', 'text/html; charset=utf-8'),
  '/preview.html': ('preview.html', 'text/html; charset=utf-8'),
  '/sun.js': ('sun.js', 'text/javascript; charset=utf-8'),
}


class Handler(BaseHTTPRequestHandler):
  def _send(self, code, body, ctype):
    self.send_response(code)
    self.send_header('Content-Type', ctype)
    self.send_header('Cache-Control', 'no-store')
    self.send_header('Access-Control-Allow-Origin', '*')
    self.end_headers()
    self.wfile.write(body)

  def do_GET(self):
    path = self.path.split('?')[0]
    if path in STATIC:
      name, ctype = STATIC[path]
      try:
        self._send(200, (ROOT / name).read_bytes(), ctype)
      except OSError as e:
        self._send(500, str(e).encode(), 'text/plain')
    elif path == '/snapshot.jpg':
      # Current camera frame via HA, for the preview page's backdrop.
      try:
        req = urllib.request.Request(
          f'{HA_URL}/api/camera_proxy/{CAMERA_ENTITY}',
          headers={'Authorization': f'Bearer {HA_TOKEN}'},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
          self._send(200, resp.read(), resp.headers.get('Content-Type', 'image/jpeg'))
      except Exception as e:
        log(f'snapshot failed: {e}')
        self._send(502, str(e).encode(), 'text/plain')
    elif path == '/data.json':
      gauge, gauge_at, gauge_next = cached('usgs', USGS_TTL, load_usgs)
      weather, weather_at, weather_next = cached('ha', HA_TTL, load_weather)
      body = {
        'gauge': gauge,
        'weather': weather,
        'fetched': {'gauge': gauge_at, 'weather': weather_at},
        'next': {'gauge': gauge_next, 'weather': weather_next},
        'now': time.time(),
      }
      self._send(200, json.dumps(body).encode(), 'application/json')
    else:
      self._send(404, b'not found', 'text/plain')

  def log_message(self, *args):
    pass


if __name__ == '__main__':
  load_saved_cache()
  if not HA_TOKEN:
    log('warning: HA_TOKEN not set, weather panel will show no data')
  log(f'overlay: http://localhost:{PORT}/  (HA at {HA_URL}, USGS site {USGS_SITE})')
  ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
