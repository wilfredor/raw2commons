"""raw2commons.toolforge.org: sign in with Wikimedia, name your Internet Archive account, look at
what was found, start, pause. The work itself is done by worker.py."""
import os
import re
import secrets
import sys
import time
from functools import lru_cache

import requests
from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request, session
from markupsafe import escape

sys.path.insert(0, os.path.expanduser('~'))
import convert  # noqa: E402
import r2c  # noqa: E402

app = Flask(__name__)
KEY_FILE = os.path.join(r2c.HOME, 'flask.key')
if not os.path.exists(KEY_FILE):
    with open(KEY_FILE, 'w') as f:
        f.write(secrets.token_hex(32))
app.secret_key = open(KEY_FILE).read().strip()
app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                  PERMANENT_SESSION_LIFETIME=30 * 86400,
                  # A piece of a raw file is at most 16 MiB; the rest is for headers' sake. No other route takes a body this big.
                  MAX_CONTENT_LENGTH=convert.CHUNK + convert.SLACK)
SITE = 'https://commons.wikimedia.org'  # the one page allowed to call /api/convert from a browser
NEXT_OK = ('/connect',)
IA_NAME = re.compile(r'^@?[A-Za-z0-9_.\-]{1,64}$')


def me():
    uid = session.get('uid')
    if not uid or not re.match(r'^\d+$', str(uid)):
        return None
    return r2c.user_dir(uid)


def action():
    """A change asked by the page: the signed-in user, and the page's own header (no other site
    can send it without the browser asking first)."""
    if request.headers.get('X-Requested-With') != 'raw2commons':
        abort(403)
    udir = me()
    if not udir:
        abort(401)
    return udir


@lru_cache(maxsize=1)
def oauth_pending(client_id, cache_window):
    """Meta's public log is newest first. Only warn on a confirmed proposal.
    The caller changes cache_window every two minutes, including after a timeout."""
    try:
        response = requests.get('https://meta.wikimedia.org/w/api.php', params={
            'action': 'query', 'list': 'logevents', 'letype': 'mwoauthconsumer', 'letitle': 'User:Wilfredor',
            'leprop': 'type|details', 'lelimit': 50, 'format': 'json', 'formatversion': 2,
        }, headers={'User-Agent': r2c.AGENT}, timeout=2)
        response.raise_for_status()
        for event in response.json()['query']['logevents']:
            params = event.get('params') if isinstance(event, dict) else None
            if not isinstance(params, dict) or params.get('4:consumer') != client_id:
                continue
            if event['action'] != 'update':
                return event['action'] == 'propose'
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass  # The log is advisory. Let Wikimedia handle sign-in if it is unavailable.
    return False


