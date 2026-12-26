#!/usr/bin/env python3
"""Links what raw2commons already uploaded for a user.

    links.py jpgs <user id>    each JPG gets its TIFF among its other versions
    links.py captions <user id>  each TIFF gets the captions of its JPG
    links.py tiffs <user id>   each TIFF gets the new source text (camera, direct link to the raw),
                               every JPG made from the same raw, and the captions and statements
                               of its JPG

Each part keeps what it has done in links-<part>.json in the user's folder and carries on from there.
"""
import json
import os
import re
import sys
import time

import r2c

part, uid = sys.argv[1], sys.argv[2]
udir = os.path.join(r2c.DATA, uid)
done_path = os.path.join(udir, 'links-%s.json' % part)


def pairs():
    """(jpg, tif, main) for every JPG with a TIFF: main is False for the other edits of the same raw,
    which Commons refused as duplicates of the TIFF made for the first one."""
    state = r2c.load(os.path.join(udir, 'state.json'), {})
    out = []
    for jpg, v in state.items():
        if v.get('jpg_only'):
            continue
        if v.get('result') == 'uploaded':
            out.append((jpg, v['file'], True))
        elif v.get('same_raw') and v.get('file'):
            out.append((jpg, v['file'], False))
        elif v.get('result') == 'failed' and '"duplicate"' in v.get('why', ''):
            m = re.search(r'"duplicate": \["((?:[^"\\]|\\.)+)"', v['why'])
            if m:
                out.append((jpg, 'File:' + r2c._norm(json.loads('"%s"' % m.group(1))), False))
    return out


def camera(c, tif):
    d = c.call('GET', action='query', titles=tif, prop='imageinfo', iiprop='metadata')
    ii = (d['query']['pages'][0].get('imageinfo') or [{}])[0]
    exif = next((m['value'] for m in ii.get('metadata') or [] if m['name'] == 'exif'), [])
    exif = {m['name']: m['value'] for m in exif} if isinstance(exif, list) else {}
    return r2c.camera_name(exif.get('Make'), exif.get('Model'))


def do_jpg(c, jpg, tif, main, queue, others):
    return r2c.link_jpg(c, jpg, tif)


def do_tif(c, jpg, tif, main, queue, others):
    if not main:
        return None
    p = r2c.page_rev(c, tif)
    if not p:
        return 'gone'
    title, text, ts = p
    row = queue.get(jpg)
    new = text
    if row and re.search(r'\|\s*source\s*=\s*\{\{own\}\}\. Unedited version of', text):
        src = r2c.tiff_source(jpg, row['item'], row['raw'], 16, camera(c, title), r2c.INSIDE in text)
        new = re.sub(r'(\|\s*source\s*=)[^\n]*', lambda m: m.group(1) + src, new, count=1)
    for other in others.get(r2c._norm(tif), []):
        new = r2c.add_other_version(new, other, 'Edited version') or new
    if new != text:
        r2c.save_page(c, title, new, ts, 'Source: the unprocessed raw file and its camera; other versions: '
                      'every edit made from it')
    n = r2c.copy_sdc(c, jpg, title)
    return 'done' + (', %d structured data' % n if n else '')


def do_captions(c, jpg, tif, main, queue, others):
    if not main:
        return None
    n = r2c.copy_captions(c, jpg, tif)
    return 'done' + (', %d captions' % n if n else '')


def main():
    c = r2c.Commons(r2c.Account(udir))
    queue = {r['title']: r for r in r2c.load(os.path.join(udir, 'queue.json'), [])}
    todo = pairs()
    others = {}
    for jpg, tif, main in todo:
        if not main:
            others.setdefault(r2c._norm(tif), []).append(jpg)
    done = r2c.load(done_path, {})
    step = {'jpgs': do_jpg, 'tiffs': do_tif, 'captions': do_captions}[part]
    r2c.log(udir, 'links %s: %d to do' % (part, len([t for t in todo if t[0] not in done])))
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else None
    for n, (jpg, tif, main) in enumerate(todo, 1):
        if jpg in done:
            continue
        if limit is not None:
            if limit == 0:
                break
            limit -= 1
        try:
            result = step(c, jpg, tif, main, queue, others)
        except r2c.NeedsLogin as e:
            r2c.log(udir, 'links %s stopped:' % part, e)
            sys.exit(1)
        except Exception as e:
            result = 'failed: %s' % str(e)[:200]
        if result is None:
            continue
        if not result.startswith('failed'):
            done = r2c.load(done_path, {})
            done[jpg] = result
            r2c.save(done_path, done)
        r2c.log(udir, 'links %s %d/%d %s %s' % (part, n, len(todo), result, jpg))
        time.sleep(4)
    r2c.log(udir, 'links %s finished' % part)


if __name__ == '__main__':
    main()
