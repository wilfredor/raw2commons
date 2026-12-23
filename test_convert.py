"""Tests of the camera-raw converter: python test_convert.py (needs flask, rawpy, tifffile, pyexiv2,
imagecodecs, numpy). RAW_SAMPLE can name a small raw file; the real-raw tests skip without one."""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from html import unescape
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = tempfile.mkdtemp(prefix='r2c-test-')
os.environ['HOME'] = HOME  # r2c and convert keep their data under ~
os.environ.pop('TOOL_DATA_DIR', None)  # which r2c prefers when Toolforge sets it
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, 'web'))

import convert  # noqa: E402
import converter  # noqa: E402
import r2c  # noqa: E402
import video  # noqa: E402
import app as webapp  # noqa: E402

SAMPLE = os.environ.get('RAW_SAMPLE') or os.path.join(HERE, '..', 'rawsample', 'se.dng')
SAMPLE2 = os.path.join(os.path.dirname(SAMPLE), 'd200.nef')
SITE = 'https://commons.wikimedia.org'
UID = 4242


def fresh():
    """Empty data directories and a signed-in user."""
    for d in (convert.ROOT, r2c.DATA, convert.TOKENS):
        if os.path.isdir(d):
            shutil.rmtree(d)
        elif os.path.exists(d):
            os.remove(d)
    udir = r2c.user_dir(UID)
    r2c.save(os.path.join(udir, 'account.json'), {'username': 'Tester', 'access_token': 'a', 'refresh_token': 'r',
                                                  'expires_at': 2 ** 40})
    return udir


class Api(unittest.TestCase):
    def setUp(self):
        fresh()
        self.c = webapp.app.test_client()
        self.token = convert.create_token(UID)
        self.h = {'Authorization': 'Bearer ' + self.token}

    def create(self, size=10, name='IMG_1.NEF', fmt='tiff16', target='IMG_1.tif', headers=None):
        return self.c.post('/api/convert', json=dict(name=name, size=size, format=fmt, target=target),
                           headers=headers or self.h)

    def put(self, jid, offset, data, headers=None):
        return self.c.put('/api/convert/%s?offset=%s' % (jid, offset), data=data,
                          content_type='application/octet-stream', headers=headers or self.h)


class Cors(Api):
    def test_preflight_allowed_origin(self):
        r = self.c.open('/api/convert/abc', method='OPTIONS', headers={
            'Origin': SITE, 'Access-Control-Request-Method': 'PUT',
            'Access-Control-Request-Headers': 'authorization'})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers['Access-Control-Allow-Origin'], SITE)
        self.assertEqual(r.headers['Access-Control-Allow-Methods'], 'GET, POST, PUT, DELETE, OPTIONS')
        self.assertEqual(r.headers['Access-Control-Allow-Headers'], 'Authorization, Content-Type')
        self.assertEqual(r.headers['Access-Control-Max-Age'], '600')
        self.assertNotIn('Access-Control-Allow-Credentials', r.headers)
        self.assertIn('Origin', r.headers['Vary'])

    def test_preflight_needs_no_token_on_every_api_path(self):
        for p in ('/api/convert', '/api/convert/whoami', '/api/convert/token', '/api/convert/x/preview'):
            r = self.c.open(p, method='OPTIONS', headers={'Origin': SITE})
            self.assertEqual(r.status_code, 204, p)

    def test_other_origin_is_refused(self):
        for origin in ('https://evil.example', 'http://commons.wikimedia.org', 'https://commons.wikimedia.org.evil.example',
                       'null'):
            r = self.c.open('/api/convert/abc', method='OPTIONS', headers={'Origin': origin})
            self.assertNotIn('Access-Control-Allow-Origin', r.headers, origin)
            r = self.c.get('/api/convert/whoami', headers=dict(self.h, Origin=origin))
            self.assertEqual(r.status_code, 200)
            self.assertNotIn('Access-Control-Allow-Origin', r.headers, origin)
            self.assertIn('Origin', r.headers['Vary'])

    def test_origin_echoed_on_answers_and_errors(self):
        r = self.c.get('/api/convert/whoami', headers=dict(self.h, Origin=SITE))
        self.assertEqual(r.headers['Access-Control-Allow-Origin'], SITE)
        r = self.c.get('/api/convert/whoami', headers={'Origin': SITE})  # 401 must be readable by the script
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.headers['Access-Control-Allow-Origin'], SITE)
        self.assertEqual(r.get_json()['code'], 'converter-unauthorized')

    def test_pages_of_the_tool_get_no_cors(self):
        r = self.c.get('/api/me', headers={'Origin': SITE})
        self.assertNotIn('Access-Control-Allow-Origin', r.headers)


class Tokens(Api):
    def test_lifecycle(self):
        acc = r2c.load(os.path.join(r2c.user_dir(UID), 'account.json'), {})
        self.assertEqual(len(acc['api_tokens']), 1)
        self.assertNotIn(self.token, json.dumps(acc))  # only the hash is kept
        self.assertNotIn(self.token, open(convert.TOKENS).read())
        self.assertEqual(convert.verify_token(self.token), UID)
        r = self.c.get('/api/convert/whoami', headers=self.h)
        self.assertEqual(r.get_json(), {'user': 'Tester', 'uid': UID})
        self.assertEqual(self.c.delete('/api/convert/token', headers=self.h).status_code, 200)
        r = self.c.get('/api/convert/whoami', headers=self.h)
        self.assertEqual((r.status_code, r.get_json()['code']), (401, 'converter-unauthorized'))
        self.assertEqual(r2c.load(os.path.join(r2c.user_dir(UID), 'account.json'), {})['api_tokens'], [])

    def test_unknown_and_malformed(self):
        for h in ({}, {'Authorization': 'Bearer nope'}, {'Authorization': 'Bearer '}, {'Authorization': self.token},
                  {'Authorization': 'Basic ' + self.token}):
            self.assertEqual(self.c.get('/api/convert/whoami', headers=h).status_code, 401, h)

    def test_index_alone_is_not_enough(self):
        # account.json is the authority: a hash left in the index of a token the account dropped fails
        path = os.path.join(r2c.user_dir(UID), 'account.json')
        acc = r2c.load(path, {})
        acc['api_tokens'] = []
        r2c.save(path, acc)
        self.assertIsNone(convert.verify_token(self.token))

    def test_only_five_are_kept_oldest_dropped(self):
        first = self.token
        mine = []
        for i in range(5):
            with mock.patch('time.time', return_value=time.time() + 10 * (i + 1)):
                mine.append(convert.create_token(UID))
        acc = r2c.load(os.path.join(r2c.user_dir(UID), 'account.json'), {})
        self.assertEqual(len(acc['api_tokens']), 5)
        self.assertIsNone(convert.verify_token(first))
        self.assertNotIn(convert._hash(first), r2c.load(convert.TOKENS, {}))
        for t in mine:
            self.assertEqual(convert.verify_token(t), UID)

    def test_tokens_are_per_user(self):
        other = r2c.user_dir(99)
        r2c.save(os.path.join(other, 'account.json'), {'username': 'Other', 'access_token': 'a'})
        t2 = convert.create_token(99)
        self.assertEqual(self.c.get('/api/convert/whoami', headers={'Authorization': 'Bearer ' + t2}).get_json()['user'],
                         'Other')
        jid = self.create().get_json()['id']
        r = self.c.get('/api/convert/' + jid, headers={'Authorization': 'Bearer ' + t2})
        self.assertEqual(r.status_code, 404)  # another user's job does not exist for you

    def test_refresh_keeps_tokens(self):
        # the worker's token refresh must not drop what the web side wrote to account.json meanwhile
        udir = r2c.user_dir(UID)
        path = os.path.join(udir, 'account.json')
        acc = r2c.Account(udir)           # loaded before the new token
        t2 = convert.create_token(UID)
        acc.data['expires_at'] = 0
        with mock.patch.object(r2c, 'token_request', return_value={'access_token': 'new', 'expires_at': 2 ** 40,
                                                                    'refresh_token': 'r2'}):
            self.assertEqual(acc.token(), 'new')
        self.assertEqual(len(r2c.load(path, {})['api_tokens']), 2)
        self.assertEqual(convert.verify_token(t2), UID)

    def test_create_needs_the_tool_sign_in(self):
        path = os.path.join(r2c.user_dir(UID), 'account.json')
        acc = r2c.load(path, {})
        acc.pop('access_token')
        r2c.save(path, acc)
        r = self.create()
        self.assertEqual((r.status_code, r.get_json()['code']), (401, 'converter-needs-login'))


class UsersDirStaysUsers(Api):
    def test_users_dir_holds_only_user_directories(self):
        # worker.py reads every entry of data/users as a user's directory; a lock file there
        # would end its loop with NotADirectoryError.
        with r2c.accounts_locked():
            pass
        for name in os.listdir(r2c.DATA):
            self.assertTrue(os.path.isdir(os.path.join(r2c.DATA, name)), name)


