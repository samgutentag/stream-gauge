#!/usr/bin/env python3
"""Local data server for the OBS stream overlay.

Serves overlay.html, preview.html, radar.html, sun.js, a camera snapshot, radar frames, and one /data.json
that merges:
  - USGS 11120000 (Atascadero Creek nr Goleta) gauge height
  - Ecowitt weather station sensors and the camera's day/night state from Home Assistant

Keeps the HA token out of the browser source and sidesteps CORS.
Stdlib only, no dependencies.

  Put HA_TOKEN in .env next to this file, then: python3 server.py
"""

import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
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
  'rain_rate': 'Ecowitt Weather Station Rain Rate Piezo',
  'rain_event': 'Ecowitt Weather Station Event Rain Piezo',
  'wind': 'Ecowitt Weather Station Wind Speed',
  'gust': 'Ecowitt Weather Station Wind Gust',
  'gust_max': 'Ecowitt Weather Station Max Daily Wind Gust',
}

# Graphed sensors and how to squash each 10-min bucket: peak rate, latest total.
HISTORY_SENSORS = {'rain_rate': 'max', 'rain_event': 'last'}
BUCKET_SECS = 600

USGS_NO_DATA = -999999.0
STATION_PREFIX = 'Ecowitt Weather Station'
# HA sensor for the streaming camera's day/night state (Reolink integration).
CAMERA_DAY_NIGHT = os.environ.get('CAMERA_DAY_NIGHT', 'Creek Camera Day night state')
CAMERA_ENTITY = os.environ.get('CAMERA_ENTITY', 'camera.creek_camera')

_cache = {}
_failed = {}
_lock = threading.Lock()
CACHE_FILE = ROOT / '.cache' / 'last_good.json'
# Bump when the shape of cached data changes, so an old file is ignored instead of served.
CACHE_VERSION = 2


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
  if saved.get('version') != CACHE_VERSION:
    log(f'ignoring {CACHE_FILE.name} from an older version')
    return
  with _lock:
    _cache.update(saved['entries'])
  log('restored last good data for: ' + ', '.join(saved['entries']))


def save_cache():
  with _lock:
    snapshot = json.dumps({'version': CACHE_VERSION, 'entries': _cache})
  try:
    CACHE_FILE.parent.mkdir(exist_ok=True)
    tmp = CACHE_FILE.with_suffix('.tmp')
    tmp.write_text(snapshot)
    tmp.replace(CACHE_FILE)
  except OSError as e:
    log(f'could not save {CACHE_FILE.name}: {e}')


def log(*args):
  print(time.strftime('%H:%M:%S'), *args, file=sys.stderr, flush=True)


def fetch(url, headers=None, timeout=15):
  """(body bytes, content type)."""
  req = urllib.request.Request(url, headers={'User-Agent': 'stream-gauge-overlay/1.0', **(headers or {})})
  with urllib.request.urlopen(req, timeout=timeout) as resp:
    return resp.read(), resp.headers.get('Content-Type', '')


def fetch_json(url, headers=None, timeout=15):
  return json.loads(fetch(url, headers, timeout)[0])


def ha_headers():
  return {'Authorization': f'Bearer {HA_TOKEN}'}


def point(t, value):
  """A {'t', 'v'} reading, or None for blanks and the USGS no-data marker."""
  try:
    v = float(value)
  except (TypeError, ValueError):
    return None
  return None if v == USGS_NO_DATA else {'t': t, 'v': v}


def cached(key, ttl, fn):
  """Return (data, fetched_at, next_at). On failure, serve the last good copy marked stale."""
  now = time.time()
  with _lock:
    hit = _cache.get(key)
    failed = _failed.get(key)
  if hit and now - hit['at'] < ttl:
    return hit['data'], hit['at'], hit['at'] + ttl
  # After a failure, wait before asking again. Without this every overlay poll (every 5 s)
  # retried every dead source, and an outage that times out instead of failing fast stacked
  # up minutes of blocked requests.
  if failed and now < failed['retry']:
    return failed['data'], hit and hit['at'], failed['retry']
  try:
    data = fn()
    with _lock:
      _cache[key] = {'at': now, 'data': data}
      _failed.pop(key, None)
    save_cache()
    return data, now, now + ttl
  except Exception as e:
    log(f'{key} fetch failed: {e}')
    retry = time.time() + min(ttl, 30)
    data = {**hit['data'], 'stale': True, 'error': str(e)} if hit else {'error': str(e)}
    with _lock:
      _failed[key] = {'retry': retry, 'data': data}
    return data, hit and hit['at'], retry


