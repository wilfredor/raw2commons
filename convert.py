"""The camera-raw converter's shared parts: what the web page (web/app.py) and the continuous job
(converter.py) agree on. They talk only through files: ~/data/convert/<uid>/<id>/job.json plus the
raw, the developed file and the preview. Imports without rawpy or pyexiv2: the webservice has neither (nor ffmpeg: video.py only runs it when asked).
"""
import fcntl
import hashlib
import os
import re
import secrets
import time

import r2c
from video import VIDEO_EXTENSIONS

ROOT = os.path.join(r2c.HOME, 'data', 'convert')
TOKENS = os.path.join(r2c.HOME, 'data', 'tokens.json')  # sha256 of a token -> uid

RAW_EXTENSIONS = ('nef', 'nrw', 'cr2', 'cr3', 'arw', 'srf', 'sr2', 'dng', 'orf', 'rw2', 'pef', 'raf', 'srw',
                  'erf', '3fr', 'iiq')
# format -> extensions its target name may have
TARGETS = {'tiff16': ('tif', 'tiff'), 'tiff8': ('tif', 'tiff'), 'png16': ('png',), 'jpeg': ('jpg', 'jpeg'),
           'webm': ('webm',)}
VIDEO_FORMATS = ('webm',)    # the formats of a video; every other one is a raw's
CHUNK = 16 * 1024 * 1024
SLACK = 64 * 1024            # what a PUT may weigh over a piece (headers of a multipart-less body are none)
MAX_SIZE = 1 << 30           # a raw
MAX_VIDEO_SIZE = 4 << 30     # a video
MAX_OPEN = 6                 # unfinished conversions per user
KEEP = 48 * 3600             # the stash lives 48 h, so does everything here
MAX_TOKENS = 5
IDLE = 3600                  # a job still 'receiving' with no PUT for this long was abandoned (tab closed)
MAX_ATTEMPTS = 2             # times a job may enter 'converting': a raw that kills the process is not retried forever
MAX_TOTAL = 12 << 30         # declared bytes of all unfinished jobs together (disk of the tool)
NAME_MAX = 240

RECEIVING, QUEUED, CONVERTING, STASHING, DONE, FAILED = (
    'receiving', 'queued', 'converting', 'stashing', 'done', 'failed')
OPEN = (RECEIVING, QUEUED, CONVERTING, STASHING)
ID = re.compile(r'^[A-Za-z0-9_-]{16}$')


class ApiError(Exception):
    def __init__(self, code, info, status=400, **extra):
        super().__init__(info)
        self.code, self.info, self.status, self.extra = code, info, status, extra

    def body(self):
        return dict(self.extra, code=self.code, info=self.info)


# ---------------------------------------------------------------- tokens

def _hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _account_path(uid):
    return os.path.join(r2c.user_dir(uid), 'account.json')


def create_token(uid):
    """A new token for this user. Only its sha256 is kept, in account.json and in the index."""
    token = secrets.token_urlsafe(32)
    path = _account_path(uid)
    os.makedirs(os.path.dirname(TOKENS), exist_ok=True)
    with r2c.accounts_locked():
        acc = r2c.load(path, {}, strict=True)
        now = int(time.time())
        kept = list(acc.get('api_tokens') or []) + [{'hash': _hash(token), 'created': now, 'last_used': None}]
        kept.sort(key=lambda t: t.get('created', 0))
        dropped, kept = kept[:-MAX_TOKENS], kept[-MAX_TOKENS:]
        acc['api_tokens'] = kept
        r2c.save(path, acc)
        index = r2c.load(TOKENS, {}, strict=True)
        for t in dropped:
            index.pop(t['hash'], None)
        index[_hash(token)] = uid
        r2c.save(TOKENS, index)
    return token


def verify_token(token):
    """The uid of a live token, or None. The index finds it, account.json decides."""
    if not token or len(token) > 200:
        return None
    h = _hash(token)
    uid = r2c.load(TOKENS, {}).get(h)
    if not uid:
        return None
    path = _account_path(uid)
    acc = r2c.load(path, {})
    row = next((t for t in acc.get('api_tokens') or [] if t.get('hash') == h), None)
    if not row:
        return None
    now = int(time.time())
    if now - (row.get('last_used') or 0) > 3600:  # an hour: this file is also written by the worker's refresh
        with r2c.accounts_locked():
            acc = r2c.load(path, {}, strict=True)  # read again under the lock: never save a stale copy
            for t in acc.get('api_tokens') or []:
                if t.get('hash') == h:
                    t['last_used'] = now
            r2c.save(path, acc)
    return uid


def revoke_token(token):
    h = _hash(token or '')
    with r2c.accounts_locked():
        index = r2c.load(TOKENS, {}, strict=True)
        uid = index.pop(h, None)
        if uid is None:
            return False
        r2c.save(TOKENS, index)
        path = _account_path(uid)
        acc = r2c.load(path, {}, strict=True)
        acc['api_tokens'] = [t for t in acc.get('api_tokens') or [] if t.get('hash') != h]
        r2c.save(path, acc)
    return True


