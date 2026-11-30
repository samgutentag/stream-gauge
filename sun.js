// Sun position and light phases, shared by overlay.html and preview.html.
// Accurate to well under a degree, which is plenty for picking a theme.

// The USGS gauge location; the camera is a short walk upstream.
const SITE = { lat: 34.4247, lon: -119.8118 }

const sunElevation = (date, lat = SITE.lat, lon = SITE.lon) => {
  const rad = Math.PI / 180
  const n = date.getTime() / 86400000 + 2440587.5 - 2451545.0
  const L = (280.46 + 0.9856474 * n) % 360
  const g = ((357.528 + 0.9856003 * n) % 360) * rad
  const lambda = (L + 1.915 * Math.sin(g) + 0.02 * Math.sin(2 * g)) * rad
  const eps = (23.439 - 0.0000004 * n) * rad
  const dec = Math.asin(Math.sin(eps) * Math.sin(lambda))
  const ra = Math.atan2(Math.cos(eps) * Math.sin(lambda), Math.cos(lambda))
  const gmst = (18.697374558 + 24.06570982441908 * n) % 24
  const ha = (gmst * 15 + lon) * rad - ra
  const el = Math.asin(Math.sin(lat * rad) * Math.sin(dec) + Math.cos(lat * rad) * Math.cos(dec) * Math.cos(ha))
  return el / rad
}

// Photographers' definitions, by sun elevation in degrees.
const PHASES = [
  { id: 'night', name: 'Night', below: -6 },
  { id: 'blue', name: 'Blue hour', below: -4 },
  { id: 'golden', name: 'Golden hour', below: 6 },
  { id: 'day', name: 'Day', below: Infinity },
]

const phaseFor = (elevation) => PHASES.find((p) => elevation < p.below)

// Phase spans for one local calendar day, sampled each minute.
const phaseSpans = (day) => {
  const start = new Date(day.getFullYear(), day.getMonth(), day.getDate())
  const spans = []
  for (let m = 0; m <= 1440; m++) {
    const t = new Date(start.getTime() + m * 60000)
    const id = phaseFor(sunElevation(t)).id
    const last = spans[spans.length - 1]
    if (last && last.id === id) last.end = m
    else spans.push({ id, start: m, end: m })
  }
  return spans
}
