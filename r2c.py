"""raw2commons: the shared parts of the page and the worker.

A photographer's camera raw files at Internet Archive are matched to the JPGs they uploaded to
Commons themselves (camera serial number, time of the shot and its fraction of a second, all read
from the EXIF), then each raw is developed without any edit and uploaded next to its JPG,
with the JPG's description, under the photographer's own account (OAuth).
"""
import contextlib
import fcntl
import io
import json
import os
import re
import tempfile
import time
import urllib.parse

import requests

# The tool's home. On the build image of Toolforge ~ is the container's, not the tool's: the data
# (users, tokens, jobs, oauth.cnf) lives in TOOL_DATA_DIR, which the old environment also set to the home.
HOME = os.environ.get('TOOL_DATA_DIR') or os.path.expanduser('~')
DATA = os.path.join(HOME, 'data', 'users')
API = 'https://commons.wikimedia.org/w/api.php'
META = 'https://meta.wikimedia.org/w/rest.php/oauth2/'
AGENT = 'raw2commons/1.0 (https://raw2commons.toolforge.org; User:Wilfredor)'
RAW_TYPES = ('nef', 'nrw', 'cr2', 'arw', 'srf', 'sr2', 'dng', 'orf', 'rw2', 'pef', 'raf', 'srw', 'erf', '3fr', 'iiq')
HEAD = 262144          # the EXIF of a raw file sits in its first bytes
CHUNK = 20 * 1024 * 1024
ASYNC_OVER = 100 * 1024 * 1024  # a stash bigger than this is assembled by Commons in the background
POLL_WAIT = 5
# format -> (extension, bits per channel)
FORMATS = {'tiff16': ('.tif', 16), 'tiff8': ('.tif', 8), 'png16': ('.png', 16), 'jpeg': ('.jpg', 8)}
SUFFIX = ' (original raw).tif'
TRACKING = 'Unedited originals uploaded with raw2commons'
SETTLED = ('uploaded', 'exists', 'gone', 'skipped')
STARS = 5              # the rating of a photograph that is to go to Commons, unless its user chose another
# LibRaw makes the picture brighter until this part of it is white. Its default, a hundredth, burns the
# highlights of every photograph, also when the sensor had kept them. A few pixels are let go: the hot ones.
WHITE = 0.00001
HOW = 'camera white balance, brightness set not to burn the highlights'
DEVELOPED = 'Developed with LibRaw (%s, no other adjustment)' % HOW  # says that a page is ours
# Said on the page of a TIFF that carries the sensor data (rawtiff.py), and looked for there by links.py.
INSIDE = ("This file also contains the unprocessed data of the camera's sensor: download it, change its extension "
          "from ''.tif'' to ''.dng'' and it opens as a camera raw file.")
STARRED_FORMATS = {'both': 'A JPG and a 16-bit TIFF', 'jpg': 'Only a JPG'}
LICENSES = {'cc-zero': 'CC0', 'cc-by-4.0': 'CC BY 4.0', 'cc-by-sa-4.0': 'CC BY-SA 4.0'}

# What a promoted or queued JPG carries that the unedited original has not earned.
DROP_TEMPLATES = re.compile(
    r'\{\{\s*(QualityImage|Quality image|Assessments|Featured picture|FP|FPC|VI|Valued image|'
    r'Picture of the day|POTD)\b[^{}]*(\{\{[^{}]*\}\}[^{}]*)*\}\}\n?', re.I)
DROP_CATEGORIES = re.compile(
    r'\[\[\s*Category\s*:\s*[^\]]*(Quality images|Featured pictures|Valued images|'
    r'Next (QI|VI|FP) Nominations|Pictures of the day|POTD)[^\]]*\]\]\n?', re.I)

os.umask(0o077)  # tokens and lists are read by this tool only


# ---------------------------------------------------------------- storage

def user_dir(uid):
    d = os.path.join(DATA, str(uid))
    os.makedirs(d, exist_ok=True)
    return d


def load(path, default, strict=False):
    """strict: a file that exists but does not parse raises instead of reading as the default, for
    the files a read-modify-write would otherwise overwrite with a near-empty copy."""
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        if strict:
            raise
        return default


def save(path, data):
    # A name of its own: several threads and processes write account.json and tokens.json, and a
    # shared '.tmp' lets two writers truncate each other's half-written file.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.', prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