PENDING = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Wikimedia sign-in pending</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{font:16px/1.5 system-ui,sans-serif;max-width:34em;margin:40px auto;padding:0 16px;color:#202122}
a{color:#36c}</style></head><body>
<h1>Wikimedia sign-in is pending approval</h1>
<p>Only Wilfredor, the developer of raw2commons, can sign in until Wikimedia approves
<a href="https://meta.wikimedia.org/wiki/Special:OAuthListConsumers/view/{{ client_id }}">the OAuth application</a>.
You can try again after approval.</p>
<p>To upload a video now,
<a href="https://commons.wikimedia.org/wiki/User:Wilfredor/commons-batch-uploader#Videos">convert it to WebM on your device</a>
and add the WebM directly to the Commons batch uploader. For raw photos, develop them first and add the
resulting TIFF, PNG or JPEG files. These formats work without the converter.</p>
<p>{% if connecting %}You can close this window.{% else %}<a href="/">Back to raw2commons</a>{% endif %}</p>
<p><small><a href="{{ authorize }}">Continue to Wikimedia (developer only)</a></small></p>
</body></html>"""


@app.route('/login')
def login():
    # Where to go after signing in: only pages of this tool, never an address from outside.
    nxt = request.args.get('next')
    if nxt in NEXT_OK:
        session['next'] = nxt
    else:
        session.pop('next', None)
    try:
        cfg = r2c.oauth_config()
        cfg['client_id'], cfg['client_secret']
    except (OSError, KeyError):
        return Response('<!DOCTYPE html><meta charset="utf-8"><title>Import from Internet Archive</title>'
                        '<p style="font:16px system-ui;margin:40px">Signing in is not set up yet: this tool has '
                        'no OAuth consumer. <a href="/">Back</a></p>', status=503, mimetype='text/html')
    session['state'] = secrets.token_urlsafe(16)
    authorize = r2c.META + 'authorize?' + requests.compat.urlencode(
        {'response_type': 'code', 'client_id': cfg['client_id'], 'state': session['state']})
    if oauth_pending(cfg['client_id'], int(time.monotonic() // 120)):
        page = render_template_string(PENDING, client_id=cfg['client_id'], authorize=authorize,
                                      connecting=nxt == '/connect')
        return Response(page, mimetype='text/html', headers={
            'Cache-Control': 'no-store', 'Content-Security-Policy': "frame-ancestors 'none'",
            'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer',
        })
    return redirect(authorize)


@app.route('/oauth-callback')
def callback():
    if not request.args.get('code') or request.args.get('state') != session.pop('state', None):
        return redirect('/')
    t = r2c.token_request(grant_type='authorization_code', code=request.args['code'])
    prof = requests.get(r2c.META + 'resource/profile', timeout=60, headers={
        'User-Agent': r2c.AGENT, 'Authorization': 'Bearer ' + t['access_token']}).json()
    uid = int(prof['sub'])
    udir = r2c.user_dir(uid)
    acc = r2c.Account(udir)
    acc.data.update(username=prof['username'], access_token=t['access_token'],
                    refresh_token=t['refresh_token'], expires_at=t['expires_at'])
    r2c.save(acc.path, acc.data)
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    state = r2c.load(os.path.join(udir, 'state.json'), {})
    denied = [k for k, v in state.items() if v.get('result') == 'failed' and 'permissiondenied' in v.get('why', '')]
    if denied:
        r2c.update_job(udir, retry=sorted(set(job.get('retry') or []) | set(denied)))
    if job.get('phase') == 'needs_login':
        # 'finished' is where the looks for new starred photographs start from.
        r2c.update_job(udir, phase='running' if r2c.load(os.path.join(udir, 'queue.json'), []) else
                       'finished' if r2c.settings(udir).get('starred') else None, error=None, scanned_at=0)
    session.permanent = True
    session['uid'] = uid
    nxt = session.pop('next', None)
    return redirect(nxt if nxt in NEXT_OK else '/')


@app.route('/logout', methods=['POST'])
def logout():
    action()
    session.clear()
    return jsonify(ok=True)


@app.route('/api/me')
def api_me():
    udir = me()
    if not udir:
        return jsonify(signed_in=False)
    acc = r2c.Account(udir)
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    queue = r2c.load(os.path.join(udir, 'queue.json'), [])
    state = r2c.load(os.path.join(udir, 'state.json'), {})
    counts = {}
    rows = []
    for jpg, s in state.items():
        counts[s['result']] = counts.get(s['result'], 0) + 1
        rows.append(dict(s, jpg=jpg))
    rows.sort(key=lambda r: -r.get('at', 0))
    conf = r2c.settings(udir)
    queue = [r for r in queue if r2c.allowed(r, conf)]
    pending = sum(1 for r in queue if state.get(r['title'], {}).get('result') not in r2c.SETTLED + ('failed',))
    recent = [r['secs'] for r in rows[:20] if r.get('result') == 'uploaded' and r.get('secs')]
    per = (sum(recent) / len(recent) + 20) if recent else None
    return jsonify(signed_in=True, user=acc.data.get('username'), job=job, total=len(queue),
                   counts=counts, pending=pending, settings=conf, licenses=r2c.LICENSES, formats=r2c.STARRED_FORMATS,
                   eta=int(per * pending) if per else None,
                   rows=rows[:500], preview=[r for r in queue if state.get(r['title'], {}).get('result') not in r2c.SETTLED][:60]
                   if job.get('phase') == 'scanned' else [])


@app.route('/api/scan', methods=['POST'])
def api_scan():
    udir = action()
    ia = (request.json or {}).get('ia', '').strip()
    if not IA_NAME.match(ia):
        return jsonify(error='That does not look like an Internet Archive user name.'), 400
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    if job.get('phase') in ('scan', 'scanning', 'running'):
        return jsonify(error='Pause it first.'), 409
    r2c.update_job(udir, phase='scan', ia_user=ia.lstrip('@').lower(), scan={}, paused=False, error=None,
                   auto=False, only=None)
    return jsonify(ok=True)


@app.route('/api/settings', methods=['POST'])
def api_settings():
    """Whether the photographs starred in the camera go up by themselves, which and how."""
    udir = action()
    body = request.json if isinstance(request.json, dict) else {}
    old = r2c.settings(udir)
    if not body.get('starred'):
        r2c.save(os.path.join(udir, 'settings.json'), dict(old, starred=False))
        return jsonify(ok=True)
    category = re.sub(r'^\s*category\s*:', '', str(body.get('category') or ''), flags=re.I)
    category = ' '.join(category.replace('_', ' ').split())
    if not category or len(category.encode()) > 240 or re.search(r'[\x00-\x1f#<>\[\]|{}]', category):
        return jsonify(error='Give the name of one Commons category.'), 400
    ia = r2c.load(os.path.join(udir, 'job.json'), {}).get('ia_user')
    if not ia:
        return jsonify(error='Find your raw files at Internet Archive first.'), 400
    if body.get('license') not in r2c.LICENSES:
        return jsonify(error='Choose a licence.'), 400
    stars, formats = body.get('stars', old.get('stars', r2c.STARS)), body.get('formats', old.get('formats', 'both'))
    if type(stars) is not int or not 1 <= stars <= 5:
        return jsonify(error='Choose from one to five stars.'), 400
    if formats not in list(r2c.STARRED_FORMATS):
        return jsonify(error='Choose what to publish.'), 400
    try:
        if not r2c.Commons().exists('Category:' + category):
            return jsonify(error='Commons has no page Category:%s. Create it first.' % category), 400
    except Exception:
        return jsonify(error='Commons did not answer. Try again in a moment.'), 503
    # Only what is uploaded to Internet Archive from now on: never what was there before. With another
    # number of stars too, or photographs rated for something else would go up at once.
    same = old.get('starred') and old.get('stars', r2c.STARS) == stars
    since = old.get('since') if same else int(time.time())
    r2c.save(os.path.join(udir, 'settings.json'),
             dict(starred=True, since=since, ia_user=ia, category=category, license=body['license'],
                  stars=stars, formats=formats))
    if not r2c.load(os.path.join(udir, 'job.json'), {}).get('phase'):
        r2c.update_job(udir, phase='finished')  # where the looks start from
    return jsonify(ok=True)


@app.route('/api/start', methods=['POST'])
def api_start():
    udir = action()
    if not r2c.load(os.path.join(udir, 'queue.json'), []):
        return jsonify(error='Nothing to upload yet.'), 400
    r2c.update_job(udir, phase='running', paused=False, started=int(time.time()), only=None, auto=False)
    return jsonify(ok=True)


@app.route('/api/pause', methods=['POST'])
def api_pause():
    udir = action()
    pause = bool((request.json or {}).get('pause'))
    # scanned_at=0: the starred photographs are looked at again before any of them goes up.
    r2c.update_job(udir, paused=pause, **({} if pause else {'scanned_at': 0}))
    return jsonify(ok=True)


@app.route('/api/retry', methods=['POST'])
def api_retry():
    udir = action()
    state = r2c.load(os.path.join(udir, 'state.json'), {})
    failed = [k for k, v in state.items() if v.get('result') == 'failed']
    # During an upload of starred photographs, only what failed: not the JPGs still waiting for the button.
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    only = 'new' if job.get('only') == 'new' and job.get('phase') in ('scan', 'scanning', 'running', 'needs_login') else None
    r2c.update_job(udir, retry=failed, phase='running', paused=False, only=only, auto=False)
    return jsonify(ok=True, retry=len(failed))


@app.route('/')
def page():
    return Response(open(os.path.join(os.path.dirname(__file__), 'page.html')).read(), mimetype='text/html')


# ---------------------------------------------------------------- the camera raw converter
# The Commons batch uploader (a user script on commons.wikimedia.org) sends raw files here, with a
# bearer token it got from the /connect pop-up. No cookie crosses sites. The conversion itself runs
# in converter.py, a Toolforge job: this webservice has no rawpy.

CONNECT = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Connect the converter</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{font:16px/1.5 system-ui,sans-serif;max-width:34em;margin:40px auto;padding:0 16px;color:#202122}
button{font:inherit;padding:8px 20px;border:1px solid #36c;background:#36c;color:#fff;border-radius:2px;cursor:pointer}
button:disabled{opacity:.5;cursor:default}small{color:#54595d}#msg{margin-top:16px}</style></head><body>
<h1>Connect the converter</h1>
<p>Let the Commons batch uploader send camera raw files and videos to this tool as <b>@@USER@@</b>.</p>
<p><small>The tool develops raw photos or converts videos to WebM, puts the result into your own
Commons upload stash and deletes both files from the converter. You publish the file yourself from the uploader.
You can disconnect any time from the uploader.</small></p>
<p><button id="allow">Allow</button></p><p id="msg"></p>
<script>
(function(){
  var msg=document.getElementById('msg'),btn=document.getElementById('allow');
  if(!window.opener){btn.disabled=true;msg.textContent='Open this page from the Commons batch uploader (Settings, Converter, Connect). It cannot hand over the connection on its own.';return;}
  btn.onclick=function(){
    btn.disabled=true;
    fetch('/connect/token',{method:'POST',headers:{'X-Requested-With':'raw2commons'}}).then(function(r){
      if(!r.ok)throw new Error('HTTP '+r.status);return r.json();
    }).then(function(d){
      window.opener.postMessage({type:'raw2commons-token',token:d.token,user:d.user},'https://commons.wikimedia.org');
      msg.textContent='Connected. You can close this window.';
      setTimeout(function(){window.close();},600);
    }).catch(function(e){btn.disabled=false;msg.textContent='That did not work ('+e.message+'). Try again.';});
  };
})();
</script></body></html>"""


@app.route('/connect')
def connect():
    udir = me()
    if not udir:
        return redirect('/login?next=/connect')
    user = r2c.Account(udir).data.get('username') or ''
    r = Response(CONNECT.replace('@@USER@@', str(escape(user))), mimetype='text/html')
    r.headers['X-Frame-Options'] = 'DENY'
    r.headers['Content-Security-Policy'] = "frame-ancestors 'none'"
    r.headers['Cache-Control'] = 'no-store'
    return r


@app.route('/connect/token', methods=['POST'])
def connect_token():
    udir = action()
    uid = int(os.path.basename(udir))
    r = jsonify(token=convert.create_token(uid), user=r2c.Account(udir).data.get('username'))
    r.headers['Cache-Control'] = 'no-store'
    return r


def is_api():
    return request.path.startswith('/api/convert')


@app.before_request
def preflight():
    if is_api() and request.method == 'OPTIONS':
        return Response(status=204)  # no token: a preflight never carries one


@app.after_request
def cors(resp):
    if is_api():
        resp.headers.add('Vary', 'Origin')
        if request.headers.get('Origin') == SITE:
            resp.headers['Access-Control-Allow-Origin'] = SITE
            resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Authorization, Content-Type'
            resp.headers['Access-Control-Max-Age'] = '600'
    return resp


@app.errorhandler(convert.ApiError)
def api_error(e):
    return jsonify(e.body()), e.status


@app.errorhandler(413)
def too_large(e):
    if is_api():
        return jsonify(code='converter-toolong', info='That piece is over 16 MiB.'), 413
    return e


@app.errorhandler(404)
def not_found(e):
    if is_api():
        return jsonify(code='converter-notfound', info='Not found.'), 404
    return e


@app.errorhandler(405)
def not_allowed(e):
    if is_api():
        return jsonify(code='converter-badrequest', info='Method not allowed.'), 405
    return e


def bearer():
    """(token, uid, user dir) of the request, or the 401 of an unknown or revoked token."""
    h = request.headers.get('Authorization', '')
    token = h[7:].strip() if h[:7].lower() == 'bearer ' else ''
    uid = convert.verify_token(token)
    if not uid:
        raise convert.ApiError('converter-unauthorized', 'Connect the converter again.', 401)
    return token, int(uid), r2c.user_dir(uid)


@app.route('/api/convert/whoami')
def convert_whoami():
    _, uid, udir = bearer()
    return jsonify(user=r2c.Account(udir).data.get('username'), uid=uid)


@app.route('/api/convert/token', methods=['DELETE'])
def convert_revoke():
    token, _, _ = bearer()
    convert.revoke_token(token)
    return jsonify(ok=True)


@app.route('/api/convert', methods=['POST'])
def convert_create():
    _, uid, udir = bearer()
    if not r2c.Account(udir).data.get('access_token'):
        raise convert.ApiError('converter-needs-login', 'Sign in to the tool again.', 401)
    b = request.get_json(silent=True)
    if not isinstance(b, dict):
        raise convert.ApiError('converter-badrequest', 'The body must be JSON.')
    job = convert.new_job(uid, b.get('name'), b.get('size'), b.get('format'), b.get('target'))
    return jsonify(id=job['id'], chunk=convert.CHUNK), 201


@app.route('/api/convert/<job_id>', methods=['GET', 'PUT', 'DELETE'])
def convert_job(job_id):
    _, uid, _ = bearer()
    if request.method == 'DELETE':
        if not convert.request_cancel(uid, job_id):
            raise convert.ApiError('converter-notfound', 'No such conversion.', 404)
        return jsonify(ok=True)
    if request.method == 'PUT':
        try:
            offset = int(request.args.get('offset', ''))
        except ValueError:
            offset = -1
        if offset < 0:
            raise convert.ApiError('converter-badrequest', 'offset must be a number of bytes.')
        job = convert.append_chunk(uid, job_id, offset, request.stream, request.content_length)
        return jsonify(received=job['received'], state=job['state'])
    job = convert.get_job(uid, job_id)
    if not job:
        raise convert.ApiError('converter-notfound', 'No such conversion.', 404)
    return jsonify(convert.public(job))


@app.route('/api/convert/<job_id>/preview')
def convert_preview(job_id):
    _, uid, _ = bearer()
    job = convert.get_job(uid, job_id)
    path = convert.preview_path(uid, job_id)
    if not job or not os.path.exists(path):
        raise convert.ApiError('converter-nopreview', 'No preview.', 404)
    with open(path, 'rb') as f:
        r = Response(f.read(), mimetype='image/jpeg')
    r.headers['Cache-Control'] = 'private, max-age=3600'
    return r