def load_usgs_ogc():
  """USGS Water Data OGC API: newer, faster, and posts readings sooner than the legacy service."""
  url = (
    'https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items'
    f'?monitoring_location_id=USGS-{USGS_SITE}&parameter_code=00065&time=P1D&f=json&limit=1000'
  )
  raw = fetch_json(url, timeout=20)
  props = (f.get('properties', {}) for f in raw.get('features', []))
  stage = sorted(filter(None, (point(p.get('time'), p.get('value')) for p in props)), key=lambda r: r['t'])
  if not stage:
    raise RuntimeError('OGC API returned no gauge height readings')
  return {'source': 'ogc', 'stage': stage}


def load_usgs_legacy():
  url = (
    'https://waterservices.usgs.gov/nwis/iv/'
    f'?sites={USGS_SITE}&parameterCd=00065&period=PT24H&format=json'
  )
  series = fetch_json(url, timeout=20)['value']['timeSeries']
  values = series[0]['values'][0]['value'] if series else []
  return {'source': 'legacy', 'stage': list(filter(None, (point(v['dateTime'], v['value']) for v in values)))}


def load_usgs():
  try:
    return load_usgs_ogc()
  except Exception as e:
    log(f'USGS OGC API failed ({e}), trying legacy service')
    return load_usgs_legacy()


def load_weather():
  if not HA_TOKEN:
    raise RuntimeError('HA_TOKEN not set')
  states = fetch_json(f'{HA_URL}/api/states', headers=ha_headers())
  by_name = {s['attributes'].get('friendly_name', ''): s for s in states}
  out = {}
  for key, name in WEATHER_SENSORS.items():
    p = point(None, by_name[name]['state']) if name in by_name else None
    out[key] = p and p['v']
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
      if key == 'rain_event':
        rows = fetch_history_rows(s['entity_id'], time.time() - STORM_LOOKBACK_DAYS * 86400)
        if out['rain_event'] is not None:
          rows.append((time.time(), out['rain_event']))
        rows, offset = stitch_storm(rows)
        if out['rain_event'] is not None:
          out['rain_event_station'] = out['rain_event']
          out['rain_event'] = rows[-1][1]
        out['history'][key] = load_history(s['entity_id'], how, rows)
      else:
        out['history'][key] = load_history(s['entity_id'], how)
    except Exception as e:
      log(f'history for {key} failed: {e}')

  # Today's low and high, since local midnight.
  t = by_name.get(WEATHER_SENSORS['temp'])
  if t:
    try:
      vals = [v for _, v in fetch_history_rows(t['entity_id'], local_midnight())]
      if out['temp'] is not None:
        vals.append(out['temp'])
      if vals:
        out['temp_low'], out['temp_high'] = min(vals), max(vals)
    except Exception as e:
      log(f'temperature range failed: {e}')
  return out


# The station's Event Rain is meant to reset only after 24 dry hours, but it resets after
# much shorter breaks, and on Dec 29 it dropped from 1.27 to 0 mid-downpour. The total only
# ever climbs, so any drop with rain in the 24 hours before it carries the old total forward.
STORM_LOOKBACK_DAYS = 7
STORM_DRY_SECS = 86400