class OAuthApproval(unittest.TestCase):
    def setUp(self):
        self.c = webapp.app.test_client()
        self.config = {'client_id': 'a' * 32, 'client_secret': 'private-value'}
        self.enterContext(mock.patch.object(r2c, 'oauth_config', return_value=self.config))
        self.get = self.enterContext(mock.patch('requests.get'))
        self.clock = self.enterContext(mock.patch.object(webapp, 'time', wraps=time)).monotonic
        self.clock.return_value = 125
        webapp.oauth_pending.cache_clear()
        self.addCleanup(webapp.oauth_pending.cache_clear)

    def log(self, *events):
        self.get.return_value.json.return_value = {'query': {'logevents': [
            {'type': 'mwoauthconsumer', 'action': action, 'params': {'4:consumer': client}}
            for client, action in events
        ]}}

    def test_pending_login_and_converter_preserve_wikimedia_authorization(self):
        key = self.config['client_id']
        self.log(('other', 'approve'), (key, 'update'), (key, 'propose'))
        self.get.return_value.json.return_value['query']['logevents'].insert(0, {'action': 'hidden'})
        for url in ('/connect', '/login?next=https://evil.example/'):
            r = self.c.get(url, follow_redirects=True)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers['Cache-Control'], 'no-store')
            self.assertEqual(r.headers['X-Frame-Options'], 'DENY')
            body = r.get_data(as_text=True)
            self.assertIn('pending approval', body)
            self.assertIn('WebM', body)
            self.assertIn('commons-batch-uploader#Videos', body)
            self.assertIn('OAuthListConsumers/view/' + key, body)
            self.assertNotIn('private-value', body)
            self.assertNotIn('evil.example', body)
            self.assertEqual('close this window' in body, url == '/connect')
            start = r2c.META + 'authorize?'
            query = unescape(body.split('href="' + start, 1)[1].split('"', 1)[0])
            with self.c.session_transaction() as s:
                self.assertEqual(s.get('next'), '/connect' if url == '/connect' else None)
                self.assertTrue(s['state'])
                self.assertEqual(parse_qs(query), {'response_type': ['code'], 'client_id': [key],
                                                  'state': [s['state']]})
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.kwargs['timeout'], 2)
        self.assertNotIn('private-value', str(self.get.call_args))

    def test_newer_approval_and_changed_client(self):
        key = self.config['client_id']
        self.log((key, 'propose'))
        self.assertEqual(self.c.get('/login').status_code, 200)
        self.log((key, 'approve'), (key, 'propose'))
        self.clock.return_value += 120
        self.assertTrue(self.c.get('/login').location.startswith(r2c.META + 'authorize?'))
        self.config['client_id'] = 'b' * 32
        self.log((self.config['client_id'], 'propose'))
        self.assertEqual(self.c.get('/login').status_code, 200)

    def test_missing_client_unavailable_or_malformed_log_still_redirects(self):
        self.log(('other', 'propose'))
        self.assertTrue(self.c.get('/login').location.startswith(r2c.META + 'authorize?'))
        self.clock.return_value += 120
        self.get.side_effect = webapp.requests.Timeout()
        self.assertTrue(self.c.get('/login').location.startswith(r2c.META + 'authorize?'))
        self.get.side_effect = None
        for failure in (ValueError(), {'error': 'unknown'}, {'query': {'logevents': None}}):
            self.clock.return_value += 120
            self.get.return_value.json.side_effect = [failure]
            self.assertTrue(self.c.get('/login').location.startswith(r2c.META + 'authorize?'))


class Connect(Api):
    @mock.patch.object(webapp, 'oauth_pending', return_value=False)
    def test_connect_redirects_to_login_and_back(self, pending):
        r = self.c.get('/connect')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers['Location'], '/login?next=/connect')
        with self.c.session_transaction() as s:
            self.assertNotIn('uid', s)
        # login remembers it, but only for a page of this tool
        with mock.patch.object(r2c, 'oauth_config', return_value={'client_id': 'x', 'client_secret': 'y'}):
            self.c.get('/login?next=/connect')
            pending.assert_called_once()
            with self.c.session_transaction() as s:
                self.assertEqual(s['next'], '/connect')
            self.c.get('/login?next=https://evil.example/')
            with self.c.session_transaction() as s:
                self.assertNotIn('next', s)

    def test_callback_goes_to_next(self):
        for nxt, want in (('/connect', '/connect'), (None, '/'), ('https://evil.example', '/')):
            with self.c.session_transaction() as s:
                s['state'] = 'st'
                s.pop('next', None)
                if nxt:
                    s['next'] = nxt
            with mock.patch.object(r2c, 'token_request', return_value={
                    'access_token': 'a', 'refresh_token': 'r', 'expires_at': 2 ** 40}), \
                    mock.patch('requests.get') as g:
                g.return_value.json.return_value = {'sub': str(UID), 'username': 'Tester'}
                r = self.c.get('/oauth-callback?code=c&state=st')
            self.assertEqual(r.headers['Location'], want)

    def test_page_and_headers(self):
        with self.c.session_transaction() as s:
            s['uid'] = UID
        r = self.c.get('/connect')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers['X-Frame-Options'], 'DENY')
        self.assertIn("frame-ancestors 'none'", r.headers['Content-Security-Policy'])
        body = r.get_data(as_text=True)
        self.assertIn('<b>Tester</b>', body)
        self.assertIn("'https://commons.wikimedia.org'", body)  # the target origin of postMessage
        self.assertNotIn('"*"', body)
        self.assertNotIn("'*'", body)

    def test_user_name_is_escaped(self):
        path = os.path.join(r2c.user_dir(UID), 'account.json')
        acc = r2c.load(path, {})
        acc['username'] = '<script>x</script>'
        r2c.save(path, acc)
        with self.c.session_transaction() as s:
            s['uid'] = UID
        self.assertNotIn('<script>x', self.c.get('/connect').get_data(as_text=True))

    def test_token_endpoint_guards(self):
        self.assertEqual(self.c.post('/connect/token').status_code, 403)  # no own header
        self.assertEqual(self.c.post('/connect/token', headers={'X-Requested-With': 'raw2commons'}).status_code, 401)
        with self.c.session_transaction() as s:
            s['uid'] = UID
        r = self.c.post('/connect/token', headers={'X-Requested-With': 'raw2commons'})
        d = r.get_json()
        self.assertEqual(d['user'], 'Tester')
        self.assertEqual(convert.verify_token(d['token']), UID)


