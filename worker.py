#!/usr/bin/env python3
"""raw2commons worker: scans when a user asks, then uploads one file at a time for every user
whose upload is running, taking turns. It runs as a continuous Toolforge job.

A user's folder (data/users/<id>/) holds:
  account.json  the OAuth tokens and the user name
  job.json      phase (scan / scanning / scanned / running / finished / needs_login), paused, counts
  queue.json    the matches found by the scan
  state.json    what happened to each JPG of the queue
  log.txt
"""
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback

import r2c

PAUSE = 20          # seconds between two uploads
WORK = os.path.join(r2c.HOME, 'work')
scanning = set()
CODE = [os.path.abspath(__file__), os.path.abspath(r2c.__file__)]


def scan(udir):
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    acc = r2c.Account(udir)
    user = acc.data.get('username')
    ia = job.get('ia_user', '')
    try:
        r2c.update_job(udir, phase='scanning', scan={'step': 'items'})
        r2c.log(udir, 'scan of Internet Archive @%s for %s' % (ia.lstrip('@'), user))
        items = r2c.ia_items(ia)
        raws = []
        for n, item in enumerate(items, 1):
            raws += r2c.ia_raws(item)
            r2c.update_job(udir, scan={'step': 'items', 'items': len(items), 'done': n, 'raws': len(raws)})
        cache_path = os.path.join(udir, 'exif-cache.json')
        cache = r2c.load(cache_path, {})
        todo = [r for r in raws if '%s/%s' % (r['item'], r['name']) not in cache]
        done = len(raws) - len(todo)

        def read(r):
            try:
                return r, r2c.raw_exif(r['item'], r['name'])
            except Exception as e:
                return r, {'error': str(e)[:100]}

        with cf.ThreadPoolExecutor(8) as ex:
            for r, exif in ex.map(read, todo):
                cache['%s/%s' % (r['item'], r['name'])] = exif
                done += 1
                if done % 50 == 0 or done == len(raws):
                    r2c.save(cache_path, cache)
                    r2c.update_job(udir, scan={'step': 'raws', 'items': len(items), 'raws': len(raws), 'done': done})
        r2c.save(cache_path, cache)
        for r in raws:
            r.update(cache.get('%s/%s' % (r['item'], r['name']), {}))

        c = r2c.Commons(acc)
        uploads = list(c.uploads(user, progress=lambda n: r2c.update_job(
            udir, scan={'step': 'commons', 'items': len(items), 'raws': len(raws), 'files': n})))
        found = r2c.match(raws, uploads)
        r2c.save(os.path.join(udir, 'queue.json'), found)
        r2c.update_job(udir, phase='scanned', scan={'step': 'done', 'items': len(items), 'raws': len(raws),
                                                    'files': len(uploads), 'matches': len(found)})
        r2c.log(udir, 'scan done: %d items, %d raws, %d JPGs, %d matches'
                % (len(items), len(raws), len(uploads), len(found)))
    except r2c.NeedsLogin as e:
        r2c.update_job(udir, phase='needs_login', error=str(e))
    except Exception as e:
        r2c.log(udir, 'scan failed:', e)
        traceback.print_exc()
        r2c.update_job(udir, phase='scan_failed', error=str(e)[:300])
    finally:
        scanning.discard(udir)


def same_raw(state, queue, row):
    """The TIFF already uploaded from this row's raw for another JPG, or None."""
    for r in queue:
        st = state.get(r['title'], {})
        if r['title'] != row['title'] and r['item'] == row['item'] and r['raw'] == row['raw'] \
                and st.get('result') in ('uploaded', 'exists'):
            return st.get('file')
    return None


def duplicate_of(error):
    """The file Commons names when it refuses an upload as a duplicate, or None."""
    m = re.search(r'"duplicate": \["((?:[^"\\]|\\.)+)"', error)
    return 'File:' + r2c._norm(json.loads('"%s"' % m.group(1))) if m else None


def linked_original(c, text):
    """The unedited original the JPG's page already links to and that is on Commons, or None. It
    finds the TIFF of a JPG renamed after its upload, whose new name gives another target."""
    for f in re.findall(r'File:([^|\n\]]+' + re.escape(r2c.SUFFIX) + r')', text, re.I):
        title = 'File:' + r2c._norm(f)
        if c.exists(title):
            return title
    return None