# ---------------------------------------------------------------- jobs

def ext_of(name):
    return name.rsplit('.', 1)[-1].lower() if '.' in name else ''


def kind_of(name):
    """'raw', 'video' or None for a file name."""
    if not isinstance(name, str):
        return None
    e = ext_of(name)
    return 'raw' if e in RAW_EXTENSIONS else 'video' if e in VIDEO_EXTENSIONS else None


def job_dir(uid, job_id):
    if not ID.match(str(job_id)):
        raise ApiError('converter-notfound', 'No such conversion.', 404)
    return os.path.join(ROOT, str(int(uid)), job_id)


def read(jdir):
    return r2c.load(os.path.join(jdir, 'job.json'), None)


def update(jdir, **change):
    """Read, change, write atomically. Only one side writes a job at a time: the web side while it
    is 'receiving', the converter after that (the cancel request is a marker file, not a field)."""
    job = read(jdir) or {}
    job.update(change)
    job['changed'] = int(time.time())
    r2c.save(os.path.join(jdir, 'job.json'), job)
    return job


def cancelled(jdir):
    return os.path.exists(os.path.join(jdir, 'cancel'))


def get_job(uid, job_id):
    """The job, or None when it is gone or its cancellation is pending."""
    jdir = job_dir(uid, job_id)
    job = read(jdir)
    if not job or cancelled(jdir):
        return None
    return job


def user_jobs(uid):
    """(job id, job dir, job) of the user's jobs that are not being cancelled."""
    base = os.path.join(ROOT, str(int(uid)))
    out = []
    for jid in sorted(os.listdir(base)) if os.path.isdir(base) else ():
        jdir = os.path.join(base, jid)
        job = read(jdir)
        if job and not cancelled(jdir):
            out.append((jid, jdir, job))
    return out


def new_job(uid, name, size, fmt, target):
    """Validates the request and creates the job. Raises ApiError."""
    kind = kind_of(name)
    if kind is None:
        raise ApiError('converter-unsupported', 'That is not a camera raw file or a video this converter reads.')
    if fmt not in TARGETS or (fmt in VIDEO_FORMATS) != (kind == 'video'):
        # a video asked for as a TIFF, or a raw as a WebM: neither is a thing this converter makes
        raise ApiError('converter-badrequest', 'Unknown format.' if fmt not in TARGETS else
                       'That format does not go with this kind of file.')
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ApiError('converter-badrequest', 'The size must be a number of bytes.')
    if size > (MAX_VIDEO_SIZE if kind == 'video' else MAX_SIZE):
        raise ApiError('converter-too-big', 'The converter takes %s up to %d GiB.' % (
            'videos' if kind == 'video' else 'files', (MAX_VIDEO_SIZE if kind == 'video' else MAX_SIZE) >> 30), 413)
    if (not isinstance(target, str) or not target or len(target.encode('utf-8')) > NAME_MAX
            or re.search(r'[/\\\x00-\x1f]', target) or ext_of(target) not in TARGETS[fmt]):
        raise ApiError('converter-badrequest', 'The target name must end in %s.' % ' or '.join(
            '.' + e for e in TARGETS[fmt]))
    if sum(1 for _, _, j in user_jobs(uid) if j.get('state') in OPEN) >= MAX_OPEN:
        raise ApiError('converter-busy', 'Too many unfinished conversions. Wait for them to finish or cancel some.',
                       429)
    if size + sum(j.get('size') or 0 for _, j in all_jobs() if j and j.get('state') in OPEN) > MAX_TOTAL:
        raise ApiError('converter-busy', 'The converter is full right now. Try again later.', 429)
    job_id = secrets.token_urlsafe(12)
    jdir = job_dir(uid, job_id)
    os.makedirs(jdir)
    now = int(time.time())
    job = dict(id=job_id, uid=int(uid), name=name[:NAME_MAX], size=size, format=fmt, target=target,
               kind=kind, ext=ext_of(name), state=RECEIVING, received=0, progress=None, filekey=None,
               stashed_size=None, meta=None, error=None, code=None, preview=None, created=now, changed=now)
    r2c.save(os.path.join(jdir, 'job.json'), job)
    return job


def public(job):
    keys = ('id', 'state', 'received', 'size', 'format', 'target', 'progress', 'filekey', 'stashed_size',
            'meta', 'error', 'code')
    return {k: job.get(k) for k in keys}