class Concurrency(Api):
    def test_save_uses_a_name_of_its_own(self):
        p = os.path.join(r2c.user_dir(UID), 'x.json')
        r2c.save(p, {'a': 1})
        open(p + '.tmp', 'w').write('{broken')  # another writer's half file must not matter
        r2c.save(p, {'a': 2})
        self.assertEqual(r2c.load(p, None), {'a': 2})
        self.assertEqual(sorted(f for f in os.listdir(os.path.dirname(p)) if f.startswith('x.json.') and f != 'x.json.tmp'), [])

    def test_threads_creating_and_revoking_tokens_lose_nothing(self):
        import threading
        toks, errs = [], []

        def work():
            try:
                for _ in range(8):
                    t = convert.create_token(UID)
                    toks.append(t)
                    convert.verify_token(t)
            except Exception as e:
                errs.append(e)
        ts = [threading.Thread(target=work) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        idx = r2c.load(convert.TOKENS, None)
        acc = r2c.load(os.path.join(r2c.user_dir(UID), 'account.json'), None)
        self.assertEqual(len(acc['api_tokens']), convert.MAX_TOKENS)
        self.assertEqual(set(idx), {t['hash'] for t in acc['api_tokens']})
        self.assertEqual(acc['refresh_token'], 'r')

    def test_corrupt_account_is_not_overwritten(self):
        p = os.path.join(r2c.user_dir(UID), 'account.json')
        open(p, 'w').write('{trunc')
        with self.assertRaises(ValueError):
            convert.create_token(UID)
        self.assertEqual(open(p).read(), '{trunc')

    def test_cancel_waits_for_a_streaming_put(self):
        import threading
        job = convert.new_job(UID, 'a.dng', 10, 'jpeg', 'a.jpg')
        jid, jdir = job['id'], convert.job_dir(UID, job['id'])
        started, release = threading.Event(), threading.Event()

        class Slow(io.BytesIO):
            def read(self, n=-1):
                started.set()
                release.wait(5)
                return super().read(n)
        out = []

        def put():
            try:
                convert.append_chunk(UID, jid, 0, Slow(b'12345'), 5)
            except Exception as e:
                out.append(e)
        t = threading.Thread(target=put)
        t.start()
        started.wait(5)
        c = threading.Thread(target=lambda: convert.request_cancel(UID, jid))
        c.start()
        time.sleep(0.2)
        self.assertTrue(os.path.isdir(jdir))  # still waiting for the PUT
        release.set()
        t.join()
        c.join()
        self.assertEqual(out, [])  # the PUT ended cleanly
        self.assertFalse(os.path.exists(jdir))

    def test_put_after_cancel_is_404_not_500(self):
        job = convert.new_job(UID, 'a.dng', 10, 'jpeg', 'a.jpg')
        jdir = convert.job_dir(UID, job['id'])
        shutil.rmtree(jdir)
        with self.assertRaises(convert.ApiError) as cm:
            convert.append_chunk(UID, job['id'], 0, io.BytesIO(b'x'), 1)
        self.assertEqual(cm.exception.status, 404)


class Upload(Api):
    def test_create_answers(self):
        r = self.create()
        self.assertEqual(r.status_code, 201)
        d = r.get_json()
        self.assertEqual(d['chunk'], 16777216)
        self.assertRegex(d['id'], r'^[A-Za-z0-9_-]{16}$')
        g = self.c.get('/api/convert/' + d['id'], headers=self.h).get_json()
        self.assertEqual((g['state'], g['received'], g['size'], g['format'], g['target']),
                         ('receiving', 0, 10, 'tiff16', 'IMG_1.tif'))
        self.assertEqual(set(g), {'id', 'state', 'received', 'size', 'format', 'target', 'progress', 'filekey',
                                  'stashed_size', 'meta', 'error', 'code'})

    def test_rejections(self):
        r = self.create(name='notes.txt')
        self.assertEqual((r.status_code, r.get_json()['code']), (400, 'converter-unsupported'))
        r = self.create(name='movie.mp4')  # a video is a video: asked for as a TIFF it is the format that is wrong
        self.assertEqual((r.status_code, r.get_json()['code']), (400, 'converter-badrequest'))
        r = self.create(size=(1 << 30) + 1)
        self.assertEqual((r.status_code, r.get_json()['code']), (413, 'converter-too-big'))
        self.assertEqual(self.create(size=1 << 30).status_code, 201)
        for bad in (dict(size=0), dict(size='5'), dict(size=-1), dict(fmt='gif'), dict(target='a/b.tif'),
                    dict(target='x.png'), dict(target=''), dict(fmt='png16', target='x.tif'),
                    dict(fmt='jpeg', target='x.tif')):
            r = self.create(**bad)
            self.assertEqual((r.status_code, r.get_json()['code']), (400, 'converter-badrequest'), bad)
        self.assertEqual(self.create(fmt='jpeg', target='x.JPG').status_code, 201)
        r = self.c.post('/api/convert', data='nope', headers=self.h)
        self.assertEqual(r.status_code, 400)
        for ext in convert.RAW_EXTENSIONS:
            r = self.create(name='A.' + ext.upper())
            self.assertEqual(r.status_code, 201, ext)
            self.c.delete('/api/convert/' + r.get_json()['id'], headers=self.h)

    def test_busy_counts_only_unfinished(self):
        ids = []
        for i in range(6):
            ids.append(self.create().get_json()['id'])
        r = self.create()
        self.assertEqual((r.status_code, r.get_json()['code']), (429, 'converter-busy'))
        convert.update(convert.job_dir(UID, ids[0]), state='done')
        self.assertEqual(self.create().status_code, 201)
        self.c.delete('/api/convert/' + ids[1], headers=self.h)
        self.assertEqual(self.create().status_code, 201)

    def test_put_offsets_resume_and_queue(self):
        jid = self.create(size=10).get_json()['id']
        jdir = convert.job_dir(UID, jid)
        r = self.put(jid, 0, b'abcd')
        self.assertEqual((r.status_code, r.get_json()['received']), (200, 4))
        r = self.put(jid, 0, b'abcd')                      # a repeated piece
        self.assertEqual((r.status_code, r.get_json()['code'], r.get_json()['received']), (409, 'converter-offset', 4))
        r = self.put(jid, 7, b'xx')                        # a gap
        self.assertEqual((r.status_code, r.get_json()['received']), (409, 4))
        self.assertEqual(open(os.path.join(jdir, 'raw.part'), 'rb').read(), b'abcd')
        self.assertEqual(self.c.get('/api/convert/' + jid, headers=self.h).get_json()['state'], 'receiving')
        r = self.put(jid, 4, b'efghij0')                   # past the end: nothing is kept
        self.assertEqual(r.status_code, 413)
        self.assertEqual(r.get_json()['received'], 4)
        self.assertEqual(self.c.get('/api/convert/' + jid, headers=self.h).get_json()['received'], 4)
        r = self.put(jid, 4, b'efghij')
        self.assertEqual((r.status_code, r.get_json()['received'], r.get_json()['state']), (200, 10, 'queued'))
        self.assertEqual(open(os.path.join(jdir, 'raw.nef'), 'rb').read(), b'abcdefghij')
        self.assertFalse(os.path.exists(os.path.join(jdir, 'raw.part')))
        r = self.put(jid, 10, b'x')                        # nothing more is taken
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.c.get('/api/convert/' + jid, headers=self.h).get_json()['state'], 'queued')

    def test_bytes_written_but_not_counted_are_overwritten(self):
        # a crash between the write and job.json leaves extra bytes in raw.part
        jid = self.create(size=6).get_json()['id']
        jdir = convert.job_dir(UID, jid)
        self.put(jid, 0, b'abc')
        with open(os.path.join(jdir, 'raw.part'), 'ab') as f:
            f.write(b'JUNK')
        self.assertEqual(self.put(jid, 3, b'def').get_json()['state'], 'queued')
        self.assertEqual(open(os.path.join(jdir, 'raw.nef'), 'rb').read(), b'abcdef')

    def test_bad_offsets(self):
        jid = self.create().get_json()['id']
        for off in ('', 'x', '-1'):
            self.assertEqual(self.put(jid, off, b'a').status_code, 400, off)

    def test_piece_size_limit(self):
        jid = self.create(size=1 << 30).get_json()['id']
        # exactly a piece is fine, a byte more is not (and nothing of it stays)
        r = self.put(jid, 0, b'\0' * convert.CHUNK)
        self.assertEqual((r.status_code, r.get_json()['received']), (200, convert.CHUNK))
        r = self.put(jid, convert.CHUNK, b'\0' * (convert.CHUNK + 1))
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.c.get('/api/convert/' + jid, headers=self.h).get_json()['received'], convert.CHUNK)
        r = self.put(jid, convert.CHUNK, b'\0' * (convert.CHUNK + convert.SLACK + 1))  # refused by Flask itself
        self.assertEqual((r.status_code, r.get_json()['code']), (413, 'converter-toolong'))
        self.assertEqual(os.path.getsize(os.path.join(convert.job_dir(UID, jid), 'raw.part')), convert.CHUNK)

    def test_chunked_body_without_length_is_capped(self):
        jid = self.create(size=8).get_json()['id']
        with self.assertRaises(convert.ApiError) as cm:
            convert.append_chunk(UID, jid, 0, io.BytesIO(b'0123456789'), None)
        self.assertEqual(cm.exception.status, 413)
        self.assertEqual(convert.get_job(UID, jid)['received'], 0)
        self.assertEqual(os.path.getsize(os.path.join(convert.job_dir(UID, jid), 'raw.part')), 0)

    def test_cut_connection_keeps_what_arrived(self):
        jid = self.create(size=10).get_json()['id']

        class Cut(io.BytesIO):
            def read(self, n=-1):
                d = super().read(n)
                if not d:
                    raise ConnectionError('cut')
                return d
        with self.assertRaises(ConnectionError):
            convert.append_chunk(UID, jid, 0, Cut(b'abcd'), None)
        self.assertEqual(convert.get_job(UID, jid)['received'], 4)  # resume from 4
        self.assertEqual(self.put(jid, 4, b'efghij').get_json()['state'], 'queued')

    def test_cancel(self):
        a = self.create().get_json()['id']
        self.assertEqual(self.c.delete('/api/convert/' + a, headers=self.h).status_code, 200)
        self.assertFalse(os.path.exists(convert.job_dir(UID, a)))
        self.assertEqual(self.c.get('/api/convert/' + a, headers=self.h).status_code, 404)
        self.assertEqual(self.c.delete('/api/convert/' + a, headers=self.h).status_code, 404)
        b = self.create(size=3).get_json()['id']
        self.put(b, 0, b'abc')                              # queued: the converter removes it
        self.c.delete('/api/convert/' + b, headers=self.h)
        self.assertTrue(os.path.exists(convert.job_dir(UID, b)))
        self.assertEqual(self.c.get('/api/convert/' + b, headers=self.h).status_code, 404)
        self.assertEqual(self.put(b, 0, b'abc').status_code, 404)
        self.assertIsNone(convert.next_queued())
        self.assertFalse(os.path.exists(convert.job_dir(UID, b)))

    def test_flask_itself_refuses_a_huge_body(self):
        r = self.c.post('/api/convert', data=b'x' * (convert.CHUNK + convert.SLACK + 1), headers=self.h,
                        content_type='application/json')
        self.assertEqual((r.status_code, r.get_json()['code']), (413, 'converter-toolong'))
        self.assertEqual(r.headers.get('Vary'), 'Origin')

    def test_ids_cannot_escape(self):
        for bad in ('..', '%2e%2e', 'x' * 15, 'x' * 17, 'a b'):
            self.assertEqual(self.c.get('/api/convert/%s' % bad, headers=self.h).status_code, 404, bad)

    def test_preview(self):
        jid = self.create().get_json()['id']
        r = self.c.get('/api/convert/%s/preview' % jid, headers=self.h)
        self.assertEqual((r.status_code, r.get_json()['code']), (404, 'converter-nopreview'))
        with open(os.path.join(convert.job_dir(UID, jid), 'preview.jpg'), 'wb') as f:
            f.write(b'\xff\xd8\xff')
        r = self.c.get('/api/convert/%s/preview' % jid, headers=self.h)
        self.assertEqual((r.status_code, r.mimetype, r.data), (200, 'image/jpeg', b'\xff\xd8\xff'))
        self.assertEqual(self.c.get('/api/convert/%s/preview' % jid).status_code, 401)

    def test_old_routes_still_answer(self):
        self.assertEqual(self.c.get('/api/me').get_json(), {'signed_in': False})
        self.assertEqual(self.c.get('/').status_code, 200)
        self.assertEqual(self.c.post('/api/start').status_code, 403)


