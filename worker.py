#!/usr/bin/env python3
"""raw2commons worker: scans when a user asks, then uploads one file at a time for every user
whose upload is running, taking turns. It runs as a continuous Toolforge job.

A user's folder (data/users/<id>/) holds:
  account.json  the OAuth tokens and the user name
  job.json      phase (scan / scanning / scanned / running / finished / needs_login), paused, counts
  queue.json    the matches found by the scan, and the starred raws without a JPG ('new')
  state.json    what happened to each JPG of the queue
  settings.json whether the photographs starred in the camera go up by themselves, and how
  starred.json  the shots published that way: never again, even if their page is deleted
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
import rawtiff

PAUSE = 20          # seconds between two uploads
AUTO_EVERY = 3 * 3600  # how often Internet Archive is looked at for new starred photographs
LIST_EVERY = 24 * 3600  # how often the user's uploads are listed again for those that were left out
TRIES = 5           # of a starred photograph, one per look, before it waits for its photographer
WORK = os.path.join(r2c.HOME, 'work')
scanning = set()
notes = threading.Lock()  # the scan of a user and their upload both write starred.json
CODE = [os.path.abspath(m) for m in (__file__, r2c.__file__, rawtiff.__file__)]


def scan(udir):
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    acc = r2c.Account(udir)
    user = acc.data.get('username')
    ia = job.get('ia_user', '')
    auto = bool(job.get('auto'))
    conf = r2c.settings(udir)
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
        since = conf.get('since', 0) if conf.get('starred') else float('inf')

        def unread(r):
            # A new raw without a rating is read again: it was seen by an older version, or could not be read.
            # So is one whose file was replaced.
            c = cache.get('%s/%s' % (r['item'], r['name']))
            return c is None or ('stars' not in c and r['mtime'] >= since) or ('md5' in c and c['md5'] != r['md5'])

        todo = [r for r in raws if unread(r)]
        done = len(raws) - len(todo)

        def read(r):
            try:
                return r, r2c.raw_exif(r['item'], r['name'])
            except Exception as e:
                return r, {'error': str(e)[:100]}

        with cf.ThreadPoolExecutor(8) as ex:
            for r, exif in ex.map(read, todo):
                cache['%s/%s' % (r['item'], r['name'])] = dict(exif, md5=r['md5'])
                done += 1
                if done % 50 == 0 or done == len(raws):
                    r2c.save(cache_path, cache)
                    r2c.update_job(udir, scan={'step': 'raws', 'items': len(items), 'raws': len(raws), 'done': done})
        r2c.save(cache_path, cache)
        for r in raws:
            r.update(cache.get('%s/%s' % (r['item'], r['name']), {}))

        made = r2c.load(os.path.join(udir, 'starred.json'), {}, strict=True)
        stars = conf.get('stars', r2c.STARS)
        wanted = r2c.candidates(raws, made, since, stars)
        shots = {r2c.shot(r) for r in wanted}
        if auto and (not shots or shots <= set(job.get('held') or [])
                     and time.time() - job.get('listed_at', 0) < LIST_EVERY):
            # Nothing new to publish: the user's uploads need not be listed. The queue only loses the
            # photographs that do not have their stars any more.
            path = os.path.join(udir, 'queue.json')
            queue = r2c.load(path, [])
            keep = [r for r in queue if not r.get('new') or r.get('shot') in shots]
            if len(keep) != len(queue):
                r2c.save(path, keep)
            rest(udir, auto)
            return
        c = r2c.Commons(acc)
        uploads = list(c.uploads(user, progress=lambda n: r2c.update_job(
            udir, scan={'step': 'commons', 'items': len(items), 'raws': len(raws), 'files': n})))
        cameras = r2c.own_cameras(c, {r['serial'] for r in wanted if r.get('serial')}, uploads, user)
        new, out, matched = r2c.starred(raws, uploads, made, since, user, cameras, stars)
        begun = {r['shot'] for r in new}
        found = [r for r in r2c.match(raws, uploads) if r['shot'] not in begun]
        if conf.get('starred'):
            # The JPG of these is on Commons. Should it be deleted there, the raw must not bring it back.
            with notes:
                made = r2c.load(os.path.join(udir, 'starred.json'), {}, strict=True)
                for s in matched + [r['shot'] for r in found]:
                    made.setdefault(s, {'matched': True})
                r2c.save(os.path.join(udir, 'starred.json'), made)
        r2c.save(os.path.join(udir, 'queue.json'), found + new)
        state = r2c.load(os.path.join(udir, 'state.json'), {})
        again = [r for r in new if state.get(r['title'], {}).get('result') == 'failed'
                 and state[r['title']].get('tries', 1) < TRIES]
        waiting = [r for r in new if r['title'] not in state]
        # 'found' stays through the looks that find nothing, for the page to show.
        job = r2c.update_job(udir, found={'items': len(items), 'raws': len(raws), 'files': len(uploads),
                                          'matches': len(found), 'starred': len(new), 'out': out[:100]},
                             listed_at=int(time.time()), held=sorted(shots - {r['shot'] for r in again + waiting}))
        r2c.log(udir, 'scan done: %d items, %d raws, %d JPGs, %d matches, %d starred, %d starred left out'
                % (len(items), len(raws), len(uploads), len(found), len(new), len(out)))
        if again or waiting:
            # Only these: the matches of the JPGs wait for the button, as always.
            end(udir, auto, phase='running', only='new',
                retry=sorted(set(job.get('retry') or []) | {r['title'] for r in again}))
        elif auto:
            rest(udir, auto)
        else:
            end(udir, auto, phase='scanned', only=None)
    except r2c.NeedsLogin as e:
        end(udir, False, phase='needs_login', error=str(e))
    except Exception as e:
        r2c.log(udir, 'scan failed:', e)
        traceback.print_exc()
        if auto:  # nobody is looking: the next look tries again
            rest(udir, auto)
        else:
            end(udir, auto, phase='scan_failed', error=str(e)[:300])
    finally:
        scanning.discard(udir)


def end(udir, auto, **change):
    """The end of a scan. Of one nobody asked for, not when the user pressed a button meanwhile: what they
    asked for stands."""
    if auto and not r2c.load(os.path.join(udir, 'job.json'), {}).get('auto'):
        return
    r2c.update_job(udir, auto=False, scanned_at=int(time.time()), **change)


def rest(udir, auto=False):
    """After a look or an upload nobody asked for: back to where the user had left the page."""
    state, conf = r2c.load(os.path.join(udir, 'state.json'), {}), r2c.settings(udir)
    left = any(state.get(r['title'], {}).get('result') not in r2c.SETTLED + ('failed',) and r2c.allowed(r, conf)
               for r in r2c.load(os.path.join(udir, 'queue.json'), []))
    end(udir, auto, phase='scanned' if left else 'finished', only=None, current=None)


def same_raw(state, queue, row):
    """The TIFF already uploaded from this row's raw for another JPG, or None."""
    for r in queue:
        st = state.get(r['title'], {})
        if r['title'] != row['title'] and r['item'] == row['item'] and r['raw'] == row['raw'] \
                and st.get('result') in ('uploaded', 'exists') and not st.get('jpg_only'):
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


