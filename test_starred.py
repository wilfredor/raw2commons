#!/usr/bin/env python3
"""Tests of the photographs starred in the camera: python test_starred.py"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = tempfile.mkdtemp(prefix='r2c-star-')
os.environ['HOME'] = HOME
os.environ.pop('TOOL_DATA_DIR', None)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, 'web'))

import r2c  # noqa: E402
import worker  # noqa: E402
import app as webapp  # noqa: E402

CAT = 'Photographs to describe'
SINCE = 1000


def raw(name='DSC_0001.NEF', stars=5, mtime=2000, serial='111', dto='2026:12:23 10:00:00', sub='47', item='me-raw-1'):
    return {'item': item, 'name': name, 'md5': name, 'size': 60 << 20, 'mtime': mtime, 'stars': stars,
            'serial': serial, 'dto': dto, 'sub': sub, 'model': 'NIKON Z 7_2'}


def jpg(title='File:Other.jpg', serial='111', dto='2020:01:01 00:00:00', sub='10'):
    return {'title': title, 'serial': serial, 'dto': dto, 'sub': sub, 'model': 'NIKON Z 7_2'}


class Rating(unittest.TestCase):
    def test_reads_what_the_camera_writes(self):
        for data, stars in ((b'x<xmp:Rating>0</xmp:Rating>', 0), (b'<xmp:Rating>5</xmp:Rating>', 5),
                            (b'<xmp:Rating>-1</xmp:Rating>', -1), (b' xmp:Rating="5" ', 5), (b"xmp:Rating = '3'", 3),
                            (b'nothing here', 0), (b'<xmp:Rating>55</xmp:Rating>', 0),
                            (b'<MicrosoftPhoto:Rating>5</MicrosoftPhoto:Rating>', 0)):
            self.assertEqual(r2c.raw_stars(data), stars, data)


class Choice(unittest.TestCase):
    def pick(self, raws, uploads=None, made=None, since=SINCE):
        rows, out, _ = r2c.starred(raws, [jpg()] if uploads is None else uploads, made or {}, since, 'Me', {'111'})
        return [r['raw'] for r in rows], [o['raw'] for o in out]

    def test_only_five_stars(self):
        raws = [raw('S%d.NEF' % s, stars=s, sub=str(20 + s)) for s in (-1, 0, 1, 2, 3, 4, 5)]
        none = raw('NONE.NEF', sub='40')
        del none['stars']
        self.assertEqual(self.pick(raws + [none]), (['S5.NEF'], []))

    def test_another_number_of_stars(self):
        raws = [raw('S%d.NEF' % s, stars=s, sub=str(20 + s)) for s in (-1, 0, 1, 2, 3, 4, 5)]
        rows = r2c.starred(raws, [jpg()], {}, SINCE, 'Me', {'111'}, 3)[0]
        self.assertEqual([r['raw'] for r in rows], ['S3.NEF'])

    def test_only_what_came_after_turning_it_on(self):
        self.assertEqual(self.pick([raw('OLD.NEF', mtime=SINCE - 1), raw('NEW.NEF', mtime=SINCE, sub='48')])[0], ['NEW.NEF'])
        self.assertEqual(self.pick([raw()], since=float('inf')), ([], []))

    def test_a_camera_the_user_never_published_from_is_left_out(self):
        self.assertEqual(self.pick([raw(serial='999')]), ([], ['DSC_0001.NEF']))

    def test_only_own_photographs_vouch_for_a_camera(self):
        c = FakeCommons()
        FakeCommons.pages = {'File:A.jpg': ('{{own}}', 'Me'), 'File:B.jpg': ('from Flickr', 'Me'), 'File:C.jpg': ('{{own}}', 'Other')}
        up = [jpg('File:A.jpg', '1'), jpg('File:B.jpg', '2'), jpg('File:C.jpg', '3'), jpg('File:D.jpg', '4')]
        self.assertEqual(r2c.own_cameras(c, {'1', '2', '3', '4', '5'}, up, 'Me'), {'1'})

    def test_the_newest_copy_of_a_shot_decides(self):
        star, plain = raw(mtime=2000), raw('DSC_0001-2.NEF', stars=0, mtime=3000)
        for sub in ('47', '', '00'):
            both = [dict(star, sub=sub), dict(plain, sub=sub)]
            self.assertEqual(self.pick(both), ([], []), sub)
            self.assertEqual(self.pick(both[::-1]), ([], []), sub)
        self.assertEqual(self.pick([dict(star, mtime=3000), plain]), ([], []))
        self.assertEqual(self.pick([raw(stars=0), raw('DSC_0001-2.NEF', mtime=3000)])[0], ['DSC_0001-2.NEF'])

    def test_a_newer_copy_that_could_not_be_read_holds_it(self):
        bad = {'item': 'i', 'name': 'DSC_0001-2.NEF', 'md5': 'z', 'size': 1, 'mtime': 3000, 'error': 'HTTP 503'}
        self.assertEqual(self.pick([raw(), bad]), ([], []))

    def test_a_jpg_without_serial_number_at_the_same_time(self):
        for sub in ('470', ''):
            self.assertEqual(self.pick([raw()], uploads=[jpg(serial='', dto='2026:12:23 10:00:00', sub=sub)]), ([], ['DSC_0001.NEF']))
        self.assertEqual(self.pick([raw()], uploads=[jpg(serial='', dto='2026:12:23 10:00:00', sub='90')])[0], ['DSC_0001.NEF'])

    def test_a_shot_with_its_jpg_on_commons_is_left_to_match(self):
        same = jpg('File:Named.jpg', dto='2026:12:23 10:00:00', sub='470')
        self.assertEqual(self.pick([raw()], uploads=[same]), ([], []))
        other = jpg('File:Next.jpg', dto='2026:12:23 10:00:00', sub='520')
        self.assertEqual(self.pick([raw()], uploads=[other]), (['DSC_0001.NEF'], []))

    def test_no_fraction_and_a_photograph_of_the_same_second(self):
        self.assertEqual(self.pick([raw(sub='00')], uploads=[jpg(dto='2026:12:23 10:00:00', sub='52')])[1], ['DSC_0001.NEF'])
        self.assertEqual(self.pick([raw(sub='47')], uploads=[jpg(dto='2026:12:23 10:00:00', sub='')])[1], ['DSC_0001.NEF'])
        self.assertEqual(self.pick([raw(sub='00')])[0], ['DSC_0001.NEF'])

    def test_never_twice(self):
        self.assertEqual(self.pick([raw(), raw(item='me-raw-copy')])[0], ['DSC_0001.NEF'])
        self.assertEqual(self.pick([raw()], made={r2c.shot(raw()): {'jpg': 'x', 'tif': 'y'}}), ([], []))

    def test_no_serial_or_time(self):
        self.assertEqual(self.pick([raw(serial='')])[1], ['DSC_0001.NEF'])
        self.assertEqual(self.pick([raw(dto='')])[1], ['DSC_0001.NEF'])

    def test_name_and_page(self):
        row = r2c.starred([raw('sub/DSC_0001-2.NEF')], [jpg()], {}, SINCE, 'Me', {'111'})[0][0]
        self.assertEqual(row['title'], 'File:Photograph by Me, 2026-12-23 10-00-00 (DSC 0001-2).jpg')
        a = r2c.starred_page('Me', row, '2026-12-23 10:00:00', 'Nikon Z 7II', CAT, 'cc-zero')
        b = r2c.starred_page('Me', row, '2026-12-23 10:00:00', 'Nikon Z 7II', CAT, 'cc-zero', tif=True)
        for t in (a, b):
            self.assertIn('[[Category:%s]]' % CAT, t)
            self.assertIn('{{self|cc-zero}}', t)
            self.assertTrue(r2c.own_work(t))
            self.assertEqual(t.count('{{'), t.count('}}'))
        self.assertIn(r2c.target(row['title']), a)
        self.assertIn(row['title'] + '|', b)
        self.assertNotIn(r2c.TRACKING, a)
        alone = r2c.starred_page('Me', row, '2026-12-23 10:00:00', 'Nikon Z 7II', CAT, 'cc-zero', alone=True)
        self.assertNotIn(r2c.SUFFIX, alone)
        self.assertIn('|other versions=\n}}', alone)
        self.assertEqual(alone.count('{{'), alone.count('}}'))
        self.assertIn(r2c.TRACKING, b)


class FakeCommons:
    """Commons as the worker sees it, with a switch to make an upload fail."""
    pages, sent, listed, fail, lost = {}, [], [], None, False

    def __init__(self, account=None):
        self.account = mock.Mock(data={'username': 'Me'})

    def page(self, title):
        p = self.pages.get(title)
        return (title, p[0], 100, 80, p[1]) if p else None

    def exists(self, title):
        return title in self.pages

    def upload(self, path, name, text, comment, overwrite=False):
        if self.fail and self.lost and name.endswith(self.fail):
            self.sent.append(name)
            self.pages['File:' + name] = (text, 'Me')
            raise RuntimeError('timed out')
        if self.fail and name.endswith(self.fail):
            raise RuntimeError('no luck')
        assert os.path.getsize(path)
        self.sent.append(name)
        self.pages['File:' + name] = (text, 'Me')

    def uploads(self, user, progress=None):
        type(self).listed.append(1)
        yield jpg()
        yield from self.extra()

    extra = staticmethod(lambda: [])


class Flow(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(r2c.DATA, ignore_errors=True)
        self.udir = r2c.user_dir(7)
        FakeCommons.pages = {'File:Other.jpg': ('{{own}}', 'Me')}
        FakeCommons.sent, FakeCommons.listed, FakeCommons.fail, FakeCommons.lost = [], [], None, False
        FakeCommons.extra = staticmethod(lambda: [])
        self.raws = [raw(), raw('DSC_0002.NEF', stars=0, sub='60')]
        self.put('job.json', {'phase': 'finished', 'ia_user': 'me'})
        self.put('settings.json', {'starred': True, 'since': SINCE, 'ia_user': 'me', 'category': CAT, 'license': 'cc-zero'})
        self.read = []

        def exif(item, name):
            self.read.append(name)
            r = next(r for r in self.raws if r['name'] == name)
            return {k: r[k] for k in ('serial', 'dto', 'sub', 'model', 'stars')}

        def develop(src, out, fmt='tiff16', bits=None, keep_raw=False):
            import numpy
            import tifffile
            tifffile.imwrite(out, numpy.zeros((80, 100, 3), 'uint8'), photometric='rgb')
            return 100, 80

        def fetch(row, path):
            with open(path, 'wb') as f:
                f.write(json.dumps(next(r for r in self.raws if r['name'] == row['raw'])).encode())
        bare = lambda item: [{k: r[k] for k in ('item', 'name', 'md5', 'size', 'mtime')} for r in self.raws]
        for target, name, new in (
                (r2c, 'Commons', FakeCommons), (r2c, 'ia_items', lambda ia: ['me-raw-1']), (r2c, 'ia_raws', bare),
                (r2c, 'raw_exif', exif), (r2c, 'read_head', json.loads), (r2c, 'develop', develop), (r2c, 'link_jpg', mock.Mock()),
                (r2c, 'copy_sdc', mock.Mock()), (worker, 'fetch', fetch),
                (r2c, 'raw_meta', lambda p: {'date': '2026-12-23 10:00:00', 'make': 'NIKON CORPORATION', 'model': 'NIKON Z 7_2'})):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.put('account.json', {'username': 'Me', 'access_token': 't'})

    def put(self, name, data):
        r2c.save(os.path.join(self.udir, name), data)

    def get(self, name):
        return r2c.load(os.path.join(self.udir, name), {})

    def look(self, auto=True):
        r2c.update_job(self.udir, phase='scan', auto=auto, only='new' if auto else None)
        worker.scan(self.udir)
        n = 0
        while self.get('job.json')['phase'] == 'running' and n < 20:
            if not worker.upload_one(self.udir):
                break
            n += 1

    def test_the_starred_one_goes_up_as_jpg_and_tiff(self):
        self.look()
        self.assertEqual(FakeCommons.sent, ['Photograph by Me, 2026-12-23 10-00-00 (DSC 0001).jpg',
                                            'Photograph by Me, 2026-12-23 10-00-00 (DSC 0001) (original raw).tif'])
        job = self.get('job.json')
        self.assertEqual((job['phase'], job['only'], job['auto']), ('finished', None, False))

    def choose(self, **change):
        self.put('settings.json', dict(self.get('settings.json'), **change))

    def test_only_the_jpg(self):
        self.choose(formats='jpg')
        for _ in range(2):
            self.look()
        self.assertEqual([n[-3:] for n in FakeCommons.sent], ['jpg'])
        self.assertEqual(len(FakeCommons.listed), 1)
        t = 'File:' + FakeCommons.sent[0]
        self.assertNotIn('(original raw)', FakeCommons.pages[t][0])
        st = self.get('state.json')[t]
        self.assertEqual((st['result'], st['file']), ('uploaded', t))
        # nor does the button bring its TIFF, or take the JPG for the original of a later edit
        FakeCommons.pages['File:Edited.jpg'] = ('{{own}}', 'Me')
        FakeCommons.extra = staticmethod(lambda: [jpg(t, dto='2026:12:23 10:00:00', sub='470'),
                                                  jpg('File:Edited.jpg', dto='2026:12:23 10:00:00', sub='470')])
        self.look(auto=False)
        r2c.update_job(self.udir, phase='running')
        self.go()
        self.assertEqual(FakeCommons.sent[1:], ['Edited (original raw).tif'])

    def test_only_the_jpg_chosen_after_the_tiff_failed(self):
        FakeCommons.fail = '.tif'
        self.look()
        FakeCommons.fail = None
        self.choose(formats='jpg')
        t = 'File:' + FakeCommons.sent[0]
        self.assertIn('(original raw)', FakeCommons.pages[t][0])
        save = lambda c, title, text, ts, summary: FakeCommons.pages.__setitem__(title, (text, 'Me'))
        with mock.patch.object(r2c, 'page_rev', lambda c, x: (x, FakeCommons.pages[x][0], 'ts')), \
                mock.patch.object(r2c, 'save_page', save), \
                mock.patch.object(worker, 'fetch', side_effect=AssertionError('nothing to download')):
            for _ in range(2):
                self.look()
        self.assertEqual(len(FakeCommons.sent), 1)
        self.assertTrue(self.get('state.json')[t]['jpg_only'])
        self.assertIn('|other versions=\n}}', FakeCommons.pages[t][0])
        self.assertEqual(self.get('job.json')['phase'], 'finished')

    def test_a_lone_jpg_that_was_renamed_gets_no_tiff(self):
        for formats, sent in (('jpg', 1), ('both', 2)):
            self.setUp()
            self.choose(formats='jpg')
            self.look()
            FakeCommons.pages['File:Real name.jpg'] = FakeCommons.pages.pop('File:' + FakeCommons.sent[0])
            self.later('File:Real name.jpg')
            self.choose(formats=formats)
            self.look(auto=False)
            r2c.update_job(self.udir, phase='running')
            self.go()
            self.assertEqual(len(FakeCommons.sent), sent, formats)

    def test_a_photograph_begun_is_finished_with_other_stars(self):
        FakeCommons.fail = '.tif'
        self.look()
        FakeCommons.fail = None
        self.choose(stars=3, since=9000)
        self.look()
        self.assertEqual([n[-3:] for n in FakeCommons.sent], ['jpg', 'tif'])

    def test_a_photograph_begun_waits_while_it_is_off(self):
        FakeCommons.fail = '.tif'
        self.look()
        FakeCommons.fail = None
        self.later('File:' + FakeCommons.sent[0])
        self.choose(starred=False)
        self.look(auto=False)
        self.assertEqual(len(FakeCommons.sent), 1)
        self.assertEqual([r.get('new') for r in self.get('queue.json')], [None])  # as any JPG: the button

    def test_one_not_begun_is_not_let_in_by_other_stars(self):
        FakeCommons.fail = '.jpg'
        self.look()
        FakeCommons.fail = None
        self.choose(stars=3, since=9000)
        self.look()
        r2c.update_job(self.udir, phase='running', only=None, retry=[r['title'] for r in self.get('queue.json')])
        self.go()
        self.assertEqual(FakeCommons.sent, [])

    def test_the_stars_the_user_chose(self):
        self.raws[0]['stars'], self.raws[1]['stars'] = 4, 3
        self.choose(stars=3)
        self.look()
        self.assertEqual([('0002' in n) for n in FakeCommons.sent], [True, True])

    def test_the_maintenance_scripts_leave_a_lone_jpg(self):
        self.choose(formats='jpg')
        self.look()
        with mock.patch.object(sys, 'argv', ['links.py', 'tiffs', '7']):
            sys.modules.pop('links', None)
            import links
        self.assertEqual(links.pairs(), [])

    def test_the_next_look_does_nothing_and_does_not_list_commons(self):
        self.look()
        self.look()
        self.assertEqual((len(FakeCommons.sent), len(FakeCommons.listed)), (2, 1))
        self.assertEqual(self.get('job.json')['phase'], 'finished')
        self.assertEqual(self.get('job.json')['found']['starred'], 1)

    def test_a_page_deleted_on_commons_is_not_made_again(self):
        self.look()
        FakeCommons.pages = {'File:Other.jpg': ('{{own}}', 'Me')}
        self.look()
        self.look(auto=False)
        self.assertEqual(len(FakeCommons.sent), 2)

    def test_a_jpg_deleted_before_its_tiff_went_up_ends_there(self):
        FakeCommons.fail = '.tif'
        self.look()
        FakeCommons.fail = None
        FakeCommons.pages = {'File:Other.jpg': ('{{own}}', 'Me')}
        for _ in range(3):
            self.look()
        self.assertEqual(len(FakeCommons.sent), 1)
        self.assertEqual(len(FakeCommons.listed), 2)

    def test_other_matches_wait_for_the_button(self):
        self.raws.append(raw('DSC_0003.NEF', stars=0, sub='80'))
        FakeCommons.pages['File:Mine.jpg'] = ('{{own}}', 'Me')
        FakeCommons.extra = staticmethod(lambda: [jpg('File:Mine.jpg', dto='2026:12:23 10:00:00', sub='800')])
        self.look()
        self.assertEqual(len(FakeCommons.sent), 2)
        self.assertEqual(self.get('job.json')['phase'], 'scanned')
        r2c.update_job(self.udir, phase='running')
        while worker.upload_one(self.udir):
            pass
        self.assertEqual(FakeCommons.sent[2:], ['Mine (original raw).tif'])

    def test_a_tiff_that_failed_is_tried_again_and_the_jpg_is_not(self):
        FakeCommons.fail = '.tif'
        self.look()
        self.assertEqual(len(FakeCommons.sent), 1)
        FakeCommons.fail = None
        # now its JPG shows among the user's uploads
        t = 'File:' + FakeCommons.sent[0]
        FakeCommons.extra = staticmethod(lambda: [jpg(t, dto='2026:12:23 10:00:00', sub='470')])
        self.look(auto=False)
        self.assertEqual([n[-3:] for n in FakeCommons.sent], ['jpg', 'tif'])
        self.assertIn('Developed with LibRaw', FakeCommons.pages['File:' + FakeCommons.sent[1]][0])

    def test_an_automatic_look_also_retries_the_tiff(self):
        FakeCommons.fail = '.tif'
        self.look()
        FakeCommons.fail = None
        t = 'File:' + FakeCommons.sent[0]
        FakeCommons.extra = staticmethod(lambda: [jpg(t, dto='2026:12:23 10:00:00', sub='470')])
        self.look()
        self.assertEqual([n[-3:] for n in FakeCommons.sent], ['jpg', 'tif'])

    def test_gives_up_after_some_tries(self):
        FakeCommons.fail = '.jpg'
        for _ in range(worker.TRIES + 3):
            self.look()
        state = list(self.get('state.json').values())
        self.assertEqual((len(state), state[0]['tries']), (1, worker.TRIES))

    def test_a_name_taken_by_someone_else(self):
        t = 'File:Photograph by Me, 2026-12-23 10-00-00 (DSC 0001).jpg'
        FakeCommons.pages[t] = ('another photograph', 'Other')
        self.look()
        self.assertEqual(FakeCommons.sent, [])
        self.assertEqual(self.get('state.json')[t]['result'], 'skipped')

    def test_turned_off(self):
        self.put('settings.json', {'starred': False, 'since': SINCE, 'category': CAT, 'license': 'cc-zero'})
        self.look(auto=False)
        self.assertEqual(FakeCommons.sent, [])

    def test_turned_off_while_it_waits(self):
        r2c.update_job(self.udir, phase='scan', auto=True, only='new')
        worker.scan(self.udir)
        self.assertEqual(self.get('job.json')['phase'], 'running')
        self.put('settings.json', {'starred': False})
        self.assertFalse(worker.upload_one(self.udir))
        r2c.update_job(self.udir, phase='running', only=None)
        self.assertFalse(worker.upload_one(self.udir))
        self.assertEqual(FakeCommons.sent, [])

    def test_a_failed_look_leaves_the_page_as_it_was(self):
        with mock.patch.object(r2c, 'ia_items', side_effect=RuntimeError('down')):
            self.look()
        self.assertEqual(self.get('job.json')['phase'], 'finished')

    def test_old_entries_without_a_rating(self):
        r = {k: self.raws[0][k] for k in ('serial', 'dto', 'sub', 'model')}
        self.put('exif-cache.json', {'me-raw-1/DSC_0001.NEF': r, 'me-raw-1/DSC_0002.NEF': dict(r, sub='60')})
        self.raws[1]['mtime'] = SINCE - 1
        self.look()
        self.assertEqual(self.read, ['DSC_0001.NEF'])  # only the one uploaded since then is read again
        self.assertEqual(len(FakeCommons.sent), 2)

    def test_a_raw_that_could_not_be_read_is_read_again(self):
        self.put('exif-cache.json', {'me-raw-1/DSC_0001.NEF': {'error': 'HTTP 503'}})
        self.look()
        self.assertEqual(len(FakeCommons.sent), 2)

    def later(self, name='File:Mine.jpg', sub='470'):
        FakeCommons.extra = staticmethod(lambda: [jpg(name, dto='2026:12:23 10:00:00', sub=sub)])

    def go(self):
        while worker.upload_one(self.udir):
            pass

    def test_a_raw_replaced_by_another_photograph(self):
        self.put('settings.json', {'starred': False})
        self.look(auto=False)
        self.raws[0].update(stars=0, mtime=3000, md5='other', dto='2026:12:24 10:00:00')
        self.put('settings.json', {'starred': True, 'since': SINCE, 'ia_user': 'me', 'category': CAT, 'license': 'cc-zero'})
        self.look()
        self.assertEqual(FakeCommons.sent, [])
        self.assertEqual(self.read.count('DSC_0001.NEF'), 2)
        self.assertEqual(self.get('exif-cache.json')['me-raw-1/DSC_0001.NEF']['stars'], 0)

    def test_a_raw_replaced_between_the_look_and_the_upload(self):
        for change in ({'stars': 0}, {'dto': '2026:12:24 10:00:00'}):
            self.setUp()
            r2c.update_job(self.udir, phase='scan', auto=True, only='new')
            worker.scan(self.udir)
            self.raws[0].update(change)
            self.go()
            self.assertEqual(FakeCommons.sent, [], change)
            self.assertEqual(list(self.get('state.json').values())[0]['result'], 'skipped')

    def test_stars_taken_away_while_it_waits(self):
        FakeCommons.fail = '.jpg'
        self.look()
        FakeCommons.fail = None
        self.raws.append(raw('DSC_0001-2.NEF', stars=0, mtime=3000))
        self.look()
        self.assertEqual([r for r in self.get('queue.json') if r.get('new')], [])
        self.assertEqual(FakeCommons.sent, [])

    def test_turned_off_and_on_forgets_what_was_queued(self):
        r2c.update_job(self.udir, phase='scan', auto=True, only='new')
        worker.scan(self.udir)
        self.put('settings.json', dict(self.get('settings.json'), since=9000))
        r2c.update_job(self.udir, phase='running', only=None)
        self.go()
        self.assertEqual(FakeCommons.sent, [])

    def test_another_archive_account_turns_it_off(self):
        self.put('job.json', {'phase': 'finished', 'ia_user': 'someone'})
        self.look()
        self.assertEqual(FakeCommons.sent, [])

    def test_a_jpg_deleted_on_commons_is_not_brought_back(self):
        FakeCommons.pages['File:Mine.jpg'] = ('{{own}}', 'Me')
        self.later()
        self.look()
        del FakeCommons.pages['File:Mine.jpg']
        FakeCommons.extra = staticmethod(lambda: [])
        self.look()
        self.look(auto=False)
        self.assertEqual(FakeCommons.sent, [])

    def test_nor_when_its_raw_is_there_with_two_ratings(self):
        self.raws.append(raw('DSC_0001-2.NEF', mtime=3000))
        self.raws[0]['stars'] = 0
        self.later()
        self.look()
        FakeCommons.extra = staticmethod(lambda: [])
        self.look(auto=False)
        self.assertEqual(FakeCommons.sent, [])

    def test_the_answer_of_the_jpg_got_lost(self):
        FakeCommons.fail, FakeCommons.lost = '.jpg', True
        self.look()
        FakeCommons.fail = None
        self.later('File:' + FakeCommons.sent[0])
        self.look()
        self.assertEqual([n[-3:] for n in FakeCommons.sent], ['jpg', 'tif'])

    def test_an_edit_uploaded_after_the_first_try_failed(self):
        FakeCommons.fail = '.jpg'
        self.look()
        FakeCommons.fail = None
        FakeCommons.pages['File:Mine.jpg'] = ('{{own}}', 'Me')
        self.later()
        self.look()
        self.assertEqual(FakeCommons.sent, [])
        self.assertEqual([r['title'] for r in self.get('queue.json')], ['File:Mine.jpg'])

    def test_after_a_long_pause_it_looks_again_first(self):
        FakeCommons.pages['File:Mine.jpg'] = ('{{own}}', 'Me')
        self.raws.append(raw('DSC_0003.NEF', stars=0, sub='80'))
        self.later(sub='800')
        for only, sent in (('new', []), (None, ['Mine (original raw).tif'])):
            r2c.update_job(self.udir, phase='scan', auto=True, only='new', listed_at=0)
            worker.scan(self.udir)
            r2c.update_job(self.udir, phase='running', only=only, scanned_at=0)
            self.go()
            self.assertEqual(FakeCommons.sent, sent)
            self.assertEqual(self.get('job.json')['phase'], 'finished' if only is None else 'scan')

    def test_the_jpg_was_renamed_before_its_tiff(self):
        FakeCommons.fail = '.tif'
        self.look()
        FakeCommons.fail = None
        old = 'File:' + FakeCommons.sent[0]
        FakeCommons.pages['File:Real name.jpg'] = FakeCommons.pages.pop(old)
        self.later('File:Real name.jpg')
        real = FakeCommons.page
        with mock.patch.object(FakeCommons, 'page', lambda s, t: real(s, 'File:Real name.jpg' if t == old else t)):
            self.look()
        self.assertEqual(FakeCommons.sent[1:], ['Real name (original raw).tif'])

    def test_a_button_pressed_during_a_look_stands(self):
        FakeCommons.pages['File:Mine.jpg'] = ('{{own}}', 'Me')
        self.raws.append(raw('DSC_0003.NEF', stars=0, sub='80'))
        self.later(sub='800')
        r2c.update_job(self.udir, phase='scan', auto=True, only='new')
        real = FakeCommons.uploads

        def pressed(s, *a, **k):
            r2c.update_job(self.udir, phase='running', only=None, auto=False)
            return real(s, *a, **k)
        with mock.patch.object(FakeCommons, 'uploads', pressed):
            worker.scan(self.udir)
        self.assertEqual((self.get('job.json')['phase'], self.get('job.json')['only']), ('running', None))
        self.go()
        self.assertIn('Mine (original raw).tif', FakeCommons.sent)

    def test_what_was_left_out_does_not_list_commons_every_time(self):
        self.raws[0]['serial'] = '999'
        for _ in range(3):
            self.look()
        self.assertEqual(len(FakeCommons.listed), 1)
        r2c.update_job(self.udir, listed_at=time.time() - worker.LIST_EVERY - 1)
        self.look()
        self.assertEqual(len(FakeCommons.listed), 2)

    def test_without_starred_photographs_commons_is_never_listed(self):
        self.raws[0]['stars'] = 0
        self.look()
        r2c.update_job(self.udir, listed_at=0)
        self.look()
        self.assertEqual(FakeCommons.listed, [])

    def test_a_scan_by_hand_ends_on_its_summary(self):
        self.put('settings.json', {})
        self.look(auto=False)
        self.assertEqual(self.get('job.json')['phase'], 'scanned')

    def loop(self, job):
        """One turn of main() with this job; what it left in job.json."""
        self.put('job.json', dict({'ia_user': 'me'}, **job))
        with mock.patch.object(worker.time, 'sleep', side_effect=KeyboardInterrupt), \
                mock.patch.object(worker.threading, 'Thread'), self.assertRaises(KeyboardInterrupt):
            worker.main()
        return self.get('job.json')

    def test_when_it_looks_by_itself(self):
        now = time.time()
        for phase in ('finished', 'scanned', 'scan_failed'):
            j = self.loop({'phase': phase, 'scan': {'step': 'done', 'matches': 3}})
            self.assertEqual((j['phase'], j['auto'], j['only'], j['found']['matches']), ('scan', True, 'new', 3))
            self.assertEqual(self.loop({'phase': phase, 'scanned_at': now})['phase'], phase)
            self.assertEqual(self.loop({'phase': phase, 'paused': True})['phase'], phase)
        self.assertEqual(self.loop({'phase': 'needs_login'})['phase'], 'needs_login')
        self.put('settings.json', {'starred': False})
        self.assertEqual(self.loop({'phase': 'finished'})['phase'], 'finished')

    def test_an_edit_uploaded_later_gets_no_second_tiff(self):
        self.look()
        FakeCommons.pages['File:Edited.jpg'] = ('{{own}}', 'Me')
        FakeCommons.extra = staticmethod(lambda: [jpg('File:Edited.jpg', dto='2026:12:23 10:00:00', sub='470')])
        self.look(auto=False)
        r2c.update_job(self.udir, phase='running')
        while worker.upload_one(self.udir):
            pass
        self.assertEqual(len(FakeCommons.sent), 2)
        self.assertEqual(self.get('state.json')['File:Edited.jpg']['result'], 'skipped')


class Settings(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(r2c.DATA, ignore_errors=True)
        self.udir = r2c.user_dir(7)
        r2c.save(os.path.join(self.udir, 'job.json'), {'ia_user': 'me', 'phase': 'finished'})
        self.c = webapp.app.test_client()
        with self.c.session_transaction(base_url='https://x') as s:
            s['uid'] = 7
        p = mock.patch.object(r2c, 'Commons')
        self.commons = p.start()
        self.commons.return_value.exists.return_value = True
        self.addCleanup(p.stop)

    def post(self, body, header=True):
        return self.c.post('/api/settings', json=body, base_url='https://x',
                           headers={'X-Requested-With': 'raw2commons'} if header else {})

    def saved(self):
        return r2c.settings(self.udir)

    def test_on_off_and_since(self):
        self.assertEqual(self.post({'starred': True, 'category': ' category: To_describe ', 'license': 'cc-zero'}).status_code, 200)
        s = self.saved()
        self.assertEqual((s['starred'], s['category'], s['license']), (True, 'To describe', 'cc-zero'))
        self.assertAlmostEqual(s['since'], time.time(), delta=5)
        r2c.save(os.path.join(self.udir, 'settings.json'), dict(s, since=5))
        self.post({'starred': True, 'category': 'Other', 'license': 'cc-by-4.0'})
        self.assertEqual((self.saved()['since'], self.saved()['category']), (5, 'Other'))
        self.post({'starred': False})
        self.assertFalse(self.saved()['starred'])
        self.post({'starred': True, 'category': 'Other', 'license': 'cc-by-4.0'})
        self.assertGreater(self.saved()['since'], 5)  # what came while it was off stays out

    def test_stars_and_formats(self):
        ok = {'starred': True, 'category': 'A', 'license': 'cc-zero'}
        self.post(ok)
        self.assertEqual((self.saved()['stars'], self.saved()['formats']), (5, 'both'))
        r2c.save(os.path.join(self.udir, 'settings.json'), dict(self.saved(), since=5))
        self.post(dict(ok, stars=5, formats='jpg'))
        self.assertEqual((self.saved()['since'], self.saved()['formats']), (5, 'jpg'))
        self.post(ok)  # a page loaded before these options existed
        self.assertEqual((self.saved()['since'], self.saved()['formats']), (5, 'jpg'))
        self.post(dict(ok, stars=4))
        self.assertEqual(self.saved()['stars'], 4)
        self.assertGreater(self.saved()['since'], 5)
        before = self.saved()
        for bad in ({'stars': 0}, {'stars': -1}, {'stars': 6}, {'stars': '5'}, {'stars': True}, {'stars': None},
                    {'formats': 'tif'}, {'formats': []}):
            self.assertEqual(self.post(dict(ok, **bad)).status_code, 400, bad)
        self.assertEqual(self.saved(), before)

    def test_settings_saved_before_these_options(self):
        r2c.save(os.path.join(self.udir, 'settings.json'),
                 {'starred': True, 'since': 5, 'ia_user': 'me', 'category': 'A', 'license': 'cc-zero'})
        self.post({'starred': True, 'category': 'A', 'license': 'cc-zero', 'stars': 5, 'formats': 'both'})
        self.assertEqual(self.saved()['since'], 5)

    def test_refused(self):
        for body in ({'starred': True, 'license': 'cc-zero'}, {'starred': True, 'category': 'A]] {{x}}', 'license': 'cc-zero'},
                     {'starred': True, 'category': 'A', 'license': 'gpl'}, {'starred': True, 'category': 'Category:', 'license': 'cc-zero'}):
            self.assertEqual(self.post(body).status_code, 400, body)
        self.commons.return_value.exists.return_value = False
        self.assertEqual(self.post({'starred': True, 'category': 'Typo', 'license': 'cc-zero'}).status_code, 400)
        self.assertEqual(self.saved(), {})
        self.assertEqual(self.post({'starred': False}, header=False).status_code, 403)

    def test_what_the_page_gets(self):
        r2c.save(os.path.join(self.udir, 'queue.json'), [{'title': 'File:A.jpg'}, {'title': 'File:B.jpg', 'new': True, 'mtime': 9}])
        r2c.save(os.path.join(self.udir, 'state.json'), {'File:A.jpg': {'result': 'uploaded'}, 'File:Gone.jpg': {'result': 'uploaded'}})
        d = self.c.get('/api/me', base_url='https://x').get_json()
        self.assertEqual((d['total'], d['pending']), (1, 0))
        r2c.save(os.path.join(self.udir, 'settings.json'), {'starred': True, 'ia_user': 'me', 'since': 9})
        d = self.c.get('/api/me', base_url='https://x').get_json()
        self.assertEqual((d['total'], d['pending']), (2, 1))

    def test_retry_during_a_starred_upload(self):
        post = lambda path: self.c.post(path, json={}, base_url='https://x', headers={'X-Requested-With': 'raw2commons'})
        job = lambda: r2c.load(os.path.join(self.udir, 'job.json'), {})
        r2c.save(os.path.join(self.udir, 'queue.json'), [{'title': 'File:A.jpg'}])
        r2c.save(os.path.join(self.udir, 'state.json'), {'File:F.jpg': {'result': 'failed'}})
        r2c.update_job(self.udir, phase='running', only='new', auto=True)
        post('/api/retry')
        self.assertEqual((job()['only'], job()['retry'], job()['auto']), ('new', ['File:F.jpg'], False))
        r2c.update_job(self.udir, phase='needs_login')
        post('/api/retry')
        self.assertEqual(job()['only'], 'new')
        r2c.update_job(self.udir, phase='running', scanned_at=5)
        self.c.post('/api/pause', json={'pause': True}, base_url='https://x', headers={'X-Requested-With': 'raw2commons'})
        self.assertEqual((job()['paused'], job()['scanned_at']), (True, 5))
        post('/api/pause')
        self.assertEqual((job()['paused'], job()['scanned_at']), (False, 0))
        r2c.update_job(self.udir, phase='finished')
        post('/api/retry')
        self.assertIsNone(job()['only'])
        r2c.update_job(self.udir, only='new', auto=True)
        post('/api/start')
        self.assertEqual((job()['only'], job()['auto']), (None, False))

    def test_needs_the_archive_account(self):
        r2c.save(os.path.join(self.udir, 'job.json'), {})
        self.assertEqual(self.post({'starred': True, 'category': 'A', 'license': 'cc-zero'}).status_code, 400)


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(HOME, ignore_errors=True)
