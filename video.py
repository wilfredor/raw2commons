"""Video for the converter: what Commons does not take (MOV, MP4, MKV, AVI...) becomes WebM here.
ffprobe and ffmpeg run as subprocesses with list arguments, never through a shell. Imports without
any Python library beyond the standard one, like convert.py, and nothing here touches the job files:
converter.py owns the job and passes in what to call.
"""
import json
import queue
import re
import subprocess
import tempfile
import threading
import time

# The set the uploader's CONVERTIBLE_VIDEO regex uses: both sides must agree on it.
VIDEO_EXTENSIONS = ('3g2', '3gp', 'avi', 'dv', 'flv', 'm2ts', 'm4v', 'mkv', 'mov', 'mp4', 'mts', 'mxf', 'qt',
                    'tod', 'vob', 'wmv')
MAX_OUT = 4 << 30            # what the converter takes in, and what it gives back
PREVIEW_WIDTH = 1280
WEBM_VIDEO = ('vp8', 'vp9', 'av1')
WEBM_AUDIO = ('opus', 'vorbis')
KILL_WAIT = 5                # seconds ffmpeg gets to end after terminate() before kill()


class BadVideo(Exception):
    """ffprobe cannot read the file, or it has no picture."""


class Cancelled(Exception):
    pass


class TooBig(Exception):
    pass


class Stuck(Exception):
    pass


def _run(args, timeout, binary=False):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                          text=not binary)


def probe(path):
    """ffprobe's streams and format as a dict. Raises BadVideo when it cannot read the file or finds no
    video stream."""
    try:
        r = _run(['ffprobe', '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams', '--', path],
                 120)
        data = json.loads(r.stdout or '{}')
    except (subprocess.TimeoutExpired, ValueError):
        raise BadVideo('ffprobe could not read the file.')
    if r.returncode != 0 or not isinstance(data, dict) or not isinstance(data.get('streams'), list):
        raise BadVideo('ffprobe could not read the file.')
    if video_stream(data) is None:
        raise BadVideo('The file has no video stream.')
    return data


def video_stream(pr):
    """The first real video stream (a cover picture in an audio file is not one), or None."""
    for s in pr.get('streams') or ():
        if s.get('codec_type') == 'video' and not (s.get('disposition') or {}).get('attached_pic'):
            return s
    return None


def audio_stream(pr):
    for s in pr.get('streams') or ():
        if s.get('codec_type') == 'audio':
            return s
    return None


def _tag(tags, *names):
    """A tag by name, whatever its case: ffprobe's depends on the container."""
    low = {str(k).lower(): v for k, v in (tags or {}).items()}
    for n in names:
        v = str(low.get(n.lower()) or '').strip().strip('\x00').strip()
        if v:
            return v
    return None


def _all_tags(pr):
    """Tags of the container first, then of the video stream: phones write some in one, some in the other."""
    return [(pr.get('format') or {}).get('tags') or {}, (video_stream(pr) or {}).get('tags') or {}]


def rotation(stream):
    """Degrees (0, 90, 180, 270) the picture must be turned clockwise to be upright."""
    deg = None
    for sd in stream.get('side_data_list') or ():
        if 'rotation' in sd:
            try:
                deg = -float(sd['rotation'])  # ffprobe reports the display matrix counterclockwise
            except (TypeError, ValueError):
                pass
    if deg is None:
        try:
            deg = float((stream.get('tags') or {}).get('rotate'))
        except (TypeError, ValueError):
            deg = 0
    return int(round(deg / 90.0)) * 90 % 360


ISO6709 = re.compile(r'^([+-]\d{1,3}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?(?:CRS\w+)?/?$')


def parse_iso6709(text):
    """(lat, lon) from '+46.8083-071.2000+050.000/', or (None, None). Only the decimal-degree form
    phones write; the degrees-minutes forms are not guessed at."""
    m = ISO6709.match(str(text or '').strip())
    if not m:
        return None, None
    lat, lon = float(m.group(1)), float(m.group(2))
    if abs(lat) > 90 or abs(lon) > 180:
        return None, None
    return lat, lon


