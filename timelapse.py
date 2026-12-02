#!/usr/bin/env python3
"""Build a timelapse from a folder of Reolink NVR clips.

Frames are sampled on an even wall-clock interval, using the start and end times
in each clip's filename. Time with no footage is cut, not frozen.

  python3 timelapse.py ~/Downloads/reolink
  python3 timelapse.py ~/Downloads/reolink --start 09:00 --end 14:00 --length 60
  python3 timelapse.py ~/Downloads/reolink --date 20261201 --height 2160

--blend averages a few seconds of footage into each frame, which smooths water and
fades rain. The camera's clock would smear, so --clock names its box in source
pixels and that part comes from a single frame. If the clock moves, give each box
the time it starts:

  python3 timelapse.py ~/Downloads/reolink --blend 4 \\
    --clock 1540:0:770:70 --clock 202611301246=0:2060:780:100
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

STAMPS = re.compile(r'-(\d{14})-(\d{14})\.mp4$', re.IGNORECASE)
DAY = 86400
# Reolink records 25 fps by day and 12.5 at night, so blending resamples to one rate.
BLEND_FPS = 12.5


def find_clips(folder):
  clips = []
  for path in folder.iterdir():
    match = STAMPS.search(path.name)
    if match:
      start, end = (datetime.strptime(s, '%Y%m%d%H%M%S') for s in match.groups())
      clips.append((start, end, path))
  return sorted(clips)


def clock(text):
  try:
    return datetime.strptime(text, '%H:%M').time()
  except ValueError:
    raise argparse.ArgumentTypeError(f'{text!r} is not HH:MM')


def day(text):
  try:
    return datetime.strptime(text, '%Y%m%d').date()
  except ValueError:
    raise argparse.ArgumentTypeError(f'{text!r} is not YYYYMMDD')


def clock_box(text):
  since, _, box = text.rpartition('=')
  try:
    start = datetime.strptime(since, '%Y%m%d%H%M') if since else datetime.min
    x, y, w, h = (int(n) for n in box.split(':'))
  except ValueError:
    raise argparse.ArgumentTypeError(f'{text!r} is not [YYYYMMDDHHMM=]x:y:w:h')
  if min(x, y) < 0 or min(w, h) < 1 or any(n % 2 for n in (x, y, w, h)):
    raise argparse.ArgumentTypeError(f'{text!r} needs even, non-negative numbers')
  return start, (x, y, w, h)


def positive(text):
  value = float(text)
  if not 0 < value < float('inf'):
    raise argparse.ArgumentTypeError('must be greater than 0')
  return value


def plan(clips, begin, finish, step):
  """Return (clip path, seconds into clip, clip seconds, wall time) per sample, and the gaps."""
  samples, gaps = [], []
  covered = begin
  for start, end, _ in clips:
    if start > covered and covered < finish:
      gaps.append((covered, min(start, finish)))
    covered = max(covered, end)
  if covered < finish:
    gaps.append((covered, finish))

  i, n = 0, 0
  while (t := begin + timedelta(seconds=n * step)) < finish:
    while i < len(clips) and clips[i][1] <= t:
      i += 1
    if i == len(clips):
      break
    start, end, path = clips[i]
    if start <= t:
      samples.append((path, (t - start).total_seconds(), (end - start).total_seconds(), t))
    n += 1
  return samples, gaps


def run_grab(path, offset, out, filters):
  result = subprocess.run(
    ['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', f'{offset:.3f}', '-i', str(path),
     *filters, '-frames:v', '1', '-qmin', '1', '-q:v', '1', str(out)],
    capture_output=True, text=True)
  ok = result.returncode == 0 and out.exists() and out.stat().st_size > 0
  return ok, result.stderr.strip()


def grab(path, offset, height, out):
  return run_grab(path, offset, out, ['-vf', f'scale=-2:{height}'])


def grab_blend(path, offset, length, height, out, seconds, box):
  """Average `seconds` of footage into one frame. Returns (ok, error, blended)."""
  count = max(2, round(seconds * BLEND_FPS))
  # Filename times are only good to a second or two, so stay clear of the clip's end.
  latest = length - seconds - 2
  if latest >= 0:
    last = f"select='eq(n,{count - 1})'"
    average = f'tmix=frames={count},{last}'
    graph = f'[0:v]fps={BLEND_FPS},'
    if box:
      x, y, w, h = box
      graph += (f'split[a][b];[a]{average}[avg];[b]{last},crop={w}:{h}:{x}:{y}[clock];'
                f'[avg][clock]overlay={x}:{y}:format=yuv420,')
    else:
      graph += f'{average},'
    ok, error = run_grab(path, min(offset, latest), out, ['-filter_complex', f'{graph}scale=-2:{height}'])
    if ok:
      return ok, error, True
  ok, error = grab(path, offset, height, out)
  return ok, error, False


def main():
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('folder', type=Path, help='folder of NVR .mp4 clips')
  ap.add_argument('-o', '--output', type=Path, help='default: timelapse-<date>.mp4 in the current folder')
  ap.add_argument('--per-day', type=positive, default=60, help='seconds of video per 24h of footage (default 60)')
  ap.add_argument('--length', type=positive, help='seconds of video for the whole window; overrides --per-day')
  ap.add_argument('--fps', type=int, default=30)
  ap.add_argument('--height', type=int, default=1080, help='output height; 2160 for full 4K (default 1080)')
  ap.add_argument('--date', type=day, help='YYYYMMDD; only use clips that start on this day')
  ap.add_argument('--start', type=clock, help='HH:MM on the first day')
  ap.add_argument('--end', type=clock, help='HH:MM on the last day')
  ap.add_argument('--blend', type=positive, help='seconds of footage to average into each frame')
  ap.add_argument('--clock', type=clock_box, action='append', default=[], metavar='[YYYYMMDDHHMM=]x:y:w:h',
                  help='camera clock to keep sharp with --blend; repeat if it moves')
  ap.add_argument('--crf', type=int, default=18, help='x264 quality, lower is better and bigger (default 18)')
  ap.add_argument('--preset', default='medium', help='x264 preset (default medium)')
  ap.add_argument('--jobs', type=int, default=4, help='frames to extract at once (default 4)')
  args = ap.parse_args()

  if not shutil.which('ffmpeg'):
    sys.exit('ffmpeg not found (brew install ffmpeg)')
  if not args.folder.is_dir():
    sys.exit(f'not a folder: {args.folder}')
  if args.fps < 1 or args.jobs < 1 or args.height < 2 or args.height % 2:
    sys.exit('--fps and --jobs must be at least 1, and --height must be a positive even number')
  if args.clock and not args.blend:
    sys.exit('--clock only applies with --blend')
  clips = find_clips(args.folder)
  if not clips:
    sys.exit(f'no NVR clips (name-<start>-<end>.mp4) in {args.folder}')
  if args.date:
    clips = [c for c in clips if c[0].date() == args.date]
    if not clips:
      sys.exit(f'no clips from {args.date} in {args.folder}')

  begin, finish = clips[0][0], max(c[1] for c in clips)
  if args.start:
    begin = datetime.combine(begin.date(), args.start)
  if args.end:
    # A day's last clip can end at 00:00 the next day, so use the day it started.
    finish = datetime.combine(clips[-1][0].date(), args.end)
  if begin >= finish:
    sys.exit(f'empty window: {begin} to {finish}')

  span = (finish - begin).total_seconds()
  step = span / (args.length * args.fps) if args.length else DAY / (args.per_day * args.fps)
  samples, gaps = plan(clips, begin, finish, step)
  if not samples:
    sys.exit(f'no footage between {begin} and {finish}')
  output = args.output or Path(f'timelapse-{begin:%Y%m%d}.mp4')
  if output.exists():
    sys.exit(f'{output} already exists; move it or pass a different --output')

  print(f'{len(clips)} clips, {begin} to {finish}')
  print(f'1 frame every {step:.1f}s, {len(samples)} frames, about {len(samples) / args.fps:.0f}s of video')
  for a, b in gaps:
    if (b - a).total_seconds() >= step:
      print(f'no footage {a:%m-%d %H:%M:%S} to {b:%m-%d %H:%M:%S}, cut')

  with tempfile.TemporaryDirectory(prefix='timelapse-') as tmp:
    tmp = Path(tmp)
    raw = [tmp / f'raw{i:06d}.jpg' for i in range(len(samples))]
    kept, failed, unblended, last_error = 0, 0, 0, ''
    boxes = sorted(args.clock)

    def extract(job):
      (path, offset, length, when), out = job
      if not args.blend:
        return *grab(path, offset, args.height, out), True
      box = next((b for start, b in reversed(boxes) if start <= when), None)
      return grab_blend(path, offset, length, args.height, out, args.blend, box)

    with ThreadPoolExecutor(args.jobs) as pool:
      results = pool.map(extract, zip(samples, raw))
      for i, (ok, error, blended) in enumerate(results, 1):
        # ffmpeg's image sequence input stops at a missing number, so renumber as we go.
        if ok:
          os.replace(raw[i - 1], tmp / f'frame{kept:06d}.jpg')
          kept += 1
          unblended += not blended
        else:
          failed += 1
          last_error = error or last_error
        if i % 100 == 0 or i == len(samples):
          print(f'\rframes {i}/{len(samples)}', end='', flush=True)
    print()
    if failed:
      print(f'{failed} frames could not be read and were skipped. {last_error}')
    if unblended:
      print(f'{unblended} frames could not be blended and use a single frame')
    if not kept:
      sys.exit('no frames extracted')

    result = subprocess.run(
      ['ffmpeg', '-v', 'error', '-nostdin', '-n', '-framerate', str(args.fps), '-i', str(tmp / 'frame%06d.jpg'),
       '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,'
       'setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv',
       '-c:v', 'libx264', '-crf', str(args.crf), '-preset', args.preset,
       '-movflags', '+faststart', str(output)])
    if result.returncode:
      sys.exit('encoding failed')
  print(f'wrote {output} ({output.stat().st_size / 1e6:.0f} MB)')


if __name__ == '__main__':
  main()
