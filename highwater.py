#!/usr/bin/env python3
"""Draw a high water line for OBS or for laying over a timelapse.

Writes a transparent SVG and, with Chrome installed, 1920x1080 and 3840x2160 PNGs.
The defaults are the Dec 1, 2026 peak, traced on the creek camera's frame.

  python3 highwater.py
  python3 highwater.py --label 'High water, Wed Dec 24, 3:10 AM' \\
    --path 'M520 440 C700 439 850 440 1000 443 S1400 452 1600 460 S1780 466 1860 469'

--path is an SVG path in 1920x1080 pixels. To trace a new mark, open a camera
frame in any editor that shows pixel positions and follow the wet line on the wall.

Lay a PNG over a finished video with ffmpeg:

  ffmpeg -i in.mp4 -i highwater/high-water-line-3840x2160.png \\
    -filter_complex '[0][1]overlay=format=yuv420' -c:a copy out.mp4
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path

DEC_1_PATH = 'M520 462 C700 461 850 462 1000 465 S1400 474 1600 482 S1780 488 1860 491'
DEC_1_LABEL = 'High water, Tue Dec 1, 6:25 AM'
CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
WIDTH, HEIGHT = 1920, 1080


def svg(path, label, label_x, label_y):
  d = escape(path, quote=True)
  return (
    f'<svg width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}" '
    'xmlns="http://www.w3.org/2000/svg">\n'
    f'  <path d="{d}" fill="none" stroke="rgba(0,0,0,.55)" stroke-width="6"/>\n'
    f'  <path d="{d}" fill="none" stroke="#ffd23f" stroke-width="3" stroke-dasharray="18 9"/>\n'
    f'  <text x="{label_x}" y="{label_y}" font-family="-apple-system,Helvetica Neue,Arial" '
    'font-size="22" font-weight="700" fill="#ffd23f" stroke="rgba(0,0,0,.75)" '
    f'stroke-width="5" paint-order="stroke">{escape(label)}</text>\n'
    '</svg>\n'
  )


def find_chrome():
  if Path(CHROME).exists():
    return CHROME
  return shutil.which('google-chrome') or shutil.which('chromium')


def render(chrome, svg_text, out, scale):
  with tempfile.TemporaryDirectory() as tmp:
    page = Path(tmp) / 'line.html'
    page.write_text(
      '<style>*{margin:0}body{width:1920px;height:1080px;overflow:hidden;'
      f'background:transparent}}</style>{svg_text}'
    )
    cmd = [
      chrome, '--headless=new', '--disable-gpu', '--hide-scrollbars',
      f'--user-data-dir={tmp}/profile', f'--window-size={WIDTH},{HEIGHT}',
      f'--force-device-scale-factor={scale}', '--default-background-color=00000000',
      f'--screenshot={out}', page.as_uri(),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0 or not out.exists():
      raise RuntimeError(f'Chrome could not render {out.name}: {result.stderr.strip()[-300:]}')


def main():
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('--path', default=DEC_1_PATH, help='SVG path in 1920x1080 pixels')
  ap.add_argument('--label', default=DEC_1_LABEL, help='text drawn above the line')
  ap.add_argument('--label-x', type=int, default=1300, help='label left edge, in pixels')
  ap.add_argument('--label-y', type=int, default=458, help='label baseline, in pixels')
  ap.add_argument('--out', type=Path, default=Path('highwater'), help='output folder')
  ap.add_argument('--svg-only', action='store_true', help='skip the PNGs')
  args = ap.parse_args()

  args.out.mkdir(parents=True, exist_ok=True)
  svg_text = svg(args.path, args.label, args.label_x, args.label_y)
  svg_file = args.out / 'high-water-line.svg'
  svg_file.write_text(svg_text)
  print(svg_file)
  if args.svg_only:
    return

  chrome = find_chrome()
  if not chrome:
    sys.exit('Chrome not found, so only the SVG was written. Use --svg-only to skip the PNGs.')
  try:
    for scale, size in ((1, '1920x1080'), (2, '3840x2160')):
      png = args.out / f'high-water-line-{size}.png'
      render(chrome, svg_text, png, scale)
      print(png)
  except (RuntimeError, subprocess.TimeoutExpired) as err:
    sys.exit(str(err))


if __name__ == '__main__':
  main()