def stitch_storm(rows):
  """[(epoch, value)] with mid-storm resets of the station's event total joined back up."""
  out, offset, prev, last_rise = [], 0.0, None, None
  for epoch, v in rows:
    # 24 dry hours end the storm, so nothing carries into the next one.
    if last_rise is not None and epoch - last_rise >= STORM_DRY_SECS:
      offset = 0.0
    if prev is not None:
      if v < prev:
        if last_rise is not None and epoch - last_rise < STORM_DRY_SECS:
          offset += prev
        else:
          offset = 0.0
      if v > prev:
        last_rise = epoch
    prev = v
    out.append((epoch, round(v + offset, 3)))
  return out, offset


def local_midnight():
  now = time.localtime()
  return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))


def fetch_history_rows(entity_id, since):
  """[(epoch, value)] for one HA entity since an epoch time, numeric states only."""
  start = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(since))
  # Without end_time HA returns only the first day after start.
  end = urllib.parse.quote(time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time() + 60)))
  url = (
    f'{HA_URL}/api/history/period/{start}'
    f'?filter_entity_id={entity_id}&end_time={end}&minimal_response&no_attributes'
  )
  raw = fetch_json(url, headers=ha_headers(), timeout=20)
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


def load_history(entity_id, how, rows=None):
  if rows is None:
    rows = fetch_history_rows(entity_id, time.time() - 86400)
  since = time.time() - 86400
  buckets = {}
  for epoch, v in rows:
    if epoch < since:
      continue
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


NWS_POINT = os.environ.get('NWS_POINT', '34.4247,-119.8118')
NWS_HEADERS = {'Accept': 'application/geo+json'}
# NWS updates the grid forecast a few times a day, but alerts can be issued at any time.
FORECAST_TTL = 900
ALERTS_TTL = 300
FORECAST_HOURS = 72
MM_PER_IN = 25.4
_nws_grid_url = None


def nws_grid_url():
  """The forecast grid for NWS_POINT. It only changes if NWS redraws its grid, so look it up once."""
  global _nws_grid_url
  if not _nws_grid_url:
    props = fetch_json(f'https://api.weather.gov/points/{NWS_POINT}', NWS_HEADERS, timeout=20)['properties']
    _nws_grid_url = props['forecastGridData']
  return _nws_grid_url