def _date(pr):
    """'YYYY-MM-DD HH:MM:SS': the local time when the file carries it (the Apple creation date has the
    UTC offset of the place), else the UTC creation_time. A zero date (1970, 0000) is no date."""
    for tags in _all_tags(pr):
        v = _tag(tags, 'com.apple.quicktime.creationdate')
        m = v and re.match(r'^(\d{4})-(\d\d)-(\d\d)[T ](\d\d:\d\d:\d\d)', v)
        if m and m.group(1) > '1971':
            return '%s-%s-%s %s' % m.groups()
    for tags in _all_tags(pr):
        v = _tag(tags, 'creation_time')
        m = v and re.match(r'^(\d{4})-(\d\d)-(\d\d)[T ](\d\d:\d\d:\d\d)', v)
        if m and m.group(1) > '1971':
            return '%s-%s-%s %s' % m.groups()
    return None


def video_meta(pr):
    """What the uploader fills its form with: {date, lat, lon, make, model, serial, artist, width,
    height, duration}. Every key is there; what the file does not say is None. The size is that of the
    upright picture, as the WebM will have it."""
    out = dict(date=_date(pr), lat=None, lon=None, make=None, model=None, serial=None, artist=None,
               width=None, height=None, duration=None)
    for tags in _all_tags(pr):
        if out['lat'] is None:
            out['lat'], out['lon'] = parse_iso6709(_tag(tags, 'com.apple.quicktime.location.ISO6709', 'location'))
        out['make'] = out['make'] or _tag(tags, 'com.apple.quicktime.make', 'make')
        out['model'] = out['model'] or _tag(tags, 'com.apple.quicktime.model', 'model')
    s = video_stream(pr) or {}
    w, h = s.get('width'), s.get('height')
    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
        out['width'], out['height'] = (h, w) if rotation(s) in (90, 270) else (w, h)
    try:
        d = float((pr.get('format') or {}).get('duration') or s.get('duration'))
        out['duration'] = d if d > 0 else None
    except (TypeError, ValueError):
        pass
    return out


def video_preview(path, out, duration=None, pr=None):
    """A JPEG frame about a second in (the first frame of a shorter clip), 1280 px wide at most, written
    to out. Returns True when there is one. ffmpeg turns the picture upright on its own."""
    scale = 'scale=\'min(%d,iw)\':-2' % PREVIEW_WIDTH
    starts = ['1', '0'] if duration is None or duration > 1.5 else ['0']
    v = video_stream(pr) if pr else None
    stream = '0:%d' % v['index'] if v else '0:v:0'  # the real picture, not a cover that comes first
    for ss in starts:
        try:
            r = _run(['ffmpeg', '-hide_banner', '-nostdin', '-y', '-v', 'error', '-ss', ss, '-i', path,
                      '-map', stream, '-frames:v', '1', '-vf', scale, '-q:v', '3', '-f', 'image2', out], 120)
        except subprocess.TimeoutExpired:
            return False
        if r.returncode == 0 and _nonempty(out):
            return True
    return False


def _nonempty(path):
    import os
    return os.path.exists(path) and os.path.getsize(path) > 0


def plan(pr):
    """'copy' when the picture and the sound are already what WebM holds and the picture needs no
    turning, else 'encode'. A turned picture is always encoded: WebM has no display matrix, so a
    copied one would lie on its side."""
    v, a = video_stream(pr), audio_stream(pr)
    if v.get('codec_name') not in WEBM_VIDEO or rotation(v):
        return 'encode'
    if a is not None and a.get('codec_name') not in WEBM_AUDIO:
        return 'encode'
    return 'copy'


def _ten_bit(stream):
    return '10' in str(stream.get('pix_fmt') or '') or str(stream.get('bits_per_raw_sample') or '') == '10'


