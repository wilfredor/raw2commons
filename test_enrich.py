"""Tests of the pass that puts the sensor data into the TIFFs already published."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import enrich
import r2c

END = "'''[https://archive.org/download/it/a.nef a.nef]''' at the Internet Archive ([https://archive.org/details/it item it])."
OLD = '{{Information\n|source={{own}}. Unedited version of [[:File:A.jpg]], %s from the unprocessed raw file as the camera ' \
      'recorded it: %s\n|author=[[User:Me]]\n}}' % (enrich.OLD_HOW, END)


class Told(unittest.TestCase):
    def test_the_page_becomes_the_one_of_a_new_upload(self):
        new = enrich.told(OLD, 'it')
        self.assertIn(r2c.tiff_source('File:A.jpg', 'it', 'a.nef', 16, inside=True), new)
        self.assertTrue(new.endswith('\n|author=[[User:Me]]\n}}'))
        self.assertEqual(enrich.told(new, 'it'), new)

    def test_a_page_written_by_someone_is_not_touched(self):
        self.assertIsNone(enrich.told('|source={{own}}', 'it'))
        self.assertIsNone(enrich.told(OLD, 'other'))


class Fake:
    def __init__(self):
        self.pages = {'File:%s (original raw).tif' % n: [OLD, 'Me'] for n in 'ABC'}
        self.sent, self.fail = [], {}
        self.account = mock.Mock(data={'username': 'Me'})

    def page(self, t):
        return (t, self.pages[t][0], 100, 80, self.pages[t][1]) if t in self.pages else None

    def upload(self, path, name, text, comment, overwrite=False):
        assert overwrite
        if self.fail.get(name, 0):
            self.fail[name] -= 1
            raise RuntimeError('a bad moment')
        self.sent.append(name)


class Pass(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.u = os.path.join(self.dir, '7')
        os.mkdir(self.u)
        self.put('queue.json', [{'title': 'File:%s.jpg' % n, 'item': 'it', 'raw': 'a.nef'} for n in 'ABCD'])
        self.put('state.json', {'File:%s.jpg' % n: {'result': r, 'file': 'File:%s (original raw).tif' % n, 'at': i}
                                for i, (n, r) in enumerate([('A', 'uploaded'), ('B', 'uploaded'), ('C', 'uploaded'),
                                                            ('D', 'skipped')])})
        self.c = Fake()
        self.raw, self.size, self.saves = True, (100, 80), []

        def save(c, title, text, ts, summary):
            self.saves.append(title)
            self.c.pages[title][0] = text
        for obj, name, new in ((r2c, 'DATA', self.dir), (r2c, 'Account', mock.Mock()), (r2c, 'Commons', lambda a: self.c),
                               (r2c, 'develop', lambda *a, **k: self.size), (r2c, 'page_rev', lambda c, t: (t, self.c.pages[t][0], 'ts')),
                               (r2c, 'save_page', save), (enrich, 'fetch', lambda row: None), (enrich, 'WORK', self.dir),
                               (enrich.rawtiff, 'has_raw', lambda p: self.raw), (enrich.time, 'sleep', lambda s: None)):
            p = mock.patch.object(obj, name, new)
            p.start()
            self.addCleanup(p.stop)

    def put(self, name, data):
        with open(os.path.join(self.u, name), 'w') as f:
            json.dump(data, f)

    def done(self):
        return {k[5]: v['result'] for k, v in r2c.load(os.path.join(self.u, 'enrich.json'), {}).items()}

    def test_all_newest_first_and_only_once(self):
        enrich.main('7', 1)
        self.assertEqual(self.c.sent, ['C (original raw).tif'])
        enrich.main('7')
        enrich.main('7')
        self.assertEqual([n[0] for n in self.c.sent], ['C', 'B', 'A'])
        self.assertEqual(len(self.saves), 3)
        self.assertEqual(self.done(), dict.fromkeys('ABC', 'uploaded'))

    def test_what_is_left_alone(self):
        self.c.pages['File:A (original raw).tif'][1] = 'Someone'
        self.c.pages['File:B (original raw).tif'][0] += r2c.INSIDE
        del self.c.pages['File:C (original raw).tif']
        enrich.main('7')
        self.assertEqual((self.c.sent, self.saves), ([], []))
        self.assertEqual(self.done(), {'A': 'skipped: last version by Someone', 'B': 'there', 'C': 'gone'})

    def test_a_jpg_renamed_since_then(self):
        self.put('queue.json', [])
        rows = []
        with mock.patch.object(enrich, 'fetch', rows.append):
            enrich.main('7')
        self.assertEqual(rows, [{'item': 'it', 'raw': 'a.nef'}] * 3)
        self.assertEqual(len(self.c.sent), 3)
        self.assertEqual(enrich.source("'''[https://archive.org/download/i/d%20e/f%C3%A9.nef d e/fé.nef]'''"),
                         {'item': 'i', 'raw': 'd e/fé.nef'})
        self.assertIsNone(enrich.source('nothing'))

    def test_no_sensor_data_or_another_size_sends_nothing(self):
        self.raw = False
        enrich.main('7')
        self.assertEqual(self.c.sent, [])
        os.remove(os.path.join(self.u, 'enrich.json'))
        self.raw, self.size = True, (120, 80)
        enrich.main('7')
        self.assertEqual(self.c.sent, [])

    def test_a_failure_is_tried_again(self):
        self.c.fail['B (original raw).tif'] = 1
        enrich.main('7')
        self.assertEqual([n[0] for n in self.c.sent], ['C', 'A', 'B'])

    def test_a_page_that_cannot_be_saved_does_not_send_the_file_again(self):
        with mock.patch.object(r2c, 'save_page', side_effect=RuntimeError('no')), mock.patch('builtins.print'):
            enrich.main('7')
            enrich.main('7')
        self.assertEqual(len(self.c.sent), 3)
        self.assertEqual(set(self.done().values()), {'uploaded, page to be written by hand'})

    def test_it_stops_when_asked(self):
        self.put('enrich.stop', 1)
        enrich.main('7')
        self.assertEqual(self.c.sent, [])


class SentTwice(unittest.TestCase):
    """Commons can answer 504 to an upload it did save; the next try is told that nothing changes."""

    def send(self, warnings, overwrite=True):
        calls = []

        def call(method, **p):
            calls.append(p)
            if p.get('stash'):
                return {'upload': {'result': 'Success', 'filekey': 'k'}}
            if p.get('ignorewarnings'):
                return {'upload': {'result': 'Success'}}
            return {'upload': {'result': 'Warning', 'warnings': warnings, 'filekey': 'k'}}
        c = r2c.Commons.__new__(r2c.Commons)
        c.call, c.token = call, lambda: 't'
        with tempfile.NamedTemporaryFile() as f:
            f.write(b'x')
            f.flush()
            c.upload(f.name, 'A.tif', '', '', overwrite=overwrite)
        return sum(not p.get('stash') for p in calls)

    def test_the_same_file_counts_as_sent(self):
        self.assertEqual(self.send({'exists': 'A.tif', 'nochange': {}}), 1)

    def test_a_new_version_is_still_sent(self):
        self.assertEqual(self.send({'exists': 'A.tif'}), 2)

    def test_other_warnings_still_stop_it(self):
        for warnings, over in (({'exists': 'A.tif', 'duplicate': ['B.tif']}, True), ({'exists': 'A.tif', 'nochange': {}}, False)):
            with self.assertRaises(RuntimeError):
                self.send(warnings, over)


if __name__ == '__main__':
    unittest.main()