def iso_hours(duration):
  """Hours in an ISO 8601 duration like PT6H or P1DT12H."""
  m = re.fullmatch(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?', duration)
  if not m:
    raise ValueError(f'unexpected duration {duration!r}')
  days, hours, mins = (int(x or 0) for x in m.groups())
  return days * 24 + hours + mins / 60


def nws_intervals(layer):
  """[(start, end, value)] in epoch seconds from an NWS grid layer."""
  out = []
  for v in layer.get('values', []):
    start, _, dur = v['validTime'].partition('/')
    t0 = epoch(start)
    out.append((t0, t0 + iso_hours(dur) * 3600, v['value']))
  return out


def load_forecast():
  """Expected rain in the NWS blocks (usually 6 hours) over the next FORECAST_HOURS."""
  grid = fetch_json(nws_grid_url(), NWS_HEADERS, timeout=30)['properties']
  pops = nws_intervals(grid.get('probabilityOfPrecipitation', {}))
  now = time.time()
  rain = []
  for t0, t1, mm in nws_intervals(grid.get('quantitativePrecipitation', {})):
    if t1 <= now or t0 >= now + FORECAST_HOURS * 3600 or mm is None:
      continue
    pop = max((p for s, e, p in pops if s < t1 and e > t0 and p is not None), default=None)
    rain.append({'t': t0 * 1000, 'hours': (t1 - t0) / 3600, 'in': round(mm / MM_PER_IN, 3), 'pop': pop})
  if not rain:
    raise RuntimeError('NWS grid has no rain amounts for the next few days')
  return {'updated': grid.get('updateTime'), 'rain': rain}


# NWS only forecasts rain amounts in 6-hour blocks, too coarse for "is it about to rain".
# Open-Meteo's 15-minute precipitation (HRRR-based for the US, no key) fills in the next 2 hours.
NOWCAST_TTL = 600
NOWCAST_SLOTS = 8


def load_nowcast():
  """Expected rain in each 15-minute slot over the next 2 hours, starting with the current one."""
  lat, lon = NWS_POINT.split(',')
  raw = fetch_json('https://api.open-meteo.com/v1/forecast?latitude=' + lat + '&longitude=' + lon
                   + '&minutely_15=precipitation&forecast_minutely_15=16&precipitation_unit=inch'
                   + '&timeformat=unixtime&timezone=GMT', timeout=20)['minutely_15']
  now = time.time()
  # Open-Meteo stamps each value with the END of its 15 minutes, so 6:15 is 6:00 to 6:15.
  # 't' here is the slot's start. Extra slots let the overlay keep 2 hours as the cache ages.
  soon = [{'t': (t - 900) * 1000, 'in': round(v, 3)} for t, v in zip(raw['time'], raw['precipitation'])
          if v is not None and t > now][:NOWCAST_SLOTS + 4]
  if not soon:
    raise RuntimeError('Open-Meteo has no 15-minute rain for the next 2 hours')
  return {'soon': soon}


def load_alerts():
  """Active NWS flood alerts for NWS_POINT (Flood Watch, Flash Flood Warning and so on)."""
  raw = fetch_json(f'https://api.weather.gov/alerts/active?point={NWS_POINT}', NWS_HEADERS, timeout=20)
  alerts = []
  for f in raw.get('features', []):
    p = f.get('properties', {})
    if 'Flood' in p.get('event', ''):
      alerts.append({'event': p['event'], 'ends': p.get('ends') or p.get('expires'), 'severity': p.get('severity')})
  return {'alerts': alerts}


# Radar: NWS MRMS base reflectivity from NOAA's public map service, no key. New frames about
# every 2 minutes. The base map is USGS National Map, also public domain. Both in Web Mercator.
RADAR_WMS = 'https://opengeo.ncep.noaa.gov/geoserver/conus/conus_bref_qcd/ows'
RADAR_LAYER = 'conus_bref_qcd'
BASEMAP_URL = 'https://basemap.nationalmap.gov/arcgis/rest/services/{}/MapServer/export'
BASEMAPS = ('USGSHydroCached', 'USGSShadedReliefOnly')
RADAR_TTL = 120
RADAR_MINUTES = 60
RADAR_STEP_MIN = 6
RADAR_WIDTH_KM = float(os.environ.get('RADAR_WIDTH_KM', '260'))
RADAR_SIZE = (1920, 1080)
# Where home sits on the page, as fractions from the top left. Upper right, because storms
# here come in from the west and southwest, and just below the overlay's top bar.
RADAR_HOME = (0.75, 0.36)
RADAR_DIR = ROOT / '.cache' / 'radar'
_radar_frames = {}
EARTH_R = 6378137


def radar_bbox():
  """Web Mercator bounds (x0, y0, x1, y1) that put NWS_POINT at RADAR_HOME."""
  lat, lon = (float(v) for v in NWS_POINT.split(','))
  x = math.radians(lon) * EARTH_R
  y = math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * EARTH_R
  w = RADAR_WIDTH_KM * 1000
  h = w * RADAR_SIZE[1] / RADAR_SIZE[0]
  x0 = x - w * RADAR_HOME[0]
  y1 = y + h * RADAR_HOME[1]
  return (x0, y1 - h, x0 + w, y1)


def bbox_param():
  return ','.join('%.0f' % v for v in radar_bbox())


def load_radar_times():
  """The newest radar frame and one every RADAR_STEP_MIN before it, back RADAR_MINUTES."""
  body, _ = fetch(f'{RADAR_WMS}?service=WMS&version=1.3.0&request=GetCapabilities')
  m = re.search(r'<Dimension name="time"[^>]*>([^<]+)</Dimension>', body.decode())
  if not m:
    raise ValueError('no time list in radar capabilities')
  times = sorted(epoch(t.strip()) for t in m.group(1).split(',') if t.strip())
  picked = []
  for t in reversed(times):
    if t < times[-1] - RADAR_MINUTES * 60:
      break
    if not picked or picked[-1] - t >= RADAR_STEP_MIN * 60 - 30:
      picked.append(t)
  iso = [datetime.utcfromtimestamp(t).strftime('%Y-%m-%dT%H:%M:%S.000Z') for t in reversed(picked)]
  return {'times': iso}


def radar_frame(t):
  """PNG bytes for one radar time. Frames never change, so keep the recent ones in memory."""
  if t in _radar_frames:
    return _radar_frames[t]
  w, h = RADAR_SIZE
  body, ctype = fetch(f'{RADAR_WMS}?service=WMS&version=1.3.0&request=GetMap&layers={RADAR_LAYER}'
                      f'&styles=&crs=EPSG:3857&bbox={bbox_param()}&width={w}&height={h}'
                      f'&format=image/png&transparent=true&time={t}', timeout=30)
  if not ctype.startswith('image/'):
    raise ValueError(f'radar returned {ctype}: {body[:200]!r}')
  with _lock:
    _radar_frames[t] = body
    for old in sorted(_radar_frames)[:-40]:
      del _radar_frames[old]
  return body


def basemap(name):
  """PNG bytes for a base map layer, fetched once per map area and kept on disk."""
  key = hashlib.sha1(f'{name}{bbox_param()}{RADAR_SIZE}'.encode()).hexdigest()[:10]
  path = RADAR_DIR / f'{name}-{key}.png'
  if path.exists():
    return path.read_bytes()
  w, h = RADAR_SIZE
  body, ctype = fetch(BASEMAP_URL.format(name) + f'?bbox={bbox_param()}&bboxSR=3857&imageSR=3857'
                      f'&size={w},{h}&format=png&f=image', timeout=60)
  if not ctype.startswith('image/'):
    raise ValueError(f'base map returned {ctype}')
  RADAR_DIR.mkdir(parents=True, exist_ok=True)
  path.write_bytes(body)
  return body


LOG_DIR = ROOT / '.cache' / 'log'
LOG_SECS = 60
LOG_FIELDS = (*WEATHER_SENSORS, 'rain_event_station', 'temp_low', 'temp_high', 'camera', 'reported')


def epoch(iso):
  return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()


def last_logged_gauge():
  """Epoch of the newest gauge reading in the newest log file, so a restart doesn't repeat any."""
  files = sorted(LOG_DIR.glob('*.jsonl'))
  newest = 0.0
  if not files:
    return newest
  try:
    lines = files[-1].read_text().splitlines()
  except OSError as e:
    log(f'could not read {files[-1].name}: {e}')
    return newest
  for line in lines:
    try:
      for p in json.loads(line).get('gauge', []):
        newest = max(newest, epoch(p['t']))
    except (ValueError, KeyError, TypeError):
      continue
  return newest


def log_record(gauge, weather, fetched, since, forecast=None):
  """One log line: the weather now, plus only the gauge readings newer than `since`,
  plus the NWS forecast and flood alerts when they changed since the last line."""
  stage = gauge.get('stage') or []
  new = [p for p in stage if epoch(p['t']) > since]
  rec = {
    't': round(time.time()),
    'gauge': new,
    'weather': {k: weather[k] for k in LOG_FIELDS if k in weather},
    'fetched': fetched,
  }
  if forecast:
    rec['forecast'] = forecast
  for name, part in (('gauge', gauge), ('weather', weather)):
    if part.get('stale') or 'error' in part:
      rec.setdefault('problems', {})[name] = part.get('error', 'stale')
  return rec, max((epoch(p['t']) for p in new), default=since)


def run_logger():
  """Once a minute, append the current readings to .cache/log/YYYY-MM-DD.jsonl (local date).
  Runs whether or not OBS is polling, so a storm is recorded even with the stream off."""
  since = last_logged_gauge()
  last_fc = None
  while True:
    try:
      gauge, gauge_at, _ = cached('usgs', USGS_TTL, load_usgs)
      weather, weather_at, _ = cached('ha', HA_TTL, load_weather)
      fc, _, _ = cached('nws', FORECAST_TTL, load_forecast)
      alerts, _, _ = cached('nws_alerts', ALERTS_TTL, load_alerts)
      # Log the forecast only when NWS issues a new one or the alerts change, not every minute.
      fc_now = {'updated': fc.get('updated'), 'rain': fc.get('rain', []), 'alerts': alerts.get('alerts', [])}
      changed = fc_now != last_fc and (fc_now['updated'] or fc_now['alerts'])
      rec, since = log_record(gauge, weather, {'gauge': gauge_at, 'weather': weather_at}, since,
                              fc_now if changed else None)
      if changed:
        last_fc = fc_now
      LOG_DIR.mkdir(parents=True, exist_ok=True)
      with open(LOG_DIR / f'{time.strftime("%Y-%m-%d")}.jsonl', 'a') as f:
        f.write(json.dumps(rec, separators=(',', ':')) + '\n')
    except Exception as e:
      log(f'data log failed: {e}')
    time.sleep(LOG_SECS)


STATIC = {
  '/': ('overlay.html', 'text/html; charset=utf-8'),
  '/preview': ('preview.html', 'text/html; charset=utf-8'),
  '/radar': ('radar.html', 'text/html; charset=utf-8'),
  '/sun.js': ('sun.js', 'text/javascript; charset=utf-8'),
}


class Handler(BaseHTTPRequestHandler):
  def _send(self, code, body, ctype):
    self.send_response(code)
    self.send_header('Content-Type', ctype)
    self.send_header('Cache-Control', 'no-store')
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
        body, ctype = fetch(f'{HA_URL}/api/camera_proxy/{CAMERA_ENTITY}', ha_headers())
        self._send(200, body, ctype or 'image/jpeg')
      except Exception as e:
        log(f'snapshot failed: {e}')
        self._send(502, str(e).encode(), 'text/plain')
    elif path == '/radar.json':
      data, _, _ = cached('radar', RADAR_TTL, load_radar_times)
      # Map settings come from config, not the cache, so a change shows up on restart.
      body = {**data, 'home': RADAR_HOME, 'width_km': RADAR_WIDTH_KM}
      self._send(200, json.dumps(body).encode(), 'application/json')
    elif path == '/radar/frame.png':
      t = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('t', [''])[0]
      times, _, _ = cached('radar', RADAR_TTL, load_radar_times)
      if t not in times.get('times', []) and t not in _radar_frames:
        self._send(404, b'unknown radar time', 'text/plain')
        return
      try:
        self._send(200, radar_frame(t), 'image/png')
      except Exception as e:
        log(f'radar frame {t} failed: {e}')
        self._send(502, str(e).encode(), 'text/plain')
    elif path.startswith('/radar/base/'):
      name = path.rsplit('/', 1)[-1].removesuffix('.png')
      if name not in BASEMAPS:
        self._send(404, b'unknown base map', 'text/plain')
        return
      try:
        self._send(200, basemap(name), 'image/png')
      except Exception as e:
        log(f'base map {name} failed: {e}')
        self._send(502, str(e).encode(), 'text/plain')
    elif path == '/data.json':
      gauge, gauge_at, gauge_next = cached('usgs', USGS_TTL, load_usgs)
      weather, weather_at, weather_next = cached('ha', HA_TTL, load_weather)
      forecast, forecast_at, _ = cached('nws', FORECAST_TTL, load_forecast)
      alerts, _, _ = cached('nws_alerts', ALERTS_TTL, load_alerts)
      nowcast, _, _ = cached('nowcast', NOWCAST_TTL, load_nowcast)
      body = {
        'gauge': gauge,
        'weather': weather,
        'forecast': {**forecast, **alerts, 'soon': nowcast.get('soon')},
        'fetched': {'gauge': gauge_at, 'weather': weather_at, 'forecast': forecast_at},
        'next': {'gauge': gauge_next, 'weather': weather_next},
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
  threading.Thread(target=run_logger, daemon=True).start()
  log(f'overlay: http://localhost:{PORT}/  (HA at {HA_URL}, USGS site {USGS_SITE})')
  log(f'logging readings every {LOG_SECS}s to {LOG_DIR}')
  ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
