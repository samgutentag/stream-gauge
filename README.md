# stream-gauge

A data overlay for a live stream of the creek behind my house. It adds the downstream USGS gauge, rain from my backyard weather station, temperature, and wind to the camera feed in OBS, so viewers can see what the water is doing during a storm.

## Architecture

```mermaid
flowchart LR
  subgraph cloud[Internet]
    USGS[USGS Water Data API<br/>gauge 11120000]
    LEGACY[USGS legacy service<br/>fallback]
  end

  subgraph home[Home network]
    ECO[Ecowitt station] --> HA[Home Assistant]
    CAM[Reolink camera] -- day/night state, snapshot --> HA
  end

  subgraph mac[Streaming Mac]
    SERVER[server.py<br/>localhost:8765]
    CACHE[(.cache/last_good.json)]
    OVERLAY[overlay.html + sun.js<br/>Browser Source]
    PREVIEW[preview.html<br/>in Chrome]
    OBS[OBS]
  end

  USGS -- every 5 min --> SERVER
  LEGACY -. if the API fails .-> SERVER
  HA -- states + history, every 60 s --> SERVER
  SERVER <--> CACHE
  SERVER -- /data.json, polled every 5 s --> OVERLAY
  SERVER -- /data.json, /snapshot.jpg --> PREVIEW
  CAM -- video --> OBS
  OVERLAY --> OBS
  OBS -- stream --> YT[YouTube]
```

## How It Works

1. **`server.py`** runs locally and serves the overlay plus one `/data.json` endpoint. It pulls the gauge from the [USGS Water Data API][usgs-ogc] (with the legacy service as a fallback) and the weather from [Home Assistant][ha], which already has the Ecowitt station. The HA token stays on the server instead of in OBS.
2. **`overlay.html`** is a 1920x1080 transparent page that OBS loads as a Browser Source. It polls the server every 5 seconds and draws one bar of cells (label, big number, unit, and an optional 24h chart).
3. **`sun.js`** works out the sun's angle for the site and picks a theme: day, golden hour, blue hour, or night. The bar always uses the night theme while the camera is in black-and-white night vision.
4. **`preview.html`** lets you scrub through a day and see the overlay in each light, on top of a live frame from the camera.

## Setup

1. **Create a Home Assistant long-lived token** (Profile, Security, Long-lived access tokens).
2. **Put it in `.env`** next to `server.py`:

   ```
   HA_TOKEN=your-token
   HA_URL=http://homeassistant.local:8123
   ```

3. **Start the server.** It is stdlib Python, nothing to install:

   ```
   python3 server.py
   ```

4. **Add a Browser Source in OBS** pointed at `http://localhost:8765/`, 1920 by 1080, above the camera in the source list. After changing `overlay.html`, open the source's properties and click "Refresh cache of current page".
5. **Open the preview** at `http://localhost:8765/preview`. Add `?t=17:10&camera=night` to jump to a time and camera mode.

## Data

- **Gauge:** USGS 11120000, Atascadero Creek near Goleta. The big number is the height above 4.07 ft, the creek's dry-season level (median gauge height from August to October 2026). The chart's dashed line marks that level.
- **Trend:** change over the last hour. It counts as steady under 0.02 ft/hr, and shows as "rising fast" over 1 ft/hr.
- **Storm total:** the Ecowitt's own Event Rain sensor, so the station decides when a storm starts and ends.
- **Old data:** a cell turns red and fades when its data is older than 30 minutes (gauge) or 15 minutes (weather). USGS posts every 15 minutes, so normal gauge data runs up to about 21 minutes old.
- **Restarts:** the server saves the last good data to `.cache/last_good.json`, so a restart during an outage still has something to show.

## Configuration

Environment variables, all optional except `HA_TOKEN`:

| Variable | Default | What it is |
|---|---|---|
| `HA_TOKEN` | none | Home Assistant long-lived token |
| `HA_URL` | `http://homeassistant.local:8123` | Home Assistant address |
| `USGS_SITE` | `11120000` | USGS site number |
| `PORT` | `8765` | Local port |
| `CAMERA_DAY_NIGHT` | `Creek Camera Day night state` | HA sensor for the camera's day/night mode |
| `CAMERA_ENTITY` | `camera.creek_camera` | HA camera used for the preview backdrop |

Weather sensors are matched by their Home Assistant display names in `WEATHER_SENSORS` in `server.py`. If you rename one in HA, update it there.

## Known Gaps

- The sun times use the gauge's coordinates, not the camera's. They are a short walk apart, so the difference is seconds.
- The preview tints the current camera frame to suggest each light. It is a rough guide, not what the camera will actually show.
- USGS gauge readings are provisional and can be revised later.

## Credits

Icons are from [Hairline Icons][hairline] (MIT, see `icons/LICENSE-hairline-icons`).

[usgs-ogc]: https://api.waterdata.usgs.gov/
[ha]: https://www.home-assistant.io/
[hairline]: https://hairlineui.com/icons
