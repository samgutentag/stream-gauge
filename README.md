# stream-gauge

A data overlay for a live stream of the creek behind my house. It adds the downstream USGS gauge, rain from my backyard weather station, temperature, and wind to the camera feed in OBS, so viewers can see what the water is doing during a storm.

![The overlay on the night camera view: gauge +0.91 ft and falling, no rain, 3.65 inches for the storm, 59.7 degrees, wind 3 mph](docs/overlay.jpg)

*The overlay with its readings from 11:30 PM on December 1, 2026, placed on the camera frame from the same moment.*

**Watch:** [48 hours of a storm in 2 minutes][timelapse-video], a 4K timelapse made with [`timelapse.py`](#timelapse).

**Going live for a storm:** the printable [go-live checklist](docs/go-live.html) covers the server, OBS, and the YouTube settings in order.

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

## What's On Screen

All charts share the same 24-hour window, ending now, so a spike in rain lines up with the gauge's response.

**Downstream gauge**
- **Big number:** gauge height above 4.07 ft, the creek's dry-season level (median gauge height from August to October 2026). The gauge is USGS 11120000, Atascadero Creek near Goleta, downstream of the camera, so it can read high while the camera shows a trickle.
- **Trend pill:** change over the last hour of readings. "Steady" means under 0.02 ft/hr either way, and it turns red as "rising fast" over 1 ft/hr.
- **Chart:** gauge height over 24 hours. The dashed line is the 4.07 ft dry level.
- **Timing:** USGS records a reading every 5 minutes and posts them in batches about every 15 minutes, so the newest reading is normally 5 to 21 minutes old.

**Rain rate**
- **Big number:** current rainfall rate from the station's piezo rain sensor, in inches per hour.
- **Chart:** the peak rate in each 10-minute block, so short bursts don't disappear between samples.

**Storm total**
- **Big number:** the station's Event Rain total. The Ecowitt decides when a storm starts and ends; a new event starts after 24 hours with no rain. The station sometimes resets mid-storm (it did on Dec 29), so a drop that comes within 24 hours of rain carries the earlier total forward. The log keeps the station's own number as `rain_event_station`.
- **Chart:** the running total, sampled every 10 minutes.

**Temperature**
- **Big number:** current outdoor temperature.
- **Low and high:** the lowest and highest readings since local midnight.

**Wind**
- **Big number:** current wind speed as the station reports it.
- **Gust:** the station's latest gust reading, which updates with every upload (once a minute).
- **Max:** the highest gust since local midnight. The station resets it at 12:00 AM.

**Footer**
- **Updated at:** when the server last pulled fresh data from either source.
- **Next refresh in:** countdown to the next pull. The station uploads to Home Assistant once a minute and the server asks for it every 60 seconds; USGS is checked every 5 minutes.
- **Old data:** a cell's label turns red and its number fades when its data is older than 30 minutes (gauge) or 15 minutes (weather), and a note appears in the footer. With no note, everything is current.

The server saves the last good data to `.cache/last_good.json`, so a restart during an outage still has something to show.

## Radar

`http://localhost:8765/radar` is a full-screen rain radar loop of the past hour, with the camera in the upper right so storms coming from the west and southwest show early, plus the time of each frame and an intensity scale along the bottom. The top is left clear for the overlay. To use it in OBS, add a 1920x1080 Browser Source pointing at `/radar` under the overlay's Browser Source, in a scene of its own or in place of the camera.

The default layout keeps the channel clear for people watching on a phone. One card in the top left steps through the readings, 8 seconds each: the downstream gauge, rain now, storm so far, and when heavy rain starts. Numbers roll like an odometer when they change. Around storms the radar joins as a fifth step for 20 seconds, so its hour of frames can play through. It's included whenever a flood alert is out, any rain is falling or has fallen this storm, or rain is forecast in the next 48 hours. Temperature sits in the grass at the lower left, and a flood alert slides out of it with its end time and the NWS source (weather.gov/lox).

URL options: `?hold=level`, `rain`, `storm`, `heavy` or `radar` pins one step while you line things up, `?radar=off` drops the radar step, `?still` turns off the animations for screenshots, and `?soon_test` fills the rain card's next-2-hours bars with made-up rain. Those bars come from Open-Meteo's 15-minute forecast, because NWS only forecasts rain amounts in 6-hour blocks. `?layout=b` brings back the full top bar, which pops up the radar card in the bottom left third around storms (`?radar=1`, `2` or `3` picks the card, `?radar_test` keeps it on screen), and `?layout=a` puts the forecast in its own tile.

The radar is NOAA's MRMS base reflectivity from its [public map service][mrms], a new frame about every 2 minutes, and the page shows one every 6 minutes. The base map is the [USGS National Map][national-map], fetched once and kept in `.cache/radar/`. Neither needs a key.

## Data Log

Once a minute the server appends the current readings to `.cache/log/YYYY-MM-DD.jsonl`, one JSON object per line, about 0.5 MB a day. It runs whether or not OBS is open, so a storm is recorded even with the stream off. Each line holds the weather values, only the gauge readings that are new since the last line, the fetch times, the NWS rain forecast and flood alerts whenever NWS issues a new forecast or an alert changes, and a `problems` field when a source failed or served old data. The server itself only keeps 24 hours, so this log is what makes it possible to redraw the overlay for a whole storm later.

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
| `NWS_POINT` | `34.4247,-119.8118` | Latitude and longitude for the forecast, alerts and radar center |
| `RADAR_WIDTH_KM` | `260` | How wide an area the radar map shows |

Weather sensors are matched by their Home Assistant display names in `WEATHER_SENSORS` in `server.py`. If you rename one in HA, update it there.

## Timelapse

`timelapse.py` turns a folder of Reolink NVR clips into a timelapse, at one minute of video per 24 hours of footage. It needs `ffmpeg` (`brew install ffmpeg`) and reads the times from the clip filenames.

```
python3 timelapse.py ~/Downloads/reolink --date 20261201 --height 2160
```

For a YouTube upload, render in 4K and average a few seconds of footage into each frame. That smooths the water, fades the rain, and compresses better. `--clock` keeps the camera's clock sharp, and `--help` explains the box format.

```
python3 timelapse.py ~/Downloads/reolink --height 2160 --blend 4 --clock 0:2060:780:100 --crf 14 --preset slow
```

`--length` sets the total run time instead, and `--height` defaults to 1080. Run `python3 timelapse.py --help` for the rest. Wait for downloads to finish first, because the script can't tell a partial clip from a complete one. It cuts any time with no footage, so the video jumps there.

## High Water Line

`highwater.py` draws a dashed line where the water peaked, as a transparent SVG plus 1920x1080 and 3840x2160 PNGs in `highwater/`. With no options it redraws the December 1, 2026 peak. It renders the PNGs with headless Chrome.

```
python3 highwater.py
python3 highwater.py --label 'High water, Wed Dec 24, 3:10 AM' --path 'M520 440 C700 439 ...'
```

For the stream, add the 1920x1080 PNG as an Image source in OBS, above the camera and below the overlay. It only lines up while the camera's position and zoom stay the same. `--help` shows how to trace a new mark and how to lay the line over a timelapse with ffmpeg.

## Known Gaps

- The sun times use the gauge's coordinates, not the camera's. They are a short walk apart, so the difference is seconds.
- The preview tints the current camera frame to suggest each light. It is a rough guide, not what the camera will actually show.
- USGS gauge readings are provisional and can be revised later.

## License

MIT, see `LICENSE`.

## Credits

Icons are from [Hairline Icons][hairline] (MIT, see `icons/LICENSE-hairline-icons`). Radar is from NOAA MRMS and the radar base map is from the USGS National Map, both public domain.

[timelapse-video]: https://youtu.be/xo4JW2C7AtA
[usgs-ogc]: https://api.waterdata.usgs.gov/
[ha]: https://www.home-assistant.io/
[hairline]: https://hairlineui.com/icons
[mrms]: https://opengeo.ncep.noaa.gov/geoserver/www/index.html
[national-map]: https://www.usgs.gov/programs/national-geospatial-program/national-map