@contextlib.contextmanager
def accounts_locked():
    """One lock for every read-modify-write of an account.json or tokens.json (web threads, uwsgi
    processes and the converter's OAuth refresh). A single lock, so no order can deadlock."""
    # Beside users/, not in it: worker.py takes every entry of users/ for a user's directory.
    base = os.path.dirname(DATA)
    os.makedirs(base, exist_ok=True)
    with open(os.path.join(base, 'accounts.lock'), 'a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def update_job(udir, **change):
    path = os.path.join(udir, 'job.json')
    job = load(path, {})
    job.update(change)
    job['changed'] = int(time.time())
    save(path, job)
    return job


def log(udir, *parts):
    line = time.strftime('%Y-%m-%d %H:%M:%S ') + ' '.join(str(p) for p in parts)
    print(os.path.basename(udir), line, flush=True)
    with open(os.path.join(udir, 'log.txt'), 'a') as f:
        f.write(line + '\n')


# ---------------------------------------------------------------- OAuth 2 on Meta

def oauth_config():
    got = {}
    text = open(os.path.join(HOME, 'oauth.cnf'), encoding='utf-8').read()
    for k in ('client_id', 'client_secret'):
        m = re.search(k + r'\s*=\s*(\S+)', text)
        if m:
            got[k] = m.group(1)
    return got


def token_request(**params):
    cfg = oauth_config()
    params.update(client_id=cfg['client_id'], client_secret=cfg['client_secret'])
    r = requests.post(META + 'access_token', data=params, headers={'User-Agent': AGENT}, timeout=60)
    r.raise_for_status()
    t = r.json()
    t['expires_at'] = int(time.time()) + int(t.get('expires_in', 3600)) - 120
    return t


class NeedsLogin(Exception):
    pass


class Account:
    """The OAuth tokens of one user, refreshed when they run out."""

    def __init__(self, udir):
        self.path = os.path.join(udir, 'account.json')
        self.data = load(self.path, {})

    def token(self, force=False):
        if not self.data.get('access_token'):
            raise NeedsLogin('not signed in')
        if force or time.time() > self.data.get('expires_at', 0):
            try:
                t = token_request(grant_type='refresh_token', refresh_token=self.data['refresh_token'])
            except Exception as e:
                raise NeedsLogin('the sign-in has expired (%s)' % e)
            # Read again before writing: the web side adds api_tokens to this file meanwhile and a
            # save of the copy loaded at start would silently drop them.
            with accounts_locked():
                self.data = dict(load(self.path, {}, strict=True), access_token=t['access_token'],
                                 expires_at=t['expires_at'],
                                 refresh_token=t.get('refresh_token', self.data['refresh_token']))
                save(self.path, self.data)
        return self.data['access_token']


# ---------------------------------------------------------------- Commons

class Commons:
    def __init__(self, account=None):
        self.s = requests.Session()
        self.s.headers['User-Agent'] = AGENT
        self.account = account
        self.csrf = None

    def _auth(self, force=False):
        if self.account:
            self.s.headers['Authorization'] = 'Bearer ' + self.account.token(force)

    def call(self, method, **params):
        params.update(format='json', formatversion=2, maxlag=5)
        files = params.pop('_files', None)
        refreshed = False
        for attempt in range(8):
            self._auth()
            if method == 'GET':
                r = self.s.get(API, params=params, timeout=120)
            else:
                r = self.s.post(API, data=params, files=files, timeout=900)
            if r.status_code == 429 or (r.ok and '"maxlag"' in r.text[:300]):
                time.sleep(min(int(r.headers.get('Retry-After', '30') or 30), 300))
                continue
            if r.status_code >= 500 and method == 'GET':
                time.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            data = r.json()
            err = data.get('error')
            if err and err.get('code', '').startswith('mwoauth') and not refreshed and self.account:
                self._auth(force=True)
                refreshed = True
                continue
            if err and err.get('code') == 'badtoken' and 'token' in params:
                self.csrf = None
                params['token'] = self.token()
                continue
            if err:
                raise RuntimeError('%s: %s' % (err.get('code'), err.get('info')))
            return data
        raise RuntimeError('Commons kept asking to wait')

    def token(self):
        if not self.csrf:
            self.csrf = self.call('GET', action='query', meta='tokens')['query']['tokens']['csrftoken']
        return self.csrf

    def page(self, title):
        """(title, wikitext, width, height, uploader) as the file is now, following a rename."""
        d = self.call('GET', action='query', titles=title, redirects=1, prop='revisions|imageinfo',
                      rvprop='content', rvslots='main', iiprop='size|user', iilimit=1)
        p = d['query']['pages'][0]
        if p.get('missing') or 'revisions' not in p:
            return None
        ii = (p.get('imageinfo') or [{}])[0]
        return (p['title'], p['revisions'][0]['slots']['main']['content'], ii.get('width'),
                ii.get('height'), ii.get('user'))

    def exists(self, title):
        d = self.call('GET', action='query', titles=title)
        return not d['query']['pages'][0].get('missing')

    def uploads(self, user, progress=None):
        """The user's own JPG uploads, with the EXIF Commons keeps of them."""
        p = dict(action='query', list='allimages', aiuser=user, aisort='timestamp', ailimit=500,
                 aiprop='commonmetadata|mime')
        n = 0
        while True:
            d = self.call('GET', **p)
            for x in d['query']['allimages']:
                n += 1
                if x.get('mime') != 'image/jpeg':
                    continue
                md = {m['name']: m['value'] for m in (x.get('commonmetadata') or [])
                      if not isinstance(m['value'], (list, dict))}
                yield {'title': x['title'], 'dto': md.get('DateTimeOriginal'),
                       'sub': str(md.get('SubSecTimeOriginal') or ''), 'serial': str(md.get('SerialNumber') or ''),
                       'model': md.get('Model')}
            if progress:
                progress(n)
            if 'continue' not in d:
                break
            p.update(d['continue'])

    def stash(self, path, name, progress=None, chunk_size=None):
        """Puts a file into the user's own upload stash and returns (filekey, size) of what Commons holds.

        Every chunk carries ignorewarnings=1: without it Commons answers a warning (a name taken, a
        duplicate) with a new filekey that holds only the first chunk. The warnings are weighed when
        the uploader publishes the filekey. The size Commons reports is checked against the file, so
        a truncated stash never reaches the user.
        """
        chunk_size = chunk_size or CHUNK
        size = os.path.getsize(path)
        key, offset, r = None, 0, {}
        with open(path, 'rb') as f:
            while offset < size:
                chunk = f.read(chunk_size)
                last = offset + len(chunk) >= size
                params = dict(action='upload', stash=1, ignorewarnings=1, filename=name, filesize=size,
                              offset=offset, token=self.token())
                if last and size > ASYNC_OVER:
                    params['async'] = 1  # assembling a big file takes longer than a request may
                if key:
                    params['filekey'] = key
                params['_files'] = {'chunk': ('chunk.bin', chunk, 'application/octet-stream')}
                r = self.call('POST', **params)['upload']
                if r.get('result') not in ('Continue', 'Success', 'Poll'):
                    raise RuntimeError('chunk refused: %s' % json.dumps(r)[:300])
                key = r.get('filekey') or key
                offset += len(chunk)
                if progress:
                    progress(offset, size)
        if not key:
            raise RuntimeError('nothing to stash')
        polls = 0
        while r.get('result') == 'Poll':
            polls += 1
            if polls > 360:
                raise RuntimeError('Commons did not finish assembling the file')
            time.sleep(POLL_WAIT)
            r = self.call('POST', action='upload', checkstatus=1, filekey=key, token=self.token())['upload']
            key = r.get('filekey') or key
        if r.get('result') != 'Success':
            raise RuntimeError('the stash did not finish: %s' % json.dumps(r)[:300])
        d = self.call('GET', action='query', prop='stashimageinfo', siifilekey=key, siiprop='size')
        info = (d.get('query', {}).get('stashimageinfo') or [{}])[0]
        if int(info.get('size') or 0) != size:
            raise RuntimeError('the stash holds %s bytes, not %d' % (info.get('size'), size))
        return key, size

    def upload(self, path, name, text, comment, overwrite=False):
        size = os.path.getsize(path)
        key, offset = None, 0
        with open(path, 'rb') as f:
            while offset < size:
                chunk = f.read(CHUNK)
                # No ignorewarnings: its warnings (a duplicate, a name taken) are what stops a wrong upload.
                params = dict(action='upload', stash=1, filename=name, filesize=size, offset=offset,
                              token=self.token())
                if overwrite:
                    # Chunks only go to the stash; the warnings are weighed when the file is published.
                    params['ignorewarnings'] = 1
                if key:
                    params['filekey'] = key
                params['_files'] = {'chunk': ('chunk.bin', chunk, 'application/octet-stream')}
                r = self.call('POST', **params)['upload']
                if r.get('result') not in ('Continue', 'Success'):
                    raise RuntimeError('chunk refused: %s' % json.dumps(r)[:300])
                key = r['filekey']
                offset += len(chunk)
        r = self.call('POST', action='upload', filename=name, filekey=key, text=text, comment=comment,
                      token=self.token())['upload']
        if r.get('result') == 'Warning' and overwrite and 'nochange' in (r.get('warnings') or {}):
            return r  # its latest version is this very file: an earlier try got there, its answer did not get back
        if r.get('result') == 'Warning' and overwrite and set(r.get('warnings') or {}) == {'exists'}:
            # A new version of a file this tool made: the name being taken is the point.
            r = self.call('POST', action='upload', filename=name, filekey=r.get('filekey', key), text=text,
                          comment=comment, ignorewarnings=1, token=self.token())['upload']
        if r.get('result') == 'Warning':
            raise RuntimeError('Commons warns: %s' % json.dumps(r.get('warnings'))[:300])
        if r.get('result') != 'Success':
            raise RuntimeError('the upload did not finish: %s' % json.dumps(r)[:300])
        return r


# ---------------------------------------------------------------- Internet Archive

IA = requests.Session()
IA.headers['User-Agent'] = AGENT


def ia_get(url, **kw):
    for attempt in range(5):
        try:
            r = IA.get(url, timeout=120, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                raise RuntimeError('HTTP %d' % r.status_code)
            r.raise_for_status()
            return r
        except Exception:
            if attempt == 4:
                raise
            time.sleep(5 * (attempt + 1))


def ia_items(screenname):
    """The identifiers of the items an Internet Archive account uploaded."""
    name = '@' + screenname.lstrip('@').lower()  # the address of an account is in lower case
    out, page = [], 1
    while True:
        r = IA.get('https://archive.org/services/search/beta/page_production/', timeout=120, params={
            'user_query': '', 'page_type': 'account_details', 'page_target': name,
            'hits_per_page': 100, 'page': page})
        if r.status_code in (400, 404):
            raise RuntimeError('Internet Archive has no account %s' % name)
        r.raise_for_status()
        hits = r.json().get('response', {}).get('body', {}).get('page_elements', {}) \
            .get('uploads', {}).get('hits', {})
        got = [h['fields']['identifier'] for h in hits.get('hits', [])]
        out += got
        if not got or len(out) >= hits.get('total', 0):
            return out
        page += 1


def ia_raws(item):
    files = ia_get('https://archive.org/metadata/%s/files' % item).json().get('result', [])
    return [{'item': item, 'name': f['name'], 'md5': f.get('md5'), 'size': int(f.get('size') or 0),
             'mtime': int(float(f.get('mtime') or 0))}  # when it was uploaded, not when it was taken
            for f in files if f.get('source') == 'original'
            and f['name'].rsplit('.', 1)[-1].lower() in RAW_TYPES]


def ia_url(item, name):
    return 'https://archive.org/download/%s/%s' % (item, urllib.parse.quote(name))


def raw_stars(data):
    """The rating given in the camera, from the XMP at the start of a raw file: 0 to 5, or -1 for a
    rejected photograph. 0 when there is none."""
    m = re.search(rb'<xmp:Rating>\s*(-?\d)\s*</xmp:Rating>|\bxmp:Rating\s*=\s*["\'](-?\d)["\']', data)
    return int(m.group(1) or m.group(2)) if m else 0


def raw_exif(item, name):
    """Serial number, time of the shot and its fraction, and rating, from the first bytes of a raw file."""
    return read_head(ia_get(ia_url(item, name), headers={'Range': 'bytes=0-%d' % (HEAD - 1)}).content[:HEAD])


def read_head(data):
    """The same, from those bytes."""
    import exifread
    tags = exifread.process_file(io.BytesIO(data), details=False)
    serial = str(tags.get('EXIF BodySerialNumber') or '').strip()
    if not serial:
        tags = exifread.process_file(io.BytesIO(data), details=True)
        serial = str(tags.get('EXIF BodySerialNumber') or tags.get('MakerNote SerialNumber') or '').strip()
    dto = str(tags.get('EXIF DateTimeOriginal') or tags.get('Image DateTimeOriginal') or '').strip()
    return {'serial': serial, 'dto': dto, 'sub': str(tags.get('EXIF SubSecTimeOriginal') or '').strip(),
            'model': str(tags.get('Image Model') or '').strip(), 'stars': raw_stars(data)}


def shot(r):
    """What tells one shot from every other: two copies of its raw, also with another rating, share this."""
    return '%s|%s|%s' % (r.get('serial'), r.get('dto'),
                         r['sub'] if frac(r.get('sub')) is not None else stem(r.get('name')))


def stem(name):
    """'day/DSC_0001-2.NEF' -> 'DSC_0001': the -2 is given to a second file of the same name."""
    return re.sub(r'-\d+$', '', os.path.splitext(os.path.basename(name or ''))[0])


def frac(sub):
    sub = re.sub(r'\D', '', sub or '')
    return float('0.' + sub) if sub and set(sub) != {'0'} else None


def match(raws, uploads):
    """JPGs with exactly one raw: same camera, same second, same fraction of a second.

    Commons keeps the fraction with 3 digits and the camera writes 2, so they are compared as
    numbers. Without a fraction on both sides there is no match: within one second a camera takes
    many frames, and only the fraction tells them apart.
    """
    by_time = {}
    for r in raws:
        if r.get('dto') and r.get('serial') and frac(r.get('sub')) is not None:
            by_time.setdefault((r['serial'], r['dto']), []).append(r)
    out, seen = [], set()
    for u in uploads:
        f = frac(u.get('sub'))
        if not u.get('dto') or not u.get('serial') or f is None:
            continue
        c = [r for r in by_time.get((u['serial'], u['dto']), []) if abs(frac(r['sub']) - f) <= 0.011]
        if len({r['md5'] or r['name'] for r in c}) != 1:
            continue  # none, or several different frames: a panorama, a stack, a burst
        r = sorted(c, key=lambda r: r['item'])[0]
        if u['title'] in seen:
            continue
        seen.add(u['title'])
        out.append({'title': u['title'], 'item': r['item'], 'raw': r['name'], 'mb': r['size'] >> 20,
                    'shot': shot(r)})
    return out


# ---------------------------------------------------------------- photographs starred in the camera

def settings(udir):
    """{'starred': bool, 'since': when it was turned on, 'ia_user', 'category', 'license', 'stars': 1 to 5,
    'formats': a key of STARRED_FORMATS}. Every user has their own. Off unless asked for, and only for the Internet Archive account it was turned on for."""
    conf = load(os.path.join(udir, 'settings.json'), {})
    if conf.get('starred') and conf.get('ia_user') != load(os.path.join(udir, 'job.json'), {}).get('ia_user'):
        conf['starred'] = False
    return conf


def allowed(row, conf):
    """False for a starred photograph queued before the user turned this off, or off and on again."""
    return not row.get('new') or bool(conf.get('starred')
                                      and (row.get('begun') or row.get('mtime', 0) >= conf.get('since', 0)))


def begun(m):
    """True for an entry of starred.json whose JPG is public and that is not finished: its TIFF is missing."""
    return 'jpg' in m and not {'tif', 'done', 'gone', 'matched', 'skipped'} & set(m)


def candidates(raws, made, since, stars=STARS):
    """The starred raws still to publish: those whose newest copy has exactly those stars and reached Internet
    Archive after the user turned this on. What was there before stays as it is, whatever its rating.
    Those begun are finished whatever was chosen since: their JPG is public already."""
    newest, unknown = {}, set()
    for r in raws:
        if 'stars' in r:
            old = newest.get(shot(r))
            # At the same time, the lower rating wins: leaving one out is harmless.
            if not old or (r['mtime'], -r['stars']) > (old['mtime'], -old['stars']):
                newest[shot(r)] = r
        elif r['mtime'] >= since:
            unknown.add(stem(r['name']))  # not read yet: it may be the same shot without its stars
    on = since != float('inf')
    return [r for s, r in newest.items()
            if (r['stars'] == stars and r['mtime'] >= since or on and begun(made.get(s, {})))
            and stem(r['name']) not in unknown and not {'tif', 'done', 'gone', 'matched', 'skipped'} & set(made.get(s, {}))]


def own_cameras(c, serials, uploads, user):
    """Those of the serial numbers that are of the user's cameras: a photograph from it is on Commons as
    their own work. What they copied there from someone else does not count."""
    out = set()
    for s in serials:
        for u in [u for u in uploads if u.get('serial') == s][:10]:
            page = c.page(u['title'])
            if page and page[4] == user and own_work(page[1]):
                out.add(s)
                break
    return out


def starred(raws, uploads, made, since, user, cameras, stars=STARS):
    """(rows to upload, those left out and why, shots whose JPG is on Commons) for the starred raws.

    The name of an Internet Archive account is only typed in, so the camera must be one of the user's:
    this is what keeps someone else's raws out.
    """
    titles = {u['title'] for u in uploads}
    there = {}
    for u in uploads:
        there.setdefault((u.get('serial') or '', u.get('dto')), []).append(frac(u.get('sub')))
    rows, out, matched = [], [], []
    for r in sorted(candidates(raws, made, since, stars), key=lambda r: (r.get('dto') or '', r['name'], r['item'])):
        f, m = frac(r.get('sub')), made.get(shot(r), {})
        # Begun, and its TIFF is missing. 'pending' alone says that the upload was tried, not that it worked.
        title = m.get('jpg') or (m['pending'] if m.get('pending') in titles else None)
        why = None
        if title:
            pass
        elif not r.get('serial') or not r.get('dto'):
            why = 'its EXIF has no camera serial number or no time'
        elif r['serial'] not in cameras:
            why = 'no photograph of your own on Commons comes from this camera (serial number %s)' % r['serial']
        else:
            same = there.get((r['serial'], r['dto']), [])
            if f is not None and any(o is not None and abs(o - f) <= 0.011 for o in same):
                matched.append(shot(r))  # it waits for the button, like any other JPG
                continue
            if same and (f is None or None in same):
                why = 'a photograph of the same second is on Commons and it cannot be told whether it is this one'
            elif any(f is None or o is None or abs(o - f) <= 0.011 for o in there.get(('', r['dto']), [])):
                why = 'a photograph taken at the same time is on Commons, without the serial number of its camera'
        if why:
            out.append({'item': r['item'], 'raw': r['name'], 'why': why})
            continue
        rows.append({'title': title or starred_title(user, r), 'item': r['item'], 'raw': r['name'],
                     'mb': r['size'] >> 20, 'shot': shot(r), 'mtime': r['mtime'], 'new': True})
        if begun(m):
            rows[-1]['begun'] = True
    return rows, out, matched


def starred_title(user, r):
    """A name that is accepted and unique; the photographer gives it a real one later. The time has no
    colons, which a file name may not have."""
    day, _, clock = r['dto'].partition(' ')
    stem = re.sub(r'[\x00-\x1f#<>\[\]|{}:/\\_~%&+?]+', ' ', os.path.splitext(os.path.basename(r['name']))[0])
    return 'File:Photograph by %s, %s %s (%s).jpg' % (
        user, day.replace(':', '-'), clock.replace(':', '-'), ' '.join(stem.split()))


def gallery(title, caption):
    return '<gallery>\n%s|%s\n</gallery>' % (title, caption)


def tiff_gallery(jpg_title):
    return gallery(target(jpg_title), 'The same photograph as a 16-bit TIFF')


def starred_page(user, row, date, camera, category, license, tif=False, alone=False, inside=False):
    """The page of the JPG, or of its TIFF, of a starred raw. It says what is still to be written.
    alone: there is no TIFF. inside: the TIFF carries the sensor data."""
    other = '' if alone else gallery(row['title'], 'The same photograph as a JPG') if tif else \
        tiff_gallery(row['title'])
    source = ('{{own}}. ' + DEVELOPED + ' from the unprocessed '
              "raw file as %s recorded it: '''[%s %s]''' at the Internet Archive "
              '([https://archive.org/details/%s item %s]).') % (
        ('the ' + camera) if camera else 'the camera', ia_url(row['item'], row['raw']), row['raw'],
        row['item'], row['item'])
    if tif and inside:
        source += ' ' + INSIDE
    text = ('=={{int:filedesc}}==\n{{Information\n'
            '|description={{en|1=Photograph taken%s. Uploaded automatically: its name, description and '
            'categories are still to be written.}}\n|date=%s\n|source=%s\n|author=[[User:%s|%s]]\n|permission=\n'
            '|other versions=%s\n}}\n\n'
            '=={{int:license-header}}==\n{{self|%s}}\n\n[[Category:%s]]\n') % (
        (' with a ' + camera) if camera else '', date or '', source, user, user, other, license, category)
    return text + ('[[Category:%s]]\n' % TRACKING if tif else '')


# ---------------------------------------------------------------- the file itself

def develop(raw_path, out_path, fmt='tiff16', bits=None, keep_raw=False):
    """Develops a raw file (camera white balance, as bright as the highlights allow) into tiff16, tiff8, png16 or jpeg
    (quality 95) with the camera EXIF; returns (width, height). bits=8 or 16 is the older way of
    asking for a TIFF and still works, also as the third positional argument.
    keep_raw: a tiff16 also carries the values of the sensor (see rawtiff.py) when the raw allows it;
    rawtiff.has_raw() says whether it did."""
    import rawpy
    if isinstance(fmt, int):
        fmt, bits = 'tiff16', fmt
    if bits is not None:
        fmt = 'tiff8' if int(bits) == 8 else 'tiff16'
    if fmt not in FORMATS:
        raise ValueError('unknown format %r' % (fmt,))
    inside = None
    with rawpy.imread(raw_path) as raw:
        if keep_raw and fmt == 'tiff16':
            import rawtiff
            inside = rawtiff.sensor(raw)
        rgb = raw.postprocess(use_camera_wb=True, output_bps=16, auto_bright_thr=WHITE)
    if FORMATS[fmt][1] == 8:
        # Rounded, not cut: a shift alone makes every picture a little darker.
        # Done in uint16 (>>8 is at most 255, so the sum is at most 256): a uint32 copy of a 60 MP
        # picture costs several times its size and the converter has 2 GiB.
        rgb = ((rgb >> 8) + ((rgb >> 7) & 1)).clip(0, 255).astype('uint8')
    if inside:
        try:
            rawtiff.write(out_path, rgb, inside, raw_meta(raw_path, rgb.shape[1::-1])['model'])
            copy_exif(raw_path, out_path)
            if rawtiff.intact(out_path, inside):
                return rgb.shape[1], rgb.shape[0]
            print('the sensor data did not come back equal, left out:', raw_path, flush=True)
        except Exception as e:
            print('the sensor data was left out of %s: %s: %s' % (raw_path, type(e).__name__, e), flush=True)
    if fmt in ('tiff16', 'tiff8'):
        import tifffile
        tifffile.imwrite(out_path, rgb, compression='zlib', predictor=2, photometric='rgb', metadata=None)
    elif fmt == 'png16':
        import imagecodecs
        with open(out_path, 'wb') as f:
            f.write(imagecodecs.png_encode(rgb))
    else:
        import imagecodecs
        with open(out_path, 'wb') as f:
            f.write(imagecodecs.jpeg8_encode(rgb, level=95))
    copy_exif(raw_path, out_path)
    return rgb.shape[1], rgb.shape[0]


# What the camera wrote that still holds for the developed picture. Not the maker notes, the
# thumbnails or the layout of the raw, and not its orientation: LibRaw has already turned it.
EXIF_IMAGE = ('Make', 'Model', 'Artist', 'Copyright', 'DateTime')


def read_exif(path):
    """The EXIF of a raw file. pyexiv2 turns what Exiv2 only logs into an exception, and it logs maker
    notes it cannot follow (Sony's inside a DNG): the rest of the EXIF is still good."""
    import pyexiv2
    pyexiv2.set_log_level(4)
    try:
        with pyexiv2.Image(path) as src:
            return src.read_exif()
    finally:
        pyexiv2.set_log_level(2)


def copy_exif(raw_path, out_path):
    import pyexiv2
    import rawpy
    exif = read_exif(raw_path)
    keep = {}
    for k, v in exif.items():
        _, group, tag = k.split('.', 2)
        if (group == 'Photo' and tag not in ('MakerNote', 'CFAPattern')) or group == 'GPSInfo' \
                or (group == 'Image' and tag in EXIF_IMAGE):
            keep[k] = v
    keep['Exif.Image.Orientation'] = '1'
    keep['Exif.Image.Software'] = 'LibRaw %s (raw2commons)' % '.'.join(map(str, rawpy.libraw_version))
    with pyexiv2.Image(out_path) as dst:
        try:
            dst.modify_exif(keep)
        except Exception:
            # PNG and JPEG refuse some tags a TIFF takes: write the ones they take, one by one.
            for k, v in keep.items():
                try:
                    dst.modify_exif({k: v})
                except Exception:
                    pass


def _rational(text):
    n, _, d = str(text).partition('/')
    d = float(d or 1)
    return float(n) / d if d else 0.0


def _gps(value, ref, minus):
    """Decimal degrees from EXIF 'd/1 m/1 s/100' and its N/S/E/W letter, or None."""
    try:
        d, m, s = [_rational(x) for x in str(value).split()[:3]]
    except (ValueError, TypeError):
        return None
    deg = d + m / 60 + s / 3600
    return round(-deg if str(ref).strip().upper().startswith(minus) else deg, 6)


def raw_meta(raw_path, size=None):
    """What the uploader fills its form with: {date, lat, lon, make, model, serial, artist, width,
    height}. Every key is there; what the raw does not say is None. size=(w, h) is the developed size."""
    out = dict(date=None, lat=None, lon=None, make=None, model=None, serial=None, artist=None,
               width=None, height=None)
    try:
        e = read_exif(raw_path)
    except Exception:
        e = {}
    dto = str(e.get('Exif.Photo.DateTimeOriginal') or e.get('Exif.Image.DateTime') or '').strip()
    m = re.match(r'^(\d{4}):(\d\d):(\d\d)[ T](\d\d:\d\d:\d\d)', dto)
    if m:
        out['date'] = '%s-%s-%s %s' % m.groups()
    out['lat'] = _gps(e.get('Exif.GPSInfo.GPSLatitude'), e.get('Exif.GPSInfo.GPSLatitudeRef'), 'S')
    out['lon'] = _gps(e.get('Exif.GPSInfo.GPSLongitude'), e.get('Exif.GPSInfo.GPSLongitudeRef'), 'W')
    if out['lat'] is None or out['lon'] is None:
        out['lat'] = out['lon'] = None
    for key, tags in (('make', ('Exif.Image.Make',)), ('model', ('Exif.Image.Model',)),
                      ('artist', ('Exif.Image.Artist',)),
                      ('serial', ('Exif.Photo.BodySerialNumber', 'Exif.Image.CameraSerialNumber',
                                  'Exif.Nikon3.SerialNumber', 'Exif.Canon.SerialNumber',
                                  'Exif.Sony2.SerialNumber', 'Exif.Pentax.SerialNumber'))):
        for t in tags:
            v = str(e.get(t) or '').strip().strip('\x00').strip()
            if v:
                out[key] = v
                break
    if size:
        out['width'], out['height'] = size
    else:
        try:
            import rawpy
            with rawpy.imread(raw_path) as raw:
                out['width'], out['height'] = raw.sizes.width, raw.sizes.height
        except Exception:
            pass
    return out


def raw_preview(raw_path):
    """The camera's own preview of a raw file as JPEG bytes, or None when it has none."""
    import rawpy
    try:
        with rawpy.imread(raw_path) as raw:
            t = raw.extract_thumb()
    except Exception:
        return None
    if t.format == rawpy.ThumbFormat.JPEG:
        return bytes(t.data)
    if t.format == rawpy.ThumbFormat.BITMAP:
        import imagecodecs
        return bytes(imagecodecs.jpeg8_encode(t.data, level=90))
    return None


def target(jpg_title):
    return re.sub(r'\.(jpe?g)$', '', jpg_title, flags=re.I) + SUFFIX


def own_work(text):
    return bool(re.search(r'\{\{\s*own\s*\}\}|\bown work\b', text, re.I))


def camera_name(make, model):
    """'NIKON CORPORATION', 'NIKON Z 7_2' -> 'Nikon Z 7II'."""
    brand = (make or '').split()[0].capitalize() if make else ''
    model = re.sub(r'_([23])$', lambda m: 'I' * int(m.group(1)), (model or '').strip())
    if brand and model.upper().startswith(brand.upper()):
        model = model[len(brand):].strip()
    return ('%s %s' % (brand, model)).strip()


def tiff_source(jpg_title, item, raw, bits, camera='', inside=False):
    """inside: the TIFF carries the sensor data."""
    text = ('{{own}}. Unedited version of [[:%s]], developed with LibRaw (%s, %d bits per '
            'channel, no other adjustment) from the unprocessed raw file as %s recorded it: '
            "'''[https://archive.org/download/%s/%s %s]''' at the Internet Archive "
            '([https://archive.org/details/%s item %s]).') % (
        jpg_title, HOW, bits, ('the ' + camera) if camera else 'the camera', item,
        urllib.parse.quote(raw), raw, item, item)
    return text + ' ' + INSIDE if inside else text


def describe(jpg_title, jpg_text, item, raw, bits, camera='', inside=False):
    """The JPG's page, made into the page of its unedited original."""
    text = DROP_CATEGORIES.sub('', DROP_TEMPLATES.sub('', jpg_text))
    source = tiff_source(jpg_title, item, raw, bits, camera, inside)
    if re.search(r'\|\s*source\s*=', text):
        text = re.sub(r'(\|\s*source\s*=)[^\n|]*', lambda m: m.group(1) + source, text, count=1)
    versions = '<gallery>\n%s|Edited version\n</gallery>' % jpg_title
    m = re.search(r'(\|\s*other[ _]versions\s*=)(.*?)(?=\n\s*\||\n\s*\}\})', text, re.S)
    if m:
        text = text[:m.start(2)] + versions + text[m.end(2):]
        for line in re.findall(r'^\s*(File:[^\n]+)', m.group(2), re.M | re.I):
            if _norm(line.split('|')[0]) != _norm(jpg_title):
                text = add_other_version(text, line.split('|')[0], line.split('|', 1)[1] if '|' in line else '') or text
    text = text.rstrip() + '\n[[Category:%s]]\n' % TRACKING
    return re.sub(r'\n{3,}', '\n\n', text)


def _norm(title):
    return re.sub(r'^file:', '', title.replace('_', ' ').strip(), flags=re.I).strip()


def add_other_version(text, file_title, caption):
    """The page text with file_title in its gallery of other versions; the same text when it is
    already there; None when the field holds something this should not touch."""
    m = re.search(r'(\|\s*other[ _]versions\s*=)(.*?)(?=\n\s*\||\n\s*\}\})', text, re.S)
    if not m:
        return _add_field(text, 'other versions', '<gallery>\nFile:%s|%s\n</gallery>' % (_norm(file_title), caption))
    val = m.group(2)
    if _norm(file_title) in val.replace('_', ' '):
        return text
    line = 'File:%s|%s' % (_norm(file_title), caption)
    v = val.strip()
    if not v:
        new = '<gallery>\n%s\n</gallery>' % line
    elif v.count('<gallery') == 1 and v.count('</gallery>') == 1:
        new = v.replace('</gallery>', line + '\n</gallery>')
    elif '<gallery' not in v and v.count('{{') == v.count('}}'):
        new = v + '\n<gallery>\n%s\n</gallery>' % line
    else:
        return None
    return text[:m.start(2)] + new + text[m.end(2):]


def _add_field(text, name, value):
    """The text with |name=value added at the end of its first description template, or None."""
    m = re.search(r'\{\{\s*(Information|Artwork|Art Photo|Photograph)\s*\n?\|', text, re.I)
    if not m:
        return None
    depth, i = 0, m.start()
    while i < len(text) - 1:
        if text.startswith('{{', i):
            depth, i = depth + 1, i + 2
        elif text.startswith('}}', i):
            depth -= 1
            if depth == 0:
                head = text[:i].rstrip('\n')
                return head + '\n|%s=%s\n' % (name, value) + text[i:]
            i += 2
        else:
            i += 1
    return None


# Statements of the JPG that are about the picture, not about that one file.
SDC_SKIP = {'P6731', 'P1163', 'P4092', 'P3575', 'P2048', 'P2049'}


def _strip(o):
    if isinstance(o, dict):
        return {k: _strip(v) for k, v in o.items() if k not in ('hash', 'id')}
    if isinstance(o, list):
        return [_strip(v) for v in o]
    return o


def _statements(entity):
    st = entity.get('statements')
    return st if isinstance(st, dict) else {}


def copy_sdc(c, jpg_title, tif_title):
    """Statements of the JPG that the TIFF lacks. The number added."""
    d = c.call('GET', action='query', titles='%s|%s' % (jpg_title, tif_title), prop='info', redirects=1)
    ids = {_norm(p['title']): 'M%d' % p['pageid'] for p in d['query']['pages'] if 'pageid' in p}
    jid, tid = ids.get(_norm(jpg_title)), ids.get(_norm(tif_title))
    if not jid or not tid:
        return 0
    e = c.call('GET', action='wbgetentities', ids='%s|%s' % (jid, tid))['entities']
    src, dst = e[jid], e[tid]
    have = set(_statements(dst))
    claims = [_strip(st) for prop, lst in _statements(src).items()
              if prop not in SDC_SKIP and prop not in have for st in lst]
    if not claims:
        return 0
    # Statements only: captions need the right mediainfo-term, which the tool's grants do not give.
    c.call('POST', action='wbeditentity', id=tid, data=json.dumps({'claims': claims}), token=c.token(),
           summary='Statements of the edited version [[%s]]' % jpg_title)
    return len(claims)


def page_rev(c, title):
    """(title, text, timestamp) of a page now, or None."""
    d = c.call('GET', action='query', titles=title, redirects=1, prop='revisions',
               rvprop='content|timestamp', rvslots='main')
    p = d['query']['pages'][0]
    if p.get('missing') or 'revisions' not in p:
        return None
    r = p['revisions'][0]
    return p['title'], r['slots']['main']['content'], r['timestamp']


def save_page(c, title, text, basetimestamp, summary):
    c.call('POST', action='edit', title=title, text=text, nocreate=1, basetimestamp=basetimestamp,
           summary=summary, token=c.token())


def link_jpg(c, jpg_title, tif_title):
    """Puts the TIFF among the other versions of its JPG: 'added', 'there', 'manual' or 'gone'."""
    p = page_rev(c, jpg_title)
    if not p:
        return 'gone'
    new = add_other_version(p[1], tif_title, 'Unedited original from the camera raw file (16-bit TIFF)')
    if new is None:
        return 'manual'
    if new == p[1]:
        return 'there'
    save_page(c, p[0], new, p[2], 'Other versions: the unedited original from the camera raw file (16-bit TIFF)')
    return 'added'


def copy_captions(c, jpg_title, tif_title):
    """Captions of the JPG in the languages the TIFF has none. Needs the grant 'Edit existing pages'."""
    d = c.call('GET', action='query', titles='%s|%s' % (jpg_title, tif_title), prop='info', redirects=1)
    ids = {_norm(p['title']): 'M%d' % p['pageid'] for p in d['query']['pages'] if 'pageid' in p}
    jid, tid = ids.get(_norm(jpg_title)), ids.get(_norm(tif_title))
    if not jid or not tid:
        return 0
    e = c.call('GET', action='wbgetentities', ids='%s|%s' % (jid, tid), props='labels')['entities']
    have = e[tid].get('labels') or {}
    labels = {k: v for k, v in (e[jid].get('labels') or {}).items() if k not in have}
    if not labels:
        return 0
    c.call('POST', action='wbeditentity', id=tid, data=json.dumps({'labels': labels}), token=c.token(),
           summary='Captions of the edited version [[%s]]' % jpg_title)
    return len(labels)
