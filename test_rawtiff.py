"""Tests of the TIFF that carries the sensor data. RAW_SAMPLES can name raw files, separated by ':'."""
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

import numpy as np
import rawpy
import tifffile

import r2c
import rawtiff

MATRIX = [[1.37, -0.6, -0.14], [-0.55, 1.36, 0.21], [-0.09, 0.17, 0.76], [0, 0, 0]]


def fake(flip=0, h=1030, w=1546, top=4, left=6, bottom=2, right=8, **change):
    """An open rawpy image of a mosaic RG/GB, masked borders and all, with values of every size."""
    rng = np.random.default_rng(flip)
    data = rng.integers(0, 65536, (h, w), 'uint16')
    colors = np.empty((h, w), 'uint8')
    colors[0::2, 0::2], colors[0::2, 1::2], colors[1::2, 0::2], colors[1::2, 1::2] = 0, 1, 3, 2
    raw = types.SimpleNamespace(
        raw_type=rawpy.RawType.Flat, num_colors=3, color_desc=b'RGBG', raw_pattern=colors[:2, :2], raw_image=data,
        raw_colors=colors, rgb_xyz_matrix=np.array(MATRIX), white_level=16383, camera_whitebalance=[2.0, 1.0, 1.5, 0],
        daylight_whitebalance=[1.9, 1.0, 1.4, 0], black_level_per_channel=[100, 101, 102, 103],
        sizes=types.SimpleNamespace(top_margin=top, left_margin=left, height=h - top - bottom,
                                    width=w - left - right, flip=flip, pixel_aspect=1.0))
    raw.__dict__.update(change)
    return raw


class Sensor(unittest.TestCase):
    def test_every_turn(self):
        """Values, active area, colours and black levels stay together however the camera was held."""
        for flip, k in rawtiff.TURNS.items():
            raw = fake(flip)
            s = rawtiff.sensor(raw)
            self.assertTrue(np.array_equal(s['data'], np.rot90(raw.raw_image, k)))
            z = raw.sizes
            seen = np.s_[z.top_margin:z.top_margin + z.height, z.left_margin:z.left_margin + z.width]
            top, left, bottom, right = s['area']
            self.assertTrue(np.array_equal(s['data'][top:bottom, left:right], np.rot90(raw.raw_image[seen], k)), flip)
            colors = np.rot90(raw.raw_colors[seen], k)[:2, :2].ravel()
            self.assertEqual(s['cfa'], [{3: 1}.get(int(c), int(c)) for c in colors])
            self.assertEqual(s['black'], [100 + int(c) for c in colors])
            self.assertEqual(s['neutral'], [0.5, 1.0, 1 / 1.5])

    def test_what_is_left_out(self):
        self.assertIsNone(rawtiff.sensor(fake(raw_pattern=np.zeros((6, 6)))))         # X-Trans
        self.assertIsNone(rawtiff.sensor(fake(raw_pattern=None)))
        self.assertIsNone(rawtiff.sensor(fake(raw_type=rawpy.RawType.Stack)))         # full colour already
        self.assertIsNone(rawtiff.sensor(fake(rgb_xyz_matrix=np.zeros((4, 3)))))      # unknown colours
        self.assertIsNone(rawtiff.sensor(fake(camera_whitebalance=[0] * 4, daylight_whitebalance=[0] * 4)))
        self.assertEqual(rawtiff.sensor(fake(camera_whitebalance=[0] * 4))['neutral'][1], 1)