def upload_one(udir):
    """Upload the next file of this user. False when there is nothing left."""
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    queue = r2c.load(os.path.join(udir, 'queue.json'), [])
    state_path = os.path.join(udir, 'state.json')
    state = r2c.load(state_path, {})
    retry = set(job.get('retry') or [])
    row = next((r for r in queue if state.get(r['title'], {}).get('result') not in r2c.SETTLED
                and (state.get(r['title'], {}).get('result') != 'failed' or r['title'] in retry)), None)
    if not row:
        r2c.update_job(udir, phase='finished', current=None)
        r2c.log(udir, 'finished')
        return False
    key, bits = row['title'], int(job.get('bits') or 16)
    r2c.update_job(udir, current={'file': key, 'raw': row['raw'], 'since': int(time.time())},
                   retry=sorted(retry - {key}))
    os.makedirs(WORK, exist_ok=True)
    base = os.path.join(WORK, '%s-%s' % (os.path.basename(udir), int(time.time())))
    raw_path, tif_path = base + '.' + row['raw'].rsplit('.', 1)[-1].lower(), base + '.tif'
    t = time.time()
    try:
        c = r2c.Commons(r2c.Account(udir))
        user = c.account.data.get('username')
        page = c.page(key)
        if not page:
            result = {'result': 'gone'}
        else:
            title, text, w, h, uploader = page
            name = r2c.target(title)
            if uploader and uploader != user:
                result = {'result': 'skipped', 'why': 'the JPG was uploaded by %s' % uploader}
            elif not r2c.own_work(text):
                result = {'result': 'skipped', 'why': 'the JPG is not marked as own work'}
            elif c.exists(name):
                result = {'result': 'exists', 'file': name}
            elif linked_original(c, text):
                result = {'result': 'exists', 'file': linked_original(c, text)}
            elif same_raw(state, queue, row):
                tif = same_raw(state, queue, row)
                result = {'result': 'skipped', 'file': tif, 'same_raw': True,
                          'why': 'another edit of the same raw: its original is already on Commons as %s' % tif}
            else:
                with r2c.IA.get(r2c.ia_url(row['item'], row['raw']), stream=True, timeout=600) as r:
                    r.raise_for_status()
                    with open(raw_path, 'wb') as f:
                        shutil.copyfileobj(r.raw, f, 1 << 20)
                rw, rh = r2c.develop(raw_path, tif_path, bits=bits)
                if w and h and (max(w, h) > max(rw, rh) * 1.01 or min(w, h) > min(rw, rh) * 1.01):
                    result = {'result': 'skipped', 'why': 'the JPG (%dx%d) is bigger than its raw (%dx%d): '
                              'a panorama or a stack' % (w, h, rw, rh)}
                else:
                    size = os.path.getsize(tif_path)
                    import pyexiv2
                    with pyexiv2.Image(tif_path) as im:
                        e = im.read_exif()
                    camera = r2c.camera_name(e.get('Exif.Image.Make'), e.get('Exif.Image.Model'))
                    c.upload(tif_path, name[len('File:'):],
                             r2c.describe(title, text, row['item'], row['raw'], bits, camera),
                             'Unedited original of [[%s]], developed from its camera raw file at Internet '
                             'Archive (raw2commons)' % title)
                    result = {'result': 'uploaded', 'file': name, 'mb': size >> 20}
                    try:  # the JPG points to its original, the original gets the JPG's structured data
                        r2c.link_jpg(c, title, name)
                        r2c.copy_sdc(c, title, name)
                    except Exception as e:
                        r2c.log(udir, 'linking %s failed: %s' % (name, e))
    except r2c.NeedsLogin as e:
        r2c.update_job(udir, phase='needs_login', error=str(e), current=None)
        r2c.log(udir, 'stopped:', e)
        return False
    except Exception as e:
        dup = duplicate_of(str(e))
        if dup:
            result = {'result': 'skipped', 'file': dup, 'same_raw': True,
                      'why': 'another edit of the same raw: its original is already on Commons as %s' % dup}
        elif 'permissiondenied' in str(e) or 'mwoauth' in str(e):
            r2c.update_job(udir, phase='needs_login', current=None,
                           error='Your sign-in does not allow uploading. Sign out and sign in again.',
                           retry=sorted(set(job.get('retry') or []) | {key}))
            r2c.log(udir, 'stopped, the sign-in lacks a right:', str(e)[:200])
            return False
        else:
            result = {'result': 'failed', 'why': str(e)[:300]}
    finally:
        for p in (raw_path, tif_path):
            if os.path.exists(p):
                os.remove(p)
    result['at'] = int(time.time())
    result['secs'] = int(time.time() - t)
    state = r2c.load(state_path, {})
    state[key] = result
    r2c.save(state_path, state)
    r2c.update_job(udir, current=None)
    r2c.log(udir, result['result'], key, result.get('why', ''))
    return True


