"""The converter, a continuous Toolforge job beside worker.py: takes the camera raw files and the videos
the Commons batch uploader sent to the web page (see convert.py), develops or transcodes them (raw to
TIFF, PNG or JPEG; video to WebM, see video.py), puts the result in the
user's own upload stash and leaves the filekey in the job for the uploader to publish.

It has its own memory and never touches ~/work or the files of worker.py, so a restart of one does
not interrupt the other.
"""
import os
import sys
import time
import traceback

import convert
import r2c
import video

HERE = os.path.dirname(os.path.abspath(__file__))
CODE = [os.path.join(HERE, f) for f in ('converter.py', 'r2c.py', 'convert.py', 'video.py')]
PAUSE = 2
CLEAN_EVERY = 3600


class Cancelled(Exception):
    pass


def check(jdir):
    """Between steps: a cancelled job (the DELETE of the uploader) stops here."""
    if convert.cancelled(jdir):
        raise Cancelled()


def failure(e, step):
    """(code, info) the uploader shows for an exception raised in this step."""
    if isinstance(e, r2c.NeedsLogin) or 'mwoauth' in str(e):
        return 'converter-needs-login', 'Sign in to the tool again.'
    if isinstance(e, video.BadVideo):
        return 'converter-badvideo', 'The video could not be read (%s).' % (str(e) or type(e).__name__)
    # LibRaw says what it could not read with its own exception classes
    if step != 'stash' and (type(e).__module__.split('.')[0] == 'rawpy' or type(e).__name__.startswith('LibRaw')):
        return 'converter-badraw', 'The camera raw file could not be read (%s).' % (str(e) or type(e).__name__)
    if isinstance(e, video.Stuck):
        return 'converter-internal', 'The video took too long to convert (%s).' % e
    if isinstance(e, video.TooBig):
        return 'converter-internal', 'The converted video is over 4 GiB, more than Commons takes.'
    if step == 'stash':
        return 'converter-stash', str(e)[:300]  # Commons' own code and words, retryable
    return 'converter-internal', ('%s: %s' % (type(e).__name__, e))[:300]


def develop_raw(jdir, job, raw, out):
    prev = r2c.raw_preview(raw)
    if prev:
        with open(os.path.join(jdir, 'preview.jpg'), 'wb') as f:
            f.write(prev)
    convert.update(jdir, preview=bool(prev), progress=0.05)
    check(jdir)
    # The date and the place are known before the picture is: the uploader fills its form from them
    meta = r2c.raw_meta(raw)
    convert.update(jdir, meta=meta)
    check(jdir)
    w, h = r2c.develop(raw, out, job['format'])
    meta = dict(meta, width=w, height=h)
    convert.update(jdir, meta=meta, progress=0.5)
    check(jdir)


def develop_video(jdir, job, src, out):
    """Probe, preview, then ffmpeg; the progress of ffmpeg fills 0.05 to 0.5 of the job, as the
    development of a raw does, and the stash the other half."""
    pr = video.probe(src)  # raises BadVideo: not retryable, the file is what is wrong
    meta = video.video_meta(pr)
    ok = video.video_preview(src, os.path.join(jdir, 'preview.jpg'), meta['duration'], pr)
    convert.update(jdir, preview=ok, meta=meta, progress=0.05)
    check(jdir)
    last = [0.05]

    def progress(frac):
        p = round(0.05 + 0.45 * frac, 2)
        if p >= last[0] + 0.01:  # ffmpeg reports twice a second: do not rewrite job.json that often
            last[0] = p
            convert.update(jdir, progress=p)
    video.transcode(src, out, meta['duration'], progress, lambda: convert.cancelled(jdir), pr)
    convert.update(jdir, progress=0.5)
    check(jdir)


def convert_one(jdir, job):
    """Develops and stashes one job. Always removes the raw and the developed file at the end."""
    raw = os.path.join(jdir, 'raw.' + job['ext'])
    out = os.path.join(jdir, 'out' + os.path.splitext(job['target'])[1].lower())
    uid = job['uid']
    step = 'develop'
    try:
        convert.update(jdir, state=convert.CONVERTING, progress=0.02, error=None, code=None,
                       attempts=(job.get('attempts') or 0) + 1)
        check(jdir)
        if job.get('kind') == 'video':
            develop_video(jdir, job, raw, out)
        else:
            develop_raw(jdir, job, raw, out)
        convert.update(jdir, state=convert.STASHING)
        step = 'stash'
        c = r2c.Commons(r2c.Account(r2c.user_dir(uid)))

        def progress(done, total):
            check(jdir)
            convert.update(jdir, progress=round(0.5 + 0.5 * done / total, 3))

        key, size = c.stash(out, job['target'], progress=progress)
        check(jdir)
        convert.update(jdir, state=convert.DONE, progress=1, filekey=key, stashed_size=size)
        print('done', job['id'], job['target'], size, flush=True)
    except (Cancelled, video.Cancelled):
        print('cancelled', job['id'], flush=True)
        convert.remove(jdir)
        return
    except Exception as e:
        code, info = failure(e, step)
        print('failed', job['id'], code, info, flush=True)
        if code == 'converter-internal':
            traceback.print_exc()
        if os.path.isdir(jdir):
            convert.update(jdir, state=convert.FAILED, code=code, error=info)
    finally:
        for p in (raw, out):
            if os.path.exists(p):
                os.remove(p)


def main():
    os.makedirs(convert.ROOT, exist_ok=True)
    code = {f: os.path.getmtime(f) for f in CODE if os.path.exists(f)}
    convert.reset_stuck()
    convert.cleanup()
    cleaned = time.time()
    while True:
        try:
            got = convert.next_queued()
            if got:
                convert_one(*got)
        except Exception:
            traceback.print_exc()
            got = None
        if time.time() - cleaned > CLEAN_EVERY:
            cleaned = time.time()
            try:
                convert.cleanup()
            except Exception:
                traceback.print_exc()
        if not got:
            time.sleep(PAUSE)
        if any(os.path.exists(f) and os.path.getmtime(f) != t for f, t in code.items()):
            print('new code, exiting so the job starts again with it', flush=True)
            return


if __name__ == '__main__':
    sys.exit(main())