class Worker(unittest.TestCase):
    """States and failures of converter.convert_one with the heavy parts replaced."""

    def setUp(self):
        fresh()
        self.jdir = None

    def queued(self, fmt='tiff16', target='a.tif'):
        job = convert.new_job(UID, 'a.dng', 5, fmt, target)
        jdir = convert.job_dir(UID, job['id'])
        convert.append_chunk(UID, job['id'], 0, io.BytesIO(b'12345'), 5)
        return jdir, convert.read(jdir)

    def run_job(self, develop=None, stash=None, preview=b'JPEG', meta=None):
        jdir, job = self.queued()
        states = []
        real = convert.update

        def spy(d, **ch):
            if 'state' in ch:
                states.append(ch['state'])
            return real(d, **ch)

        def dev(raw, out, fmt):
            self.assertEqual(fmt, 'tiff16')
            open(out, 'wb').write(b'developed')
            return 40, 30
        fake = mock.Mock()
        fake.stash.side_effect = stash or (lambda p, n, progress=None: (progress(9, 9), ('FK.tif', 9))[1])
        with mock.patch.object(convert, 'update', spy), \
                mock.patch.object(r2c, 'develop', develop or dev), \
                mock.patch.object(r2c, 'raw_preview', return_value=preview), \
                mock.patch.object(r2c, 'raw_meta', return_value=meta or {'date': '2020-01-02 03:04:05'}), \
                mock.patch.object(r2c, 'Account'), mock.patch.object(r2c, 'Commons', return_value=fake):
            converter.convert_one(jdir, job)
        return jdir, states, fake

    def test_success_path(self):
        jdir, states, fake = self.run_job()
        self.assertEqual(states, ['converting', 'stashing', 'done'])
        job = convert.read(jdir)
        self.assertEqual((job['state'], job['filekey'], job['stashed_size'], job['progress']), ('done', 'FK.tif', 9, 1))
        self.assertEqual(job['meta'], {'date': '2020-01-02 03:04:05', 'width': 40, 'height': 30})
        self.assertEqual(sorted(os.listdir(jdir)), ['job.json', 'lock', 'preview.jpg'])  # raw and out are gone
        self.assertEqual(fake.stash.call_args[0][1], 'a.tif')

    def test_failures_and_their_codes(self):
        class LibRawFileUnsupportedError(Exception):
            pass

        def bad(raw, out, fmt):
            raise LibRawFileUnsupportedError('Unsupported file format')
        jdir, states, _ = self.run_job(develop=bad)
        job = convert.read(jdir)
        self.assertEqual((job['state'], job['code']), ('failed', 'converter-badraw'))
        self.assertEqual(sorted(os.listdir(jdir)), ['job.json', 'lock', 'preview.jpg'])

        def boom(raw, out, fmt):
            raise ValueError('x')
        self.assertEqual(convert.read(self.run_job(develop=boom)[0])['code'], 'converter-internal')

        def refused(p, n, progress=None):
            raise RuntimeError('chunk refused: {"result":"Warning"}')
        job = convert.read(self.run_job(stash=refused)[0])
        self.assertEqual((job['code'], job['state']), ('converter-stash', 'failed'))
        self.assertIn('chunk refused', job['error'])

        def login(p, n, progress=None):
            raise r2c.NeedsLogin('expired')
        self.assertEqual(convert.read(self.run_job(stash=login)[0])['code'], 'converter-needs-login')

        def oauth(p, n, progress=None):
            raise RuntimeError('mwoauth-invalid-authorization: bad')
        self.assertEqual(convert.read(self.run_job(stash=oauth)[0])['code'], 'converter-needs-login')

    def test_cancel_between_steps(self):
        def cancelling(raw, out, fmt):
            open(out, 'wb').write(b'x')
            open(os.path.join(os.path.dirname(raw), 'cancel'), 'w').close()
            return 1, 1
        jdir, states, fake = self.run_job(develop=cancelling)
        self.assertFalse(os.path.exists(jdir))
        self.assertEqual(states, ['converting'])
        fake.stash.assert_not_called()  # it stopped before the upload

    def test_cancel_during_stash(self):
        went_on = []

        def stashing(p, n, progress=None):
            open(os.path.join(os.path.dirname(p), 'cancel'), 'w').close()
            progress(1, 9)
            went_on.append(True)  # a real stash would be sending its next chunk here
            return 'FK', 9
        jdir, states, _ = self.run_job(stash=stashing)
        self.assertEqual(went_on, [])
        self.assertFalse(os.path.exists(jdir))
        self.assertNotIn('done', states)

    def test_no_preview(self):
        jdir, _, _ = self.run_job(preview=None)
        self.assertFalse(os.path.exists(os.path.join(jdir, 'preview.jpg')))
        self.assertIs(convert.read(jdir)['preview'], False)

    def test_queue_is_oldest_first_across_users(self):
        a = convert.new_job(UID, 'a.dng', 1, 'jpeg', 'a.jpg')
        b = convert.new_job(7, 'a.dng', 1, 'jpeg', 'a.jpg')
        convert.update(convert.job_dir(7, b['id']), created=1)
        for u, j in ((UID, a), (7, b)):
            convert.append_chunk(u, j['id'], 0, io.BytesIO(b'x'), 1)
        self.assertEqual(convert.next_queued()[1]['id'], b['id'])
        convert.update(convert.job_dir(7, b['id']), state='done')
        self.assertEqual(convert.next_queued()[1]['id'], a['id'])

    def test_restart_requeues_half_done_jobs(self):
        jdir, job = self.queued()
        convert.update(jdir, state='stashing', progress=0.7)
        self.assertEqual(convert.reset_stuck(), 1)
        self.assertEqual(convert.read(jdir)['state'], 'queued')
        os.remove(os.path.join(jdir, 'raw.dng'))
        convert.update(jdir, state='converting')
        convert.reset_stuck()
        self.assertEqual((convert.read(jdir)['state'], convert.read(jdir)['code']), ('failed', 'converter-internal'))

    def test_crash_loop_ends_in_failure(self):
        jdir, job = self.queued()
        self.assertNotIn('attempts', job)
        convert.update(jdir, state='converting', attempts=1)
        convert.reset_stuck()
        self.assertEqual(convert.read(jdir)['state'], 'queued')  # one crash: try again
        convert.update(jdir, state='converting', attempts=2)
        convert.reset_stuck()
        j = convert.read(jdir)
        self.assertEqual((j['state'], j['code']), ('failed', 'converter-internal'))
        self.assertFalse(os.path.exists(os.path.join(jdir, 'raw.dng')))
        self.assertIsNone(convert.next_queued())

    def test_attempts_counted_when_converting_starts(self):
        seen = []
        jdir, job = self.queued()
        with mock.patch.object(converter.r2c, 'raw_preview', side_effect=lambda p: seen.append(
                convert.read(jdir)['attempts']) or (_ for _ in ()).throw(RuntimeError('stop'))):
            converter.convert_one(jdir, job)
        self.assertEqual(seen, [1])

    def test_abandoned_receiving_job_expires_after_an_hour(self):
        a = convert.new_job(UID, 'a.dng', 5, 'jpeg', 'a.jpg')
        b = convert.new_job(UID, 'a.dng', 5, 'jpeg', 'a.jpg')
        ad = convert.job_dir(UID, a['id'])
        r2c.save(os.path.join(ad, 'job.json'), dict(convert.read(ad), changed=int(time.time()) - 3700))  # update() would reset it
        self.assertEqual(convert.cleanup(), 1)
        self.assertFalse(os.path.exists(convert.job_dir(UID, a['id'])))
        self.assertTrue(os.path.exists(convert.job_dir(UID, b['id'])))

    def test_total_declared_bytes_are_capped(self):
        for u in range(1, 13):
            convert.new_job(u, 'a.dng', 1 << 30, 'jpeg', 'a.jpg')
        with self.assertRaises(convert.ApiError) as cm:
            convert.new_job(99, 'a.dng', 1, 'jpeg', 'a.jpg')
        self.assertEqual(cm.exception.code, 'converter-busy')
        self.assertNotIn('minutes', cm.exception.info)

    def test_cleanup_after_48_hours(self):
        old = convert.new_job(UID, 'a.dng', 1, 'jpeg', 'a.jpg')
        new = convert.new_job(UID, 'a.dng', 1, 'jpeg', 'a.jpg')
        convert.update(convert.job_dir(UID, old['id']), created=int(time.time()) - 48 * 3600 - 5)
        orphan = os.path.join(convert.ROOT, str(UID), 'o' * 16)
        os.makedirs(orphan)
        os.utime(orphan, (time.time() - 49 * 3600,) * 2)
        young_orphan = os.path.join(convert.ROOT, str(UID), 'p' * 16)
        os.makedirs(young_orphan)
        self.assertEqual(convert.cleanup(), 2)
        self.assertFalse(os.path.exists(convert.job_dir(UID, old['id'])))
        self.assertFalse(os.path.exists(orphan))
        self.assertTrue(os.path.exists(convert.job_dir(UID, new['id'])))
        self.assertTrue(os.path.exists(young_orphan))
        self.assertEqual(convert.cleanup(now=time.time() + 49 * 3600), 2)

    def test_imports_without_the_heavy_libraries(self):
        import subprocess
        code = ('import sys; sys.modules["rawpy"]=None; sys.modules["pyexiv2"]=None; sys.modules["tifffile"]=None;'
                'sys.modules["imagecodecs"]=None; sys.modules["numpy"]=None; import convert, r2c; '
                'print("ok")')
        out = subprocess.run([sys.executable, '-c', code], cwd=HERE, env=dict(os.environ, HOME=HOME),
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), 'ok', out.stderr)


