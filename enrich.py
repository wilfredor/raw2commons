#!/usr/bin/env python3
"""Uploads a new version of the TIFFs a user already has from raw2commons, now with the values of the
camera's sensor inside (rawtiff.py), and says so on their pages.

    enrich.py <user id> [how many]

What it has done is kept in enrich.json in the user's folder, so it carries on where it stopped. It stops
before the next file when enrich.stop exists there. It touches a file only if its latest version was
uploaded by the same user, and leaves alone those whose page says that the data is there.
"""
import os
import re
import shutil
import sys
import time
import urllib.parse

import r2c
import rawtiff

# How the pages of the first uploads described the development.
OLD_HOW = 'developed with LibRaw (camera white balance, 16 bits per channel, no other adjustment)'
COMMENT = ("Now with the unprocessed data of the camera's sensor inside, and developed again without burning the "
           'highlights, from its camera raw file at Internet Archive (raw2commons)')
PASSES = 3
WORK = os.path.join(r2c.HOME, 'work')
RAW, TIF = os.path.join(WORK, 'redo.raw'), os.path.join(WORK, 'redo.tif')  # the worker leaves redo.* alone


def told(text, item):
    """The page text saying what the file is now, or None when its source is not as this tool wrote it."""
    if r2c.INSIDE in text:
        return text
    end = '([https://archive.org/details/%s item %s]).' % (item, item)
    if text.count(OLD_HOW) != 1 and text.count(r2c.HOW) != 1 or text.count(end) != 1:
        return None
    text = text.replace(OLD_HOW, 'developed with LibRaw (%s, 16 bits per channel, no other adjustment)' % r2c.HOW)
    return text.replace(end, end + ' ' + r2c.INSIDE)


def source(text):
    """{item, raw} from the link to the raw file on the page of its TIFF, or None: a JPG renamed since then
    has another title in the queue."""
    links = set(re.findall(r"'''\[https://archive\.org/download/([^/\s\]]+)/(\S+) [^\]\n]*\]'''", text))
    if len(links) != 1:
        return None
    item, raw = links.pop()
    return {'item': item, 'raw': urllib.parse.unquote(raw)}


def fetch(row):
    size = 0
    with r2c.IA.get(r2c.ia_url(row['item'], row['raw']), stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(RAW, 'wb') as f:
            shutil.copyfileobj(r.raw, f, 1 << 20)
            size = f.tell()
    if int(r.headers.get('Content-Length') or size) != size:
        raise RuntimeError('the raw file did not arrive whole')


def one(c, user, name, row):
    page = c.page(name)
    if not page:
        return 'gone'
    name = page[0]
    if page[4] != user:
        return 'skipped: last version by %s' % page[4]
    if r2c.INSIDE in page[1]:
        return 'there'
    row = row or source(page[1])
    if not row:
        return 'skipped: its page does not say which is its raw file'
    fetch(row)
    w, h = r2c.develop(RAW, TIF, keep_raw=True)
    if not rawtiff.has_raw(TIF):
        return 'skipped: its raw file has no plain mosaic'
    if page[2] and page[3] and sorted((page[2], page[3])) != sorted((w, h)):
        return 'skipped: it is %dx%d and its raw gives %dx%d' % (page[2], page[3], w, h)
    c.upload(TIF, name[len('File:'):], page[1], COMMENT, overwrite=True)
    for wait in (5, 30, 120, 0):  # the file is up: from here on, no failure may send it again
        try:
            title, text, ts = r2c.page_rev(c, name)
            new = told(text, row['item'])
            if new:
                r2c.save_page(c, title, new, ts,
                              "Source: the file now also contains the unprocessed data of the camera's sensor")
                return 'uploaded'
            break
        except Exception as e:
            print('the page of %s: %s' % (name, e), flush=True)
            time.sleep(wait)
    return 'uploaded, page to be written by hand'


def main(uid, most=None):
    udir = os.path.join(r2c.DATA, uid)
    done_path, stop = os.path.join(udir, 'enrich.json'), os.path.join(udir, 'enrich.stop')
    queue = {r['title']: r for r in r2c.load(os.path.join(udir, 'queue.json'), [])}
    state = r2c.load(os.path.join(udir, 'state.json'), {})
    c = r2c.Commons(r2c.Account(udir))
    user = c.account.data.get('username')
    os.makedirs(WORK, exist_ok=True)
    for _ in range(PASSES):  # Commons and Internet Archive have bad moments: what failed is tried again
        done = r2c.load(done_path, {})
        todo = [(k, v['file']) for k, v in sorted(state.items(), key=lambda i: -i[1].get('at', 0))
                if v.get('result') == 'uploaded' and not v.get('jpg_only')
                and (done.get(k) or {}).get('result', 'failed').startswith('failed')][:most]
        if not todo:
            break
        r2c.log(udir, 'enrich: %d files' % len(todo))
        for n, (key, name) in enumerate(todo, 1):
            if os.path.exists(stop):
                r2c.log(udir, 'enrich: stopped on request')
                return 0
            t = time.time()
            try:
                result = one(c, user, name, queue.get(key))
            except r2c.NeedsLogin as e:
                r2c.log(udir, 'enrich stopped:', e)
                return 1
            except Exception as e:
                result = 'failed: %s' % str(e)[:300]
            finally:
                for p in (RAW, TIF):
                    if os.path.exists(p):
                        os.remove(p)
            done[key] = {'result': result, 'file': name, 'at': int(time.time())}
            r2c.save(done_path, done)
            r2c.log(udir, 'enrich %d/%d %s %s (%ds)' % (n, len(todo), result, name, time.time() - t))
            if result.startswith('failed') and 'permissiondenied' in result:
                return 1
            time.sleep(5)
        if most:
            break
    r2c.log(udir, 'enrich finished')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None))