def append_chunk(uid, job_id, offset, stream, length=None):
    """Writes the body of a PUT at its offset. Returns the job. Raises ApiError 409 when offset is
    not what has arrived (the answer carries 'received' so the client can go on from there).

    The bytes land in raw.part and the file gets its name only when whole: the converter never
    sees a half file. Bytes are counted as they reach the disk, so a connection cut mid-piece still
    leaves a valid offset to resume from."""
    jdir = job_dir(uid, job_id)
    if cancelled(jdir) or not os.path.isdir(jdir):
        raise ApiError('converter-notfound', 'No such conversion.', 404)
    try:
        lock = open(os.path.join(jdir, 'lock'), 'a')
    except FileNotFoundError:  # cancelled while this PUT waited for its turn
        raise ApiError('converter-notfound', 'No such conversion.', 404)
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read(jdir)
        if not job:
            raise ApiError('converter-notfound', 'No such conversion.', 404)
        if job['state'] != RECEIVING:
            raise ApiError('converter-state', 'The file is already here.', 409, received=job['received'],
                           state=job['state'])
        received, size = job['received'], job['size']
        if offset != received:
            raise ApiError('converter-offset', 'Go on from byte %d.' % received, 409, received=received)
        room = size - received
        if length is not None and length > min(room, CHUNK):
            raise ApiError('converter-toolong', 'That piece goes past the end or over 16 MiB.', 413,
                           received=received)
        part = os.path.join(jdir, 'raw.part')
        with open(part, 'ab') as f:
            f.truncate(received)  # bytes written but never counted (a crash) are not part of the file
            f.seek(received)
            got = 0
            try:
                while got <= min(room, CHUNK):
                    block = stream.read(min(1 << 20, min(room, CHUNK) + 1 - got))
                    if not block:
                        break
                    f.write(block)
                    got += len(block)
            finally:
                f.flush()
                if got > min(room, CHUNK):  # more than allowed: forget all of it
                    f.truncate(received)
                    got = 0
                    over = True
                else:
                    over = False
                job = update(jdir, received=received + got)
        if over:
            raise ApiError('converter-toolong', 'That piece goes past the end or over 16 MiB.', 413,
                           received=received)
        if job['received'] == size:
            final = os.path.join(jdir, 'raw.' + job['ext'])
            os.replace(part, final)
            if os.path.getsize(final) != size:
                os.remove(final)
                update(jdir, received=0)
                raise ApiError('converter-offset', 'The file did not arrive whole. Start again at 0.', 409,
                               received=0)
            job = update(jdir, state=QUEUED)
    return job


def request_cancel(uid, job_id):
    """Marks the job as cancelled. A job nobody else is working on is removed at once; otherwise the
    converter notices the marker at its next check and removes it."""
    jdir = job_dir(uid, job_id)
    job = read(jdir)
    if not job or cancelled(jdir):
        return False
    with open(os.path.join(jdir, 'cancel'), 'w'):
        pass
    if job.get('state') == RECEIVING:
        # a PUT may be streaming into this directory: wait for it, it ends with a write to job.json
        with open(os.path.join(jdir, 'lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            remove(jdir)
    elif job.get('state') in (DONE, FAILED):
        remove(jdir)
    return True


def remove(jdir):
    import shutil
    shutil.rmtree(jdir, ignore_errors=True)


def preview_path(uid, job_id):
    return os.path.join(job_dir(uid, job_id), 'preview.jpg')


def all_jobs():
    """(jdir, job) of every job on disk, in no particular order."""
    for uid in sorted(os.listdir(ROOT)) if os.path.isdir(ROOT) else ():
        base = os.path.join(ROOT, uid)
        for jid in sorted(os.listdir(base)) if os.path.isdir(base) else ():
            jdir = os.path.join(base, jid)
            yield jdir, read(jdir)


def next_queued():
    """(jdir, job) of the oldest queued job, or None. Jobs with a cancel marker are removed here."""
    best = None
    for jdir, job in all_jobs():
        if cancelled(jdir):
            if not job or job.get('state') not in (CONVERTING, STASHING):
                remove(jdir)  # nobody is working on it
            continue
        if job and job.get('state') == QUEUED and (best is None or job['created'] < best[1]['created']):
            best = (jdir, job)
    return best


def reset_stuck():
    """A restart leaves jobs half done: they start again from the raw, which is still there."""
    n = 0
    for jdir, job in all_jobs():
        if job and job.get('state') in (CONVERTING, STASHING):
            if (job.get('attempts') or 0) >= MAX_ATTEMPTS:
                # it has already taken the process down once: failing it is the only way out of the loop
                update(jdir, state=FAILED, code='converter-internal',
                       error='The converter stopped while developing this file, probably out of memory.')
                for f in os.listdir(jdir):
                    if f.startswith(('raw.', 'out.')):
                        os.remove(os.path.join(jdir, f))
            elif os.path.exists(os.path.join(jdir, 'raw.' + job['ext'])):
                update(jdir, state=QUEUED, progress=None, error=None, code=None)
                n += 1
            else:
                update(jdir, state=FAILED, code='converter-internal', error='The converter restarted.')
    return n


def cleanup(now=None):
    """Removes jobs older than 48 h (the stash they point to is gone by then) and the leftovers of
    jobs without a job.json. Returns how many it removed."""
    now = now if now is not None else time.time()
    n = 0
    for jdir, job in all_jobs():
        born = job.get('created') if job else None
        if born is None:
            try:
                born = os.path.getmtime(jdir)
            except OSError:
                continue
        idle = (job and job.get('state') == RECEIVING and now - (job.get('changed') or born) > IDLE)
        if now - born > KEEP or idle:
            remove(jdir)
            n += 1
    return n