def fetch(row, raw_path):
    with r2c.IA.get(r2c.ia_url(row['item'], row['raw']), stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(raw_path, 'wb') as f:
            shutil.copyfileobj(r.raw, f, 1 << 20)


def upload_starred(udir, c, user, row, conf, raw_path, jpg_path, tif_path):
    """Publishes the JPG and, unless the user wants only that, the TIFF of a raw starred in the camera. Each step is written down, so an
    interrupted one carries on, and a page someone deleted is not made again."""
    path = os.path.join(udir, 'starred.json')

    def note(**step):
        with notes:
            made = r2c.load(path, {}, strict=True)
            made[row['shot']] = dict(made.get(row['shot'], {}), at=int(time.time()), **step)
            r2c.save(path, made)

    jpg, known = row['title'], r2c.load(path, {}, strict=True).get(row['shot'], {}).get('jpg')
    page = c.page(jpg)
    if known and not page:
        note(gone=True)
        return {'result': 'gone'}
    if page and (page[4] != user or not (known or r2c.ia_url(row['item'], row['raw']) in page[1])):
        note(skipped=True)
        return {'result': 'skipped', 'why': 'another file has the name %s' % jpg}
    if page:
        jpg = page[0]  # it may have a real name by now
    alone = conf.get('formats') == 'jpg'
    tif, size = r2c.target(jpg), 0
    if not page or not (alone or c.exists(tif)):
        fetch(row, raw_path)
        # The last word is what the file itself says: it may have been replaced since it was read.
        with open(raw_path, 'rb') as f:
            head = r2c.read_head(f.read(r2c.HEAD))
        if (not row.get('begun') and head['stars'] != conf.get('stars', r2c.STARS)) or r2c.shot(dict(head, name=row['raw'])) != row['shot']:
            return {'result': 'skipped', 'why': 'its raw file was replaced and is not the one that had the stars'}
        meta = r2c.raw_meta(raw_path)
        camera = r2c.camera_name(meta['make'], meta['model'])
        about = (user, dict(row, title=jpg), meta['date'], camera, conf['category'], conf['license'])
        summary = 'starred in the camera, developed from its camera raw file at Internet Archive (raw2commons)'
        if not page:
            r2c.develop(raw_path, jpg_path, fmt='jpeg')
            size = os.path.getsize(jpg_path)
            note(pending=jpg)  # Commons may take it and the answer get lost
            c.upload(jpg_path, jpg[len('File:'):], r2c.starred_page(*about, alone=alone), 'Photograph ' + summary)
        note(jpg=jpg)
        if not alone and not c.exists(tif):
            r2c.develop(raw_path, tif_path, fmt='tiff16', keep_raw=True)
            size = os.path.getsize(tif_path)
            c.upload(tif_path, tif[len('File:'):], r2c.starred_page(*about, tif=True, inside=rawtiff.has_raw(tif_path)),
                     '16-bit TIFF of [[:%s]], %s' % (jpg, summary))
    if alone:
        note(jpg=jpg, done=True)
        try:  # a page made when the TIFF was still to come
            p = r2c.page_rev(c, jpg) if page and not c.exists(tif) else None
            line = r2c.tiff_gallery(row['title'])
            if p and line in p[1]:
                r2c.save_page(c, p[0], p[1].replace(line, ''), p[2], 'Other versions: there is no TIFF')
        except Exception as e:
            r2c.log(udir, 'taking the TIFF off %s failed: %s' % (jpg, e))
        return {'result': 'uploaded', 'file': jpg, 'mb': size >> 20, 'new': True, 'jpg_only': True}
    note(jpg=jpg, tif=tif)
    return {'result': 'uploaded', 'file': tif, 'mb': size >> 20, 'new': True}


def upload_one(udir):
    """Upload the next file of this user. False when there is nothing left."""
    job = r2c.load(os.path.join(udir, 'job.json'), {})
    queue = r2c.load(os.path.join(udir, 'queue.json'), [])
    state_path = os.path.join(udir, 'state.json')
    state = r2c.load(state_path, {})
    retry = set(job.get('retry') or [])
    only, conf = job.get('only'), r2c.settings(udir)
    # After a long pause the stars may be gone, or the photograph be on Commons already: look again first.
    stale = time.time() - job.get('scanned_at', 0) > AUTO_EVERY
    if stale and only == 'new' and conf.get('starred'):
        r2c.update_job(udir, phase='scan', auto=True, current=None)
        return False
    queue = [r for r in queue if r2c.allowed(r, conf) and not (stale and r.get('new'))]
    row = next((r for r in queue if (only != 'new' or r.get('new') or r['title'] in retry)
                and state.get(r['title'], {}).get('result') not in r2c.SETTLED
                and (state.get(r['title'], {}).get('result') != 'failed' or r['title'] in retry)), None)
    if not row and only == 'new':
        rest(udir)
        r2c.log(udir, 'the starred photographs are done')
        return False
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
    jpg_path = base + '.jpg'
    t = time.time()
    try:
        c = r2c.Commons(r2c.Account(udir))
        user = c.account.data.get('username')
        page = None if row.get('new') else c.page(key)
        m = r2c.load(os.path.join(udir, 'starred.json'), {}).get(row.get('shot'), {})
        mine = m.get('tif')
        if row.get('new'):
            result = upload_starred(udir, c, user, row, conf, raw_path, jpg_path, tif_path)
        elif not page:
            result = {'result': 'gone'}
        else:
            title, text, w, h, uploader = page
            name = r2c.target(title)
            if uploader and uploader != user:
                result = {'result': 'skipped', 'why': 'the JPG was uploaded by %s' % uploader}
            elif not r2c.own_work(text):
                result = {'result': 'skipped', 'why': 'the JPG is not marked as own work'}
            elif m.get('done') and conf.get('formats') == 'jpg' and r2c.DEVELOPED in text:
                # The JPG this made, which has another name by now.
                result = {'result': 'skipped', 'why': 'published from its starred raw, only as a JPG'}
            elif c.exists(name):
                result = {'result': 'exists', 'file': name}
            elif linked_original(c, text):
                result = {'result': 'exists', 'file': linked_original(c, text)}
            elif mine and c.exists(mine):  # an edit uploaded after the starred raw went up by itself
                result = {'result': 'skipped', 'file': mine, 'same_raw': True,
                          'why': 'its raw was starred in the camera: the original is already on Commons as %s' % mine}
            elif same_raw(state, queue, row):
                tif = same_raw(state, queue, row)
                result = {'result': 'skipped', 'file': tif, 'same_raw': True,
                          'why': 'another edit of the same raw: its original is already on Commons as %s' % tif}
            else:
                fetch(row, raw_path)
                rw, rh = r2c.develop(raw_path, tif_path, bits=bits, keep_raw=True)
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
                             r2c.describe(title, text, row['item'], row['raw'], bits, camera,
                                          rawtiff.has_raw(tif_path)),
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
        for p in (raw_path, tif_path, jpg_path):
            if os.path.exists(p):
                os.remove(p)
    if row.get('new') and result['result'] == 'failed':
        result.update(new=True, tries=state.get(key, {}).get('tries', 0) + 1)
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
            if phase in ('finished', 'scanned', 'scan_failed') and not job.get('paused') and job.get('ia_user') \
                    and time.time() - job.get('scanned_at', 0) > AUTO_EVERY and r2c.settings(udir).get('starred'):
                # 'only' from the start: signing in again in the middle must not start the other uploads.
                old = {'found': job['scan']} if 'found' not in job and (job.get('scan') or {}).get('step') == 'done' else {}
                r2c.update_job(udir, phase='scan', auto=True, only='new', scan={}, error=None, **old)
                continue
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