def ffmpeg_args(src, out, pr, mode):
    """The ffmpeg command line for this plan. Our own choice of settings: constant quality VP9 (crf
    32 with no bitrate cap) and Opus, both free formats Commons takes."""
    v, a = video_stream(pr), audio_stream(pr)
    args = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-v', 'error', '-i', src, '-map', '0:%d' % v['index']]
    if a is not None:
        args += ['-map', '0:%d' % a['index']]
    args += ['-map_metadata', '-1', '-map_chapters', '-1']
    created = None
    for tags in _all_tags(pr):
        created = created or _tag(tags, 'creation_time')
    if created:
        args += ['-metadata', 'creation_time=' + created]  # -map_metadata -1 dropped it: put it back
    if mode == 'copy':
        args += ['-c', 'copy']
    else:
        args += ['-c:v', 'libvpx-vp9', '-b:v', '0', '-crf', '32', '-deadline', 'good', '-cpu-used', '4',
                 '-row-mt', '1', '-tile-columns', '2', '-threads', '3',
                 '-pix_fmt', 'yuv420p10le' if _ten_bit(v) else 'yuv420p']
        if a is None:
            args += ['-an']
        else:
            args += ['-c:a', 'libopus', '-b:a', '128k', '-ar', '48000']
            if int(a.get('channels') or 2) > 2:
                args += ['-ac', '2']  # libopus refuses some surround layouts (5.1 side) that cameras write
    args += ['-fs', str(MAX_OUT), '-f', 'webm', '-progress', 'pipe:1', '-nostats', out]
    return args


def _terminate(proc):
    proc.terminate()
    try:
        proc.wait(KILL_WAIT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _run_ffmpeg(args, out, duration, progress, cancelled, limit):
    """Runs one ffmpeg, reporting the fraction done (0..1) from its -progress lines. Stops it when
    cancelled() turns true, when it takes longer than limit seconds or when the output outgrows MAX_OUT."""
    import os
    err = tempfile.TemporaryFile()
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, text=True)
    lines = queue.Queue()

    def pump():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)
    threading.Thread(target=pump, daemon=True).start()
    began = time.time()
    try:
        while True:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                line = ''
            if line is None:
                break
            if cancelled():
                _terminate(proc)
                raise Cancelled()
            if time.time() - began > limit:
                _terminate(proc)
                raise Stuck('ffmpeg took longer than %d seconds.' % limit)
            if os.path.exists(out) and os.path.getsize(out) > MAX_OUT:
                _terminate(proc)
                raise TooBig('The converted video is over 4 GiB.')
            m = re.match(r'^out_time_us=(\d+)', line)
            if m and duration:
                progress(min(1.0, int(m.group(1)) / 1e6 / duration))
        proc.wait()
        if proc.returncode != 0:
            err.seek(0)
            tail = err.read().decode('utf-8', 'replace').strip().splitlines()[-3:]
            raise RuntimeError('ffmpeg failed: %s' % ' | '.join(tail)[:250])
        if os.path.exists(out) and os.path.getsize(out) >= MAX_OUT:
            raise TooBig('The converted video is over 4 GiB.')  # -fs stopped it at the limit
    finally:
        if proc.poll() is None:
            _terminate(proc)
        err.close()


def time_limit(src, duration):
    """Seconds an encode may take: 30 times the clip, or without a known length 2 seconds per MB of input
    (a 4 GiB file gets about 2.3 hours), and 10 minutes more either way. Only there to end an ffmpeg
    that hangs: a 4K clip in VP9 on three CPUs can take ten times its length, which is not stuck."""
    import os
    if duration:
        return 30 * duration + 600
    try:
        return 2 * os.path.getsize(src) / (1 << 20) + 600
    except OSError:
        return 600


def transcode(src, out, duration, progress, cancelled, pr=None):
    """Writes the WebM of src to out. progress(fraction) is called while ffmpeg runs; cancelled() is
    asked at every progress line (about twice a second) and raises Cancelled. Returns 'copy' or
    'encode', which is what was done. A remux that ffmpeg refuses is tried again as an encode."""
    import os
    pr = pr or probe(src)
    limit = time_limit(src, duration)
    mode = plan(pr)
    if mode == 'copy':
        try:
            _run_ffmpeg(ffmpeg_args(src, out, pr, 'copy'), out, duration, progress, cancelled, limit)
            return 'copy'
        except RuntimeError:
            if os.path.exists(out):
                os.remove(out)
    _run_ffmpeg(ffmpeg_args(src, out, pr, 'encode'), out, duration, progress, cancelled, limit)
    return 'encode'