class File(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='rawtiff-')
        self.path = os.path.join(self.dir, 'a.tif')
        self.rgb = np.random.default_rng(1).integers(0, 65536, (120, 160, 3), 'uint16')

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_both_images_come_back(self):
        s = rawtiff.sensor(fake())
        rawtiff.write(self.path, self.rgb, s, 'NIKON Z 7_2')
        self.assertTrue(rawtiff.intact(self.path, s))
        self.assertTrue(rawtiff.has_raw(self.path))
        self.assertTrue(np.array_equal(tifffile.imread(self.path, key=0), self.rgb))
        with tifffile.TiffFile(self.path) as t:
            self.assertEqual(len(t.pages), 1)  # one page: the raw is behind it, not after it
            tags = t.pages[0].pages[0].tags
            self.assertEqual((tags['BitsPerSample'].value, tags['Compression'].value), (16, 7))
            self.assertEqual(tuple(tags[50829].value), s['area'])
        s['data'][5, 5] ^= 1
        self.assertFalse(rawtiff.intact(self.path, s))  # one bit of one value is noticed

    def test_a_plain_tiff_or_no_tiff(self):
        tifffile.imwrite(self.path, self.rgb)
        self.assertFalse(rawtiff.has_raw(self.path))
        self.assertIsNone(rawtiff.read(self.path))
        with open(self.path, 'wb') as f:
            f.write(b'not a TIFF')
        self.assertFalse(rawtiff.has_raw(self.path))

    def develop(self, fmt='tiff16', keep_raw=True, **patches):
        raw = mock.MagicMock()
        raw.__enter__.return_value = fake(postprocess=lambda **kw: self.rgb.copy())
        with mock.patch.object(rawpy, 'imread', return_value=raw), mock.patch.object(r2c, 'copy_exif'), \
                mock.patch.object(r2c, 'raw_meta', return_value={'model': None}), mock.patch('builtins.print'), \
                contextlib_all([mock.patch.object(rawtiff, k, v) for k, v in patches.items()]):
            self.assertEqual(r2c.develop('x.nef', self.path, fmt, keep_raw=keep_raw), (160, 120))
        return rawtiff.has_raw(self.path)

    def test_when_the_raw_goes_in(self):
        self.assertTrue(self.develop())
        self.assertFalse(self.develop(keep_raw=False))
        self.assertFalse(self.develop('tiff8'))

    def test_a_failure_leaves_the_plain_tiff(self):
        def boom(*a):
            raise ValueError('no')
        for patch in (dict(intact=lambda *a: False), dict(write=boom)):
            self.assertFalse(self.develop(**patch))
            self.assertTrue(np.array_equal(tifffile.imread(self.path), self.rgb))


def contextlib_all(patches):
    import contextlib
    stack = contextlib.ExitStack()
    for p in patches:
        stack.enter_context(p)
    return stack


class Page(unittest.TestCase):
    def test_the_page_says_it_only_when_it_is_there(self):
        jpg = '{{Information\n|description=x\n|source={{own}}\n|author=[[User:Me]]\n}}'
        for inside in (False, True):
            page = r2c.describe('File:A.jpg', jpg, 'it', 'a.nef', 16, 'Nikon Z 7II', inside)
            self.assertEqual(r2c.INSIDE in page, inside)
            self.assertIn('\n|author=[[User:Me]]', page)
            row = {'title': 'File:A.jpg', 'item': 'it', 'raw': 'a.nef'}
            new = r2c.starred_page('Me', row, '2026-12-23', 'Nikon Z 7II', 'C', 'cc-zero', tif=True, inside=inside)
            self.assertEqual(r2c.INSIDE in new, inside)
        self.assertNotIn(r2c.INSIDE, r2c.starred_page('Me', row, '', '', 'C', 'cc-zero', inside=True))  # the JPG
        self.assertNotRegex(r2c.INSIDE, r'[|\n]')  # it goes into a template field


@unittest.skipUnless(os.environ.get('RAW_SAMPLES'), 'no sample raw files')
class RealFiles(unittest.TestCase):
    def test_a_raw_developer_reads_the_same_sensor(self):
        for p in os.environ['RAW_SAMPLES'].split(':'):
            with self.subTest(p), tempfile.TemporaryDirectory() as d:
                out = os.path.join(d, 'a.dng')
                r2c.develop(p, out, keep_raw=True)
                self.assertTrue(rawtiff.has_raw(out))
                with rawpy.imread(p) as a, rawpy.imread(out) as b:
                    self.assertTrue(np.array_equal(np.rot90(a.raw_image, rawtiff.TURNS[a.sizes.flip]), b.raw_image))
                    self.assertEqual(a.black_level_per_channel[:3], b.black_level_per_channel[:3])
                    self.assertEqual(a.white_level, b.white_level)


if __name__ == '__main__':
    unittest.main()
