#!/usr/bin/env python3
"""Prepare one guide clip and aligned original soundtrack without changing sources."""
import argparse
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

DURATION = 124 / 24


def ffmpeg_binary():
    executable = shutil.which('ffmpeg')
    if executable:
        return executable
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError as exc:
        raise ValueError('Install FFmpeg, or: python3 -m pip install imageio-ffmpeg av') from exc


def probe(path):
    """Prefer ffprobe; PyAV is a portable fallback for this Mac."""
    executable = shutil.which('ffprobe')
    if executable:
        data = json.loads(subprocess.check_output([executable, '-v', 'error', '-count_frames',
            '-show_streams', '-show_format', '-of', 'json', str(path)], text=True))
        v = next(s for s in data['streams'] if s['codec_type'] == 'video')
        return {'duration': float(v.get('duration', data['format']['duration'])),
                'width': v['width'], 'height': v['height'], 'fps': v['avg_frame_rate'],
                'frames': int(v['nb_read_frames']),
                'has_audio': any(s['codec_type'] == 'audio' for s in data['streams'])}
    try:
        import av
    except ImportError as exc:
        raise ValueError('Install ffprobe, or: python3 -m pip install av') from exc
    with av.open(str(path)) as container:
        v = container.streams.video[0]
        duration = float(v.duration * v.time_base) if v.duration is not None else container.duration / av.time_base
        info = {'duration': duration, 'width': v.width, 'height': v.height,
                'fps': str(v.average_rate), 'has_audio': bool(container.streams.audio)}
        info['frames'] = sum(1 for _ in container.decode(v))
        return info


def validate_window(duration, start):
    if not math.isfinite(start) or start < 0:
        raise ValueError('start must be finite and nonnegative')
    if not math.isfinite(duration) or duration - start < DURATION:
        raise ValueError('Source does not contain a full 124-frame window; choose an earlier start')


def prepare_commands(ffmpeg, source, dest, start, has_audio):
    offset = format(start, 'g')
    duration = format(DURATION, '.15g')
    base = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-n', '-ss', offset, '-i', str(source)]
    # Fit then pad (never stretch); source project1 is exactly 16:9.
    video = base + ['-map', '0:v:0', '-vf',
        'setpts=PTS-STARTPTS,fps=24,scale=1024:576:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1024:576:(ow-iw)/2:(oh-ih)/2,setsar=1',
        '-frames:v', '124', '-an', '-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p',
        '-movflags', '+faststart', str(dest/'guide_silent.mp4')]
    if has_audio:
        audio = base + ['-map', '0:a:0', '-vn', '-af',
            f'asetpts=PTS-STARTPTS,apad,atrim=duration={duration}',
            '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', str(dest/'original_audio.wav')]
    else:
        audio = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-n', '-f', 'lavfi', '-i',
                 'anullsrc=r=48000:cl=stereo', '-t', duration, '-c:a', 'pcm_s16le', str(dest/'original_audio.wav')]
    return [video, audio]


def mux_command(ffmpeg, video, audio, output, duration):
    return [ffmpeg, '-hide_banner', '-loglevel', 'error', '-n', '-i', str(video), '-i', str(audio),
            '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k',
            '-t', format(duration, '.15g'), '-movflags', '+faststart', str(output)]


def prepare(source, dest, start):
    if dest.exists():
        raise ValueError(f'Output directory already exists; use another name: {dest}')
    info = probe(source)
    validate_window(info['duration'], start)
    ffmpeg = ffmpeg_binary()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.project1-', dir=dest.parent) as work:
        temp = Path(work)
        for cmd in prepare_commands(ffmpeg, source, temp, start, info['has_audio']):
            subprocess.run(cmd, check=True)
        actual = probe(temp/'guide_silent.mp4')
        from fractions import Fraction
        if (actual['frames'] != 124 or Fraction(actual['fps']) != 24
                or (actual['width'],actual['height']) != (1024,576)):
            raise ValueError(f'Prepared clip failed verification: {actual}')
        subprocess.run(mux_command(ffmpeg, temp/'guide_silent.mp4', temp/'original_audio.wav', temp/'guide_124.mp4', DURATION), check=True)
        final_info = probe(temp/'guide_124.mp4')
        if final_info['frames'] != 124 or not final_info['has_audio']:
            raise ValueError('Muxed guide failed frame/audio verification')
        report = {'source': str(source.resolve()), 'source_info': info, 'start_seconds': start,
                  'end_seconds': start + DURATION, 'guide': final_info,
                  'original_audio': 'original_audio.wav', 'silence_generated': not info['has_audio'],
                  'generated_video': False}
        (temp/'preparation.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
        # Copy verified files into a new directory. A disk-copy failure may leave a partial directory.
        dest.mkdir()
        for name in ('guide_124.mp4', 'original_audio.wav', 'preparation.json'):
            shutil.copy2(temp/name, dest/name)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('inspect')
    p.add_argument('source', type=Path)
    p = commands.add_parser('prepare')
    p.add_argument('source', type=Path)
    p.add_argument('destination', type=Path)
    p.add_argument('--start', type=float, required=True)
    p = commands.add_parser('mux')
    p.add_argument('video', type=Path)
    p.add_argument('audio', type=Path)
    p.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.command == 'inspect':
        print(json.dumps(probe(args.source), ensure_ascii=False, indent=2))
    elif args.command == 'prepare':
        print(json.dumps(prepare(args.source, args.destination, args.start), ensure_ascii=False, indent=2))
    else:
        info = probe(args.video)
        if info['frames'] != 124 or abs(info['duration'] - DURATION) > 0.05:
            raise ValueError('Mux accepts only the matching 124-frame test output; do not hide a timing mismatch')
        if args.output.exists():
            raise ValueError('Output already exists')
        subprocess.run(mux_command(ffmpeg_binary(), args.video, args.audio, args.output, DURATION), check=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