class Highlights(unittest.TestCase):
    """LibRaw's own brightness burns a hundredth of every picture: develop() must not leave it alone."""

    def test_the_setting_reaches_libraw(self):
        import numpy as np
        import rawpy
        raw = mock.MagicMock()
        raw.__enter__.return_value.postprocess.return_value = np.zeros((4, 6, 3), 'uint16')
        with tempfile.TemporaryDirectory() as d, mock.patch.object(rawpy, 'imread', return_value=raw), \
                mock.patch.object(r2c, 'copy_exif'):
            for fmt in r2c.FORMATS:
                r2c.develop('x.nef', os.path.join(d, 'o'), fmt)
        calls = raw.__enter__.return_value.postprocess.call_args_list
        self.assertEqual(len(calls), len(r2c.FORMATS))
        for c in calls:
            self.assertLessEqual(c[1]['auto_bright_thr'], 0.0001)
            self.assertTrue(c[1]['use_camera_wb'])

    def test_the_pages_say_how(self):
        self.assertIn(r2c.HOW, r2c.tiff_source('File:A.jpg', 'i', 'a.nef', 16, 'Nikon Z 7II'))
        self.assertIn('16 bits per channel', r2c.tiff_source('File:A.jpg', 'i', 'a.nef', 16))
        self.assertIn(r2c.HOW, r2c.DEVELOPED)


@unittest.skipUnless(os.path.exists(SAMPLE), 'no sample raw file')
class Develop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix='dev-')
        import numpy
        import pyexiv2
        cls.np, cls.px = numpy, pyexiv2
        cls.out = {}
        for fmt, ext in (('tiff16', 'tif'), ('tiff8', 'tif'), ('png16', 'png'), ('jpeg', 'jpg')):
            p = os.path.join(cls.dir, fmt + '.' + ext)
            cls.out[fmt] = (p, r2c.develop(SAMPLE, p, fmt))
        with pyexiv2.Image(SAMPLE) as i:
            cls.src = i.read_exif()

    def decode(self, fmt):
        p = self.out[fmt][0]
        import imagecodecs
        import tifffile
        if fmt.startswith('tiff'):
            return tifffile.imread(p)
        data = open(p, 'rb').read()
        return imagecodecs.png_decode(data) if fmt == 'png16' else imagecodecs.jpeg8_decode(data)

    def test_formats_decode_with_the_right_depth(self):
        want = {'tiff16': 'uint16', 'tiff8': 'uint8', 'png16': 'uint16', 'jpeg': 'uint8'}
        for fmt, dt in want.items():
            a = self.decode(fmt)
            self.assertEqual(str(a.dtype), dt, fmt)
            self.assertEqual(a.shape, (self.out[fmt][1][1], self.out[fmt][1][0], 3), fmt)
            self.assertGreater(a.max(), 0)
        magic = {'tiff16': (b'II*\x00', b'MM\x00*'), 'png16': (b'\x89PNG',), 'jpeg': (b'\xff\xd8\xff',)}
        for fmt, m in magic.items():
            self.assertTrue(open(self.out[fmt][0], 'rb').read(4).startswith(m), fmt)
        self.assertGreater(self.decode('png16').max(), 255)  # truly 16 bits, not 8 stored wide

    def test_eight_bits_are_rounded_not_cut(self):
        a16 = self.decode('tiff16').astype('uint32')
        a8 = self.decode('tiff8')
        rounded = ((a16 + 128) >> 8).clip(0, 255).astype('uint8')
        self.assertTrue((a8 == rounded).all())
        import numpy as np  # the memory-light formula in develop() equals the textbook one for every value
        v = np.arange(65536, dtype='uint16')
        self.assertTrue((((v >> 8) + ((v >> 7) & 1)).clip(0, 255) == ((v.astype('uint32') + 128) >> 8).clip(0, 255)).all())
        cut = (a16 >> 8).astype('uint8')
        self.assertFalse((a8 == cut).all())
        self.assertGreater(float(a8.mean()), float(cut.mean()))

    def test_png_matches_tiff_pixels(self):
        self.assertTrue((self.decode('png16') == self.decode('tiff16')).all())

    def test_jpeg_is_close_to_eight_bit_tiff(self):
        j, t = self.decode('jpeg').astype('float64'), self.decode('tiff8').astype('float64')
        # lossy and chroma-subsampled, so not pixel for pixel: same colours on average, same picture
        for ch in range(3):
            self.assertLess(abs(float(j[..., ch].mean()) - float(t[..., ch].mean())), 1.0)
            self.assertGreater(float(self.np.corrcoef(j[..., ch].ravel(), t[..., ch].ravel())[0, 1]), 0.97)
        size = os.path.getsize(self.out['jpeg'][0])
        self.assertLess(size, os.path.getsize(self.out['tiff8'][0]))

    def test_exif_round_trip_all_formats(self):
        for fmt in self.out:
            with self.px.Image(self.out[fmt][0]) as i:
                e = i.read_exif()
            for k in ('Exif.Photo.DateTimeOriginal', 'Exif.Image.Make', 'Exif.Image.Model'):
                self.assertEqual(e.get(k), self.src.get(k), (fmt, k))
            self.assertEqual(e['Exif.Image.Orientation'], '1', fmt)
            self.assertIn('LibRaw', e['Exif.Image.Software'], fmt)
            self.assertNotIn('Exif.Photo.MakerNote', e, fmt)
            self.assertEqual(e.get('Exif.Photo.ExposureTime'), self.src.get('Exif.Photo.ExposureTime'), fmt)

    def test_old_callers(self):
        p = os.path.join(self.dir, 'old8.tif')
        r2c.develop(SAMPLE, p, bits=8)
        import tifffile
        self.assertEqual(str(tifffile.imread(p).dtype), 'uint8')
        p = os.path.join(self.dir, 'old16.tif')
        r2c.develop(SAMPLE, p, 16)  # worker.py and redo16.py passed bits as the third argument
        self.assertEqual(str(tifffile.imread(p).dtype), 'uint16')
        p = os.path.join(self.dir, 'old8b.tif')
        r2c.develop(SAMPLE, p, 8)
        self.assertEqual(str(tifffile.imread(p).dtype), 'uint8')
        with self.assertRaises(ValueError):
            r2c.develop(SAMPLE, p, 'bmp')

    def test_meta_of_a_real_raw(self):
        m = r2c.raw_meta(SAMPLE, size=self.out['tiff16'][1])
        self.assertEqual(set(m), {'date', 'lat', 'lon', 'make', 'model', 'serial', 'artist', 'width', 'height'})
        self.assertEqual(m['date'], '2017-03-23 12:03:06')
        self.assertEqual((m['make'], m['model']), ('Apple', 'iPhone SE'))
        self.assertEqual((m['width'], m['height']), self.out['tiff16'][1])
        self.assertEqual(r2c.raw_meta(SAMPLE)['width'], 4032)

    def test_meta_gps_artist_serial_and_round_trip(self):
        p = os.path.join(self.dir, 'gps.dng')
        shutil.copy(SAMPLE, p)
        with self.px.Image(p) as i:
            i.modify_exif({'Exif.GPSInfo.GPSLatitude': '46/1 48/1 3000/100', 'Exif.GPSInfo.GPSLatitudeRef': 'S',
                           'Exif.GPSInfo.GPSLongitude': '71/1 12/1 0/1', 'Exif.GPSInfo.GPSLongitudeRef': 'W',
                           'Exif.Image.Artist': 'Example Person', 'Exif.Photo.BodySerialNumber': '1234567'})
        m = r2c.raw_meta(p)
        self.assertEqual((m['lat'], m['lon']), (-46.808333, -71.2))
        self.assertEqual((m['artist'], m['serial']), ('Example Person', '1234567'))
        for fmt, ext in (('tiff16', 'tif'), ('png16', 'png'), ('jpeg', 'jpg')):
            o = os.path.join(self.dir, 'gps.' + ext)
            r2c.develop(p, o, fmt)
            m2 = r2c.raw_meta(o)  # the developed file says the same
            self.assertEqual((m2['lat'], m2['lon'], m2['artist'], m2['serial']), (-46.808333, -71.2, 'Example Person', '1234567'), fmt)

    def test_gps_helper(self):
        self.assertEqual(r2c._gps('45/1 30/1 0/1', 'N', 'S'), 45.5)
        self.assertEqual(r2c._gps('45/1 30/1 0/1', 'S', 'S'), -45.5)
        self.assertEqual(r2c._gps('73/1 0/1 0/1', 'W', 'W'), -73.0)
        self.assertIsNone(r2c._gps(None, 'N', 'S'))
        self.assertEqual(r2c._gps('1/0 0/1 0/1', 'N', 'S'), 0.0)

    def test_preview_of_a_real_raw(self):
        jpg = r2c.raw_preview(SAMPLE)
        self.assertTrue(jpg.startswith(b'\xff\xd8'))
        self.assertIsNone(r2c.raw_preview(__file__))  # not a raw

    def test_copy_exif_survives_tags_a_format_refuses(self):
        # a tag the target format rejects must not stop the others being written
        real = self.px.Image.modify_exif
        calls = []

        def picky(self_, d):
            calls.append(len(d))
            if len(d) > 1 or 'Exif.Photo.ExposureTime' in d:
                raise RuntimeError('refused')
            return real(self_, d)
        p = os.path.join(self.dir, 'picky.jpg')
        r2c.develop(SAMPLE, p, 'jpeg')
        with mock.patch.object(self.px.Image, 'modify_exif', picky):
            r2c.copy_exif(SAMPLE, p)
        self.assertGreater(len(calls), 3)  # the whole set, then one by one
        with self.px.Image(p) as i:
            e = i.read_exif()
        self.assertEqual(e['Exif.Photo.DateTimeOriginal'], '2017:03:23 12:03:06')