def after_redo(udir):
    """When a user's redo16 job has ended (its last line in the log is 'redo16 finished', later than the
    time written in after-redo.todo), retry what it could not do, then link the TIFF pages."""
    todo = os.path.join(udir, 'after-redo.todo')
    if not os.path.exists(todo):
        return False
    since = open(todo).read().strip()
    with open(os.path.join(udir, 'log.txt'), encoding='utf-8') as f:
        lines = [l.rstrip() for l in f if ' redo16' in l]
    if not lines or not lines[-1].endswith('redo16 finished') or lines[-1] < since:
        return False
    uid = os.path.basename(udir)
    here = os.path.dirname(os.path.abspath(__file__))
    r2c.log(udir, 'after redo16: retrying its failures, then the TIFF pages')
    subprocess.run([sys.executable, os.path.join(here, 'redo16.py'), uid], cwd=here)
    subprocess.run([sys.executable, os.path.join(here, 'links.py'), 'tiffs', uid], cwd=here)
    os.remove(todo)
    nxt = os.path.join(r2c.HOME, 'oauth-next.cnf')
    if os.path.exists(nxt):  # the consumer version that may write captions: it needs a new sign-in
        os.replace(nxt, os.path.join(r2c.HOME, 'oauth.cnf'))
        open(os.path.join(udir, 'captions.todo'), 'w').close()
        r2c.update_job(udir, phase='needs_login', current=None,
                       error='The tool now copies captions too. Sign out and sign in again to allow it.')
        r2c.log(udir, 'switched to the new OAuth consumer; waiting for a new sign-in to copy the captions')
    return True


def captions(udir):
    """After a new sign-in, the captions of each JPG on its TIFF."""
    todo = os.path.join(udir, 'captions.todo')
    if not os.path.exists(todo):
        return False
    if r2c.load(os.path.join(udir, 'job.json'), {}).get('phase') == 'needs_login':
        return False
    here = os.path.dirname(os.path.abspath(__file__))
    done = subprocess.run([sys.executable, os.path.join(here, 'links.py'), 'captions', os.path.basename(udir)],
                          cwd=here).returncode == 0
    if done:
        os.remove(todo)
    else:  # the sign-in did not hold: wait for the next one
        r2c.update_job(udir, phase='needs_login', error='Sign in again so the tool can copy the captions.')
    return done


def main():
    os.makedirs(r2c.DATA, exist_ok=True)
    for f in os.listdir(WORK) if os.path.isdir(WORK) else ():  # what a stopped run left
        if not f.startswith('redo.'):  # but not the files of a redo16 job running beside
            os.remove(os.path.join(WORK, f))
    code = {f: os.path.getmtime(f) for f in CODE}
    for uid in os.listdir(r2c.DATA):  # a scan cut short by a restart starts again
        udir = os.path.join(r2c.DATA, uid)
        if r2c.load(os.path.join(udir, 'job.json'), {}).get('phase') == 'scanning':
            r2c.update_job(udir, phase='scan')
        r2c.update_job(udir, current=None) if os.path.exists(os.path.join(udir, 'job.json')) else None
    while True:
        did = False
        for uid in sorted(os.listdir(r2c.DATA)):
            udir = os.path.join(r2c.DATA, uid)
            job = r2c.load(os.path.join(udir, 'job.json'), {})
            phase = job.get('phase')
            if phase == 'scan' and udir not in scanning:
                scanning.add(udir)
                threading.Thread(target=scan, args=(udir,), daemon=True).start()
            if after_redo(udir) or captions(udir):
                did = True
            elif phase == 'running' and not job.get('paused'):
                try:
                    did = upload_one(udir) or did
                except Exception:
                    traceback.print_exc()
        time.sleep(PAUSE if did else 15)
        if any(os.path.getmtime(f) != t for f, t in code.items()):
            print('new code, exiting so the job starts again with it', flush=True)
            return


if __name__ == '__main__':
    main()
