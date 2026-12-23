#!/usr/bin/env python3
"""Uploads a new version of every TIFF a user already has from raw2commons: 16 bits per channel
and the camera's EXIF, in place of the first 8-bit version without metadata.

    redo16.py <user id> [how many]

What it has done is kept in redo16.json in the user's folder, so it carries on where it stopped.
It touches a file only if its latest version was uploaded by the same user.
"""
import os
import shutil
import sys
import time

import r2c

udir = os.path.join(r2c.DATA, sys.argv[1])
WORK = os.path.join(r2c.HOME, 'work')
done_path = os.path.join(udir, 'redo16.json')
COMMENT = ('16 bits per channel and the camera EXIF, developed again from its camera raw file at '
           'Internet Archive (raw2commons)')


def main():
    queue = {r['title']: r for r in r2c.load(os.path.join(udir, 'queue.json'), [])}
    state = r2c.load(os.path.join(udir, 'state.json'), {})
    done = r2c.load(done_path, {})
    todo = [(k, v['file']) for k, v in state.items()
            if v.get('result') == 'uploaded' and not v.get('jpg_only') and k not in done and k in queue]
    if len(sys.argv) > 2:
        todo = todo[:int(sys.argv[2])]
    c = r2c.Commons(r2c.Account(udir))
    user = c.account.data.get('username')
    r2c.log(udir, 'redo16: %d files to upload again' % len(todo))
    os.makedirs(WORK, exist_ok=True)
    for n, (key, name) in enumerate(todo, 1):
        row = queue[key]
        raw_path, tif_path = os.path.join(WORK, 'redo.raw'), os.path.join(WORK, 'redo.tif')
        t = time.time()
        try:
            page = c.page(name)
            if not page:
                result = 'gone'
            elif page[4] != user:
                result = 'skipped: last version by %s' % page[4]
            else:
                name, text = page[0], page[1]
                with r2c.IA.get(r2c.ia_url(row['item'], row['raw']), stream=True, timeout=600) as r:
                    r.raise_for_status()
                    with open(raw_path, 'wb') as f:
                        shutil.copyfileobj(r.raw, f, 1 << 20)
                r2c.develop(raw_path, tif_path, bits=16)
                c.upload(tif_path, name[len('File:'):], text, COMMENT, overwrite=True)
                if '8 bits per channel' in text:
                    c.call('POST', action='edit', title=name, nocreate=1, token=c.token(),
                           text=text.replace('8 bits per channel', '16 bits per channel'),
                           summary='16 bits per channel now (raw2commons)')
                result = 'uploaded'
        except r2c.NeedsLogin as e:
            r2c.log(udir, 'redo16 stopped:', e)
            return
        except Exception as e:
            result = 'failed: %s' % str(e)[:300]
        finally:
            for p in (raw_path, tif_path):
                if os.path.exists(p):
                    os.remove(p)
        done = r2c.load(done_path, {})
        if not result.startswith('failed'):
            done[key] = {'result': result, 'file': name, 'at': int(time.time())}
            r2c.save(done_path, done)
        r2c.log(udir, 'redo16 %d/%d %s %s (%ds)' % (n, len(todo), result, name, time.time() - t))
        if result.startswith('failed') and 'permissiondenied' in result:
            return
        time.sleep(10)
    r2c.log(udir, 'redo16 finished')


if __name__ == '__main__':
    main()