@unittest.skipUnless(os.path.exists(SAMPLE2), 'no second sample raw file')
class DevelopNef(unittest.TestCase):
    def test_a_nef_in_every_format(self):
        d = tempfile.mkdtemp(prefix='nef-')
        for fmt, ext in (('tiff16', 'tif'), ('tiff8', 'tif'), ('png16', 'png'), ('jpeg', 'jpg')):
            o = os.path.join(d, 'a.' + ext)
            w, h = r2c.develop(SAMPLE2, o, fmt)
            self.assertEqual((w, h), (3899, 2616))
            m = r2c.raw_meta(o)
            self.assertEqual((m['date'], m['model']), ('2007-10-13 10:27:30', 'NIKON D200'), fmt)
            self.assertEqual(m['make'], 'NIKON CORPORATION')


class FakeResp:
    def __init__(self, data):
        self.data, self.status_code, self.ok, self.headers = data, 200, True, {}
        self.text = json.dumps(data)

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self, answers, info_size):
        self.headers, self.posts, self.gets, self.answers, self.info_size = {}, [], [], list(answers), info_size

    def get(self, url, params=None, timeout=None):
        self.gets.append(dict(params))
        if params.get('meta') == 'tokens':
            return FakeResp({'query': {'tokens': {'csrftoken': 'T+\\'}}})
        return FakeResp({'query': {'stashimageinfo': [{'size': self.info_size}]}})

    def post(self, url, data=None, files=None, timeout=None):
        self.posts.append((dict(data), files))
        return FakeResp({'upload': self.answers.pop(0)})


class Stash(unittest.TestCase):
    def setUp(self):
        self.f = os.path.join(tempfile.mkdtemp(prefix='stash-'), 'a.tif')
        open(self.f, 'wb').write(os.urandom(2500))

    def commons(self, answers, info_size=2500):
        c = r2c.Commons()
        c.s = FakeSession(answers, info_size)
        return c

    def test_every_chunk_carries_ignorewarnings_and_the_key(self):
        c = self.commons([{'result': 'Continue', 'filekey': 'k1'}, {'result': 'Continue', 'filekey': 'k1'},
                          {'result': 'Success', 'filekey': 'k2.tif'}])
        seen = []
        key, size = c.stash(self.f, 'Final name.tif', progress=lambda d, t: seen.append((d, t)), chunk_size=1000)
        self.assertEqual((key, size), ('k2.tif', 2500))
        posts = c.s.posts
        self.assertEqual(len(posts), 3)
        for i, (data, files) in enumerate(posts):
            self.assertEqual(data['ignorewarnings'], 1, i)
            self.assertEqual((data['action'], data['stash'], data['filename'], data['filesize']),
                             ('upload', 1, 'Final name.tif', 2500))
            self.assertEqual(data['offset'], i * 1000)
            self.assertEqual(data['token'], 'T+\\')
            self.assertEqual(len(files['chunk'][1]), 1000 if i < 2 else 500)
            self.assertNotIn('async', data)
            self.assertNotIn('text', data)  # never the publishing call
            self.assertEqual('filekey' in data, i > 0)
        self.assertEqual(posts[1][0]['filekey'], 'k1')
        self.assertEqual(posts[2][0]['filekey'], 'k1')
        self.assertEqual(seen, [(1000, 2500), (2000, 2500), (2500, 2500)])
        # the verification asked Commons what it holds
        last = c.s.gets[-1]
        self.assertEqual((last['prop'], last['siifilekey']), ('stashimageinfo', 'k2.tif'))

    def test_the_stash_size_is_verified(self):
        c = self.commons([{'result': 'Success', 'filekey': 'k'}], info_size=1000)
        with self.assertRaisesRegex(RuntimeError, 'holds 1000 bytes'):
            c.stash(self.f, 'a.tif')
        c = self.commons([{'result': 'Success', 'filekey': 'k'}], info_size=None)
        with self.assertRaises(RuntimeError):
            c.stash(self.f, 'a.tif')

    def test_a_warning_is_not_a_stash(self):
        c = self.commons([{'result': 'Warning', 'filekey': 'k', 'warnings': {'exists': 'x'}}])
        with self.assertRaisesRegex(RuntimeError, 'chunk refused'):
            c.stash(self.f, 'a.tif')

    def test_unfinished_stash_is_an_error(self):
        c = self.commons([{'result': 'Continue', 'filekey': 'k'}])
        with self.assertRaisesRegex(RuntimeError, 'did not finish'):
            c.stash(self.f, 'a.tif')

    def test_big_files_are_assembled_in_the_background(self):
        c = self.commons([{'result': 'Continue', 'filekey': 'k'}, {'result': 'Poll', 'filekey': 'k'},
                          {'result': 'Poll', 'stage': 'assembling'}, {'result': 'Success', 'filekey': 'k.tif'}])
        with mock.patch.object(r2c, 'ASYNC_OVER', 1000), mock.patch.object(r2c, 'POLL_WAIT', 0):
            key, _ = c.stash(self.f, 'a.tif', chunk_size=2000)
        self.assertEqual(key, 'k.tif')
        p = c.s.posts
        self.assertNotIn('async', p[0][0])
        self.assertEqual(p[1][0]['async'], 1)        # only the last chunk
        self.assertEqual((p[2][0]['checkstatus'], p[2][0]['filekey']), (1, 'k'))
        self.assertEqual(len(p), 4)

    def test_upload_for_the_old_callers_is_unchanged(self):
        # upload() keeps weighing warnings on its own: no ignorewarnings on chunks unless overwrite
        c = self.commons([{'result': 'Success', 'filekey': 'k'}, {'result': 'Success'}])
        c.upload(self.f, 'a.tif', 'text', 'comment')
        self.assertNotIn('ignorewarnings', c.s.posts[0][0])


# ---------------------------------------------------------------- video

HAVE_FFMPEG = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))


def pr_json(codec='h264', audio='aac', tags=None, stream_tags=None, w=1920, h=1080, rot=None, pix='yuv420p',
            duration='2.0'):
    """A sample of what ffprobe -print_format json says."""
    v = {'index': 0, 'codec_type': 'video', 'codec_name': codec, 'width': w, 'height': h, 'pix_fmt': pix,
         'tags': stream_tags or {}}
    if rot is not None:
        v['side_data_list'] = [{'side_data_type': 'Display Matrix', 'rotation': rot}]
    streams = [v]
    if audio:
        streams.append({'index': 1, 'codec_type': 'audio', 'codec_name': audio, 'channels': 2})
    return {'streams': streams, 'format': {'duration': duration, 'tags': tags or {}}}


class VideoUpload(Api):
    def test_a_video_job_stores_its_kind(self):
        r = self.create(name='Clip.MOV', fmt='webm', target='Clip.webm', size=3 << 30)
        self.assertEqual(r.status_code, 201)
        job = convert.read(convert.job_dir(UID, r.get_json()['id']))
        self.assertEqual((job['kind'], job['format'], job['ext']), ('video', 'webm', 'mov'))
        r = self.create(name='IMG.NEF')
        self.assertEqual(convert.read(convert.job_dir(UID, r.get_json()['id']))['kind'], 'raw')

    def test_every_video_extension_is_taken(self):
        self.assertEqual(video.VIDEO_EXTENSIONS, tuple(sorted(video.VIDEO_EXTENSIONS)))
        for ext in video.VIDEO_EXTENSIONS:
            r = self.create(name='A.' + ext.upper(), fmt='webm', target='A.webm')
            self.assertEqual(r.status_code, 201, ext)
            self.c.delete('/api/convert/' + r.get_json()['id'], headers=self.h)

    def test_format_and_kind_must_go_together(self):
        for bad in (dict(name='a.mp4', fmt='tiff16', target='a.tif'), dict(name='a.mp4', fmt='jpeg', target='a.jpg'),
                    dict(name='a.NEF', fmt='webm', target='a.webm'),
                    dict(name='a.mp4', fmt='webm', target='a.mp4'), dict(name='a.mp4', fmt='webm', target='a.tif'),
                    dict(name='a.mp4', fmt='webm', target='')):
            r = self.create(**bad)
            self.assertEqual((r.status_code, r.get_json()['code']), (400, 'converter-badrequest'), bad)

    def test_size_limits_are_per_kind(self):
        ok = self.create(name='a.mp4', fmt='webm', target='a.webm', size=4 << 30)
        self.assertEqual(ok.status_code, 201)
        self.c.delete('/api/convert/' + ok.get_json()['id'], headers=self.h)
        r = self.create(name='a.mp4', fmt='webm', target='a.webm', size=(4 << 30) + 1)
        self.assertEqual((r.status_code, r.get_json()['code']), (413, 'converter-too-big'))
        r = self.create(name='a.nef', size=(1 << 30) + 1)
        self.assertEqual((r.status_code, r.get_json()['code']), (413, 'converter-too-big'))

    def test_the_total_cap_still_counts_videos(self):
        for _ in range(3):
            self.assertEqual(self.create(name='a.mp4', fmt='webm', target='a.webm', size=4 << 30).status_code, 201)
        r = self.create(name='a.mp4', fmt='webm', target='a.webm', size=1)
        self.assertEqual((r.status_code, r.get_json()['code']), (429, 'converter-busy'))


class VideoMeta(unittest.TestCase):
    def test_iso6709(self):
        self.assertEqual(video.parse_iso6709('+46.8083-071.2000+050.000/'), (46.8083, -71.2))
        self.assertEqual(video.parse_iso6709('-33.8688+151.2093/'), (-33.8688, 151.2093))
        for bad in (None, '', 'nonsense', '+95.0000+010.0000/', '+46.0+200.0/', '+4648.5-07112.0/'):
            self.assertEqual(video.parse_iso6709(bad), (None, None), bad)

    def test_meta_of_a_phone_clip(self):
        meta = video.video_meta(pr_json(tags={
            'creation_time': '2024-05-01T14:20:30.000000Z',
            'com.apple.quicktime.creationdate': '2024-05-01T10:20:30-0400',
            'com.apple.quicktime.location.ISO6709': '+46.8083-071.2000+050.000/',
            'com.apple.quicktime.make': 'Acme', 'com.apple.quicktime.model': 'Phone 9'}))
        self.assertEqual(meta, dict(date='2024-05-01 10:20:30', lat=46.8083, lon=-71.2, make='Acme', model='Phone 9',
                                    serial=None, artist=None, width=1920, height=1080, duration=2.0))

    def test_meta_falls_back_to_utc_and_lacks_the_rest(self):
        meta = video.video_meta(pr_json(tags={'creation_time': '2020-01-02T03:04:05.000000Z'}))
        self.assertEqual((meta['date'], meta['lat'], meta['lon'], meta['make'], meta['model']),
                         ('2020-01-02 03:04:05', None, None, None, None))
        meta = video.video_meta(pr_json(tags={'creation_time': '1970-01-01T00:00:00.000000Z'}))
        self.assertIsNone(meta['date'])
        meta = video.video_meta(pr_json(stream_tags={'CREATION_TIME': '2021-06-07T08:09:10Z'}, duration='N/A'))
        self.assertEqual((meta['date'], meta['duration']), ('2021-06-07 08:09:10', None))

    def test_location_tag_of_other_makers(self):
        meta = video.video_meta(pr_json(tags={'location': '+10.5000-066.9000/'}))
        self.assertEqual((meta['lat'], meta['lon']), (10.5, -66.9))

    def test_a_turned_clip_reports_its_upright_size(self):
        self.assertEqual(video.rotation(pr_json(rot=-90)['streams'][0]), 90)
        meta = video.video_meta(pr_json(rot=-90))
        self.assertEqual((meta['width'], meta['height']), (1080, 1920))
        meta = video.video_meta(pr_json(rot=180))
        self.assertEqual((meta['width'], meta['height']), (1920, 1080))
        old = pr_json(stream_tags={'rotate': '270'})
        self.assertEqual(video.rotation(old['streams'][0]), 270)

    def test_copy_or_encode(self):
        self.assertEqual(video.plan(pr_json('h264', 'aac')), 'encode')
        self.assertEqual(video.plan(pr_json('hevc', None)), 'encode')
        self.assertEqual(video.plan(pr_json('vp9', 'opus')), 'copy')
        self.assertEqual(video.plan(pr_json('vp8', 'vorbis')), 'copy')
        self.assertEqual(video.plan(pr_json('av1', None)), 'copy')
        self.assertEqual(video.plan(pr_json('vp9', 'aac')), 'encode')   # the sound is what is wrong
        self.assertEqual(video.plan(pr_json('vp9', 'opus', rot=-90)), 'encode')  # WebM cannot say "turned"

    def test_the_command_line(self):
        a = video.ffmpeg_args('in.mov', 'out.webm', pr_json(tags={'creation_time': '2020-01-02T03:04:05Z'}), 'encode')
        self.assertEqual(a[a.index('-c:v') + 1], 'libvpx-vp9')
        self.assertEqual(a[a.index('-pix_fmt') + 1], 'yuv420p')
        self.assertIn('creation_time=2020-01-02T03:04:05Z', a)
        self.assertEqual(a[a.index('-map_metadata') + 1], '-1')
        self.assertIn('libopus', a)
        silent = video.ffmpeg_args('in.mov', 'out.webm', pr_json(audio=None), 'encode')
        self.assertIn('-an', silent)
        self.assertNotIn('libopus', silent)
        ten = video.ffmpeg_args('in.mov', 'out.webm', pr_json(pix='yuv420p10le'), 'encode')
        self.assertEqual(ten[ten.index('-pix_fmt') + 1], 'yuv420p10le')
        cp = video.ffmpeg_args('in.webm', 'out.webm', pr_json('vp9', 'opus'), 'copy')
        self.assertEqual(cp[cp.index('-c') + 1], 'copy')
        self.assertNotIn('libvpx-vp9', cp)
        for args in (a, silent, ten, cp):
            self.assertTrue(all(isinstance(x, str) for x in args))


@unittest.skipUnless(HAVE_FFMPEG, 'ffmpeg is not installed')
class VideoFiles(unittest.TestCase):
    """Real ffmpeg on clips of two seconds it makes itself."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix='r2c-video-')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def make(self, name, *extra, audio=True):
        import subprocess
        path = os.path.join(self.dir, name)
        args = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2']
        if audio:
            args += ['-f', 'lavfi', '-i', 'sine=frequency=440:duration=2']
        subprocess.run(args + list(extra) + [path], check=True, capture_output=True)
        return path

    def test_probe_refuses_what_is_not_a_video(self):
        junk = os.path.join(self.dir, 'junk.mp4')
        open(junk, 'wb').write(b'not a video at all' * 50)
        with self.assertRaises(video.BadVideo):
            video.probe(junk)
        sound = self.make('only.mka', '-c:a', 'libopus', '-map', '1:a')  # sound and no picture
        with self.assertRaises(video.BadVideo):
            video.probe(sound)

    def test_a_phone_style_clip_is_encoded(self):
        src = self.make('clip.mov', '-c:v', 'libx264', '-c:a', 'aac', '-pix_fmt', 'yuv420p',
                        '-metadata', 'creation_time=2024-05-01T14:20:30Z',
                        '-metadata', 'com.apple.quicktime.location.ISO6709=+46.8083-071.2000+050.000/')
        pr = video.probe(src)
        meta = video.video_meta(pr)
        self.assertEqual((meta['width'], meta['height'], meta['date']), (160, 120, '2024-05-01 14:20:30'))
        self.assertAlmostEqual(meta['duration'], 2.0, delta=0.3)
        out = os.path.join(self.dir, 'clip.webm')
        seen = []
        self.assertEqual(video.transcode(src, out, meta['duration'], seen.append, lambda: False, pr), 'encode')
        o = video.probe(out)
        self.assertEqual(video_names(o), ('vp9', 'opus'))
        self.assertEqual(o['format']['format_name'], 'matroska,webm')
        self.assertEqual(video.video_meta(o)['date'], '2024-05-01 14:20:30')  # the date survived -map_metadata -1
        self.assertTrue(seen and max(seen) <= 1.0)

    def test_vp9_and_opus_are_copied_not_encoded(self):
        src = self.make('already.webm', '-c:v', 'libvpx-vp9', '-c:a', 'libopus', '-b:v', '200k')
        out = os.path.join(self.dir, 'already-out.webm')
        self.assertEqual(video.transcode(src, out, 2.0, lambda f: None, lambda: False), 'copy')
        self.assertEqual(video_names(video.probe(out)), ('vp9', 'opus'))

    def test_no_sound_means_no_audio_stream(self):
        src = self.make('mute.mp4', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', audio=False)
        out = os.path.join(self.dir, 'mute.webm')
        video.transcode(src, out, 2.0, lambda f: None, lambda: False)
        self.assertEqual(video_names(video.probe(out)), ('vp9', None))

    def test_a_turned_clip_comes_out_upright(self):
        import subprocess
        plain = self.make('upright.mp4', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', audio=False)
        src = os.path.join(self.dir, 'turned.mp4')  # -display_rotation is an input option: remux with it
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-display_rotation:v', '90', '-i', plain, '-c', 'copy', src],
                       check=True, capture_output=True)
        pr = video.probe(src)
        meta = video.video_meta(pr)
        self.assertEqual((meta['width'], meta['height']), (120, 160))
        out = os.path.join(self.dir, 'turned.webm')
        video.transcode(src, out, 2.0, lambda f: None, lambda: False, pr)
        o = video.probe(out)
        s = video.video_stream(o)
        self.assertEqual((s['width'], s['height'], video.rotation(s)), (120, 160, 0))

    def test_cancel_kills_ffmpeg_and_leaves_no_file_to_finish(self):
        src = self.make('cancel.mov', '-c:v', 'libx264', '-pix_fmt', 'yuv420p')
        out = os.path.join(self.dir, 'cancel.webm')
        with self.assertRaises(video.Cancelled):
            video.transcode(src, out, 2.0, lambda f: None, lambda: True)

    def test_a_stuck_ffmpeg_is_killed(self):
        src = self.make('slow.mov', '-c:v', 'libx264', '-pix_fmt', 'yuv420p')
        out = os.path.join(self.dir, 'slow.webm')
        pr = video.probe(src)
        with mock.patch.object(time, 'time', side_effect=[0, 10 ** 9] + [10 ** 9] * 50):
            with self.assertRaises(video.Stuck):
                video.transcode(src, out, 1.0, lambda f: None, lambda: False, pr)

    def test_stuck_and_too_big_say_so_in_plain_words(self):
        code, info = converter.failure(video.Stuck('ffmpeg took longer than 60 seconds.'), 'develop')
        self.assertEqual(code, 'converter-internal')
        self.assertIn('too long', info)
        code, info = converter.failure(video.TooBig('x'), 'develop')
        self.assertEqual(code, 'converter-internal')
        self.assertIn('4 GiB', info)
        self.assertNotIn('TooBig', info)

    def test_time_limit_without_a_duration_follows_the_size(self):
        src = os.path.join(self.dir, 'big.bin')
        with open(src, 'wb') as f:
            f.truncate(1000 << 20)
        self.assertEqual(video.time_limit(src, 10), 900)
        self.assertEqual(video.time_limit(src, None), 2600)
        self.assertEqual(video.time_limit(os.path.join(self.dir, 'none'), None), 600)

    def test_the_preview_skips_a_cover_stream(self):
        import subprocess
        cover = os.path.join(self.dir, 'cover.jpg')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=red:size=64x48', '-frames:v', '1', cover],
                       check=True, capture_output=True)
        clip = self.make('clip2.mp4', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', audio=False)
        src = os.path.join(self.dir, 'covered.mkv')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', cover, '-i', clip, '-map', '0', '-map', '1', '-c', 'copy',
                        src], check=True, capture_output=True)
        pr = video.probe(src)  # muxers will not keep the flag on a first stream: set it as ffprobe would
        pr['streams'][0]['disposition'] = {'attached_pic': 1}
        self.assertEqual(video.video_stream(pr)['index'], 1)
        out = os.path.join(self.dir, 'covered.jpg')
        self.assertTrue(video.video_preview(src, out, 2.0, pr))
        r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=width,height', '-of', 'csv=p=0', out],
                           capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), '160,120')

    def test_the_preview(self):
        src = self.make('prev.mov', '-c:v', 'libx264', '-pix_fmt', 'yuv420p')
        out = os.path.join(self.dir, 'prev.jpg')
        self.assertTrue(video.video_preview(src, out, 2.0))
        self.assertEqual(open(out, 'rb').read(3), b'\xff\xd8\xff')
        short = self.make('short.mov', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-t', '0.5')
        out2 = os.path.join(self.dir, 'prev2.jpg')
        self.assertTrue(video.video_preview(short, out2, 0.5))  # shorter than a second: the first frame
        self.assertFalse(video.video_preview(os.path.join(self.dir, 'junk.mp4'), os.path.join(self.dir, 'x.jpg')))


def video_names(pr):
    v, a = video.video_stream(pr), video.audio_stream(pr)
    return v['codec_name'], a['codec_name'] if a else None


@unittest.skipUnless(HAVE_FFMPEG, 'ffmpeg is not installed')
class VideoWorker(unittest.TestCase):
    """converter.convert_one with a real clip and a stash that is only a spy."""

    def setUp(self):
        fresh()
        self.src = os.path.join(HOME, 'src.mov')
        import subprocess
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2', '-c:v', 'libx264', '-c:a', 'aac',
                        '-pix_fmt', 'yuv420p', self.src], check=True, capture_output=True)

    def queued(self, path=None):
        data = open(path or self.src, 'rb').read()
        job = convert.new_job(UID, 'clip.mov', len(data), 'webm', 'clip.webm')
        convert.append_chunk(UID, job['id'], 0, io.BytesIO(data), len(data))
        jdir = convert.job_dir(UID, job['id'])
        return jdir, convert.read(jdir)

    def run_job(self, path=None):
        jdir, job = self.queued(path)
        sent = []
        fake = mock.Mock()

        def stash(p, name, progress=None):
            sent.append((name, os.path.getsize(p), video.video_stream(video.probe(p))['codec_name']))
            progress(1, 1)
            return 'FK.webm', os.path.getsize(p)
        fake.stash.side_effect = stash
        with mock.patch.object(r2c, 'Account'), mock.patch.object(r2c, 'Commons', return_value=fake):
            converter.convert_one(jdir, job)
        return jdir, sent

    def test_a_video_goes_to_the_stash_as_webm(self):
        jdir, sent = self.run_job()
        job = convert.read(jdir)
        self.assertEqual((job['state'], job['filekey'], job['code']), ('done', 'FK.webm', None))
        self.assertEqual(sent[0][0], 'clip.webm')
        self.assertEqual(sent[0][2], 'vp9')
        self.assertEqual((job['meta']['width'], job['meta']['height']), (160, 120))
        self.assertIsNone(job['meta']['serial'])
        self.assertTrue(job['preview'])
        self.assertEqual(sorted(os.listdir(jdir)), ['job.json', 'lock', 'preview.jpg'])  # the video and the WebM are gone

    def test_an_unreadable_video_is_badvideo(self):
        junk = os.path.join(HOME, 'junk.bin')
        open(junk, 'wb').write(b'x' * 500)
        jdir, sent = self.run_job(junk)
        job = convert.read(jdir)
        self.assertEqual((job['state'], job['code']), ('failed', 'converter-badvideo'))
        self.assertEqual(sent, [])

    def test_cancel_while_ffmpeg_runs(self):
        jdir, job = self.queued()
        real = video.transcode

        def cancelling(src, out, duration, progress, cancelled, pr=None):
            open(os.path.join(jdir, 'cancel'), 'w').close()
            return real(src, out, duration, progress, cancelled, pr)
        fake = mock.Mock()
        with mock.patch.object(video, 'transcode', cancelling), mock.patch.object(r2c, 'Account'), \
                mock.patch.object(r2c, 'Commons', return_value=fake):
            converter.convert_one(jdir, job)
        self.assertFalse(os.path.exists(jdir))
        fake.stash.assert_not_called()

    def test_a_stuck_or_oversized_ffmpeg_is_internal(self):
        for exc in (video.Stuck('too long'), video.TooBig('over 4 GiB')):
            jdir, job = self.queued()
            with mock.patch.object(video, 'transcode', side_effect=exc), mock.patch.object(r2c, 'Account'), \
                    mock.patch.object(r2c, 'Commons'):
                converter.convert_one(jdir, job)
            self.assertEqual(convert.read(jdir)['code'], 'converter-internal')


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(HOME, ignore_errors=True)
