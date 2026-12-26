"""A TIFF that is also a DNG: the developed picture first, the values of the sensor behind it.

A DNG is a TIFF. Commons and every viewer show the first image of the file, the developed picture. The
second one is what the camera recorded, untouched, with the colour data a raw developer needs: with its
extension changed from .tif to .dng, the file opens as a camera raw file.
"""
import os

TILE = 512
TURNS = {0: 0, 3: 2, 5: 1, 6: -1}   # LibRaw's flip -> quarter turns to the left
MAX_BYTES = (1 << 32) - (1 << 24)   # offsets of a classic TIFF, which a DNG has to be here


def sensor(raw):
    """What goes into the file from an open rawpy image: a dict, or None when this raw is not one plain
    2x2 mosaic (X-Trans, Foveon, linear DNG...), whose TIFF is then only the developed picture."""
    import numpy as np
    import rawpy
    s = raw.sizes
    if raw.raw_type != rawpy.RawType.Flat or raw.num_colors != 3 or s.flip not in TURNS or s.pixel_aspect != 1:
        return None
    if raw.raw_pattern is None or raw.raw_pattern.shape != (2, 2) or raw.color_desc != b'RGBG':
        return None
    data = raw.raw_image
    matrix = np.asarray(raw.rgb_xyz_matrix)[:3]
    if data is None or data.dtype != np.uint16 or data.ndim != 2 or not matrix.any() or raw.white_level <= 0:
        return None
    wb = [float(x) for x in raw.camera_whitebalance[:3]]
    if min(wb) <= 0:
        wb = [float(x) for x in raw.daylight_whitebalance[:3]]
    if min(wb) <= 0:
        return None
    top, left, bottom, right = s.top_margin, s.left_margin, s.top_margin + s.height, s.left_margin + s.width
    h, w = data.shape
    if s.height < 2 or s.width < 2 or bottom > h or right > w:
        return None
    # The picture is stored upright, like the developed one: a DNG has a single orientation for both.
    # Turning a mosaic a quarter only moves its values, none changes.
    k = TURNS[s.flip]
    colors = np.rot90(raw.raw_colors[top:bottom, left:right], k)[:2, :2]
    if sorted(colors.ravel().tolist()) not in ([0, 1, 1, 2], [0, 1, 2, 3]):
        return None
    black = raw.black_level_per_channel
    area = {0: (top, left, bottom, right), 2: (h - bottom, w - right, h - top, w - left),
            1: (w - right, top, w - left, bottom), -1: (left, h - bottom, right, h - top)}[k]
    return dict(data=np.ascontiguousarray(np.rot90(data, k)).copy(), area=area,
                cfa=[1 if c == 3 else int(c) for c in colors.ravel()],
                black=[int(black[c]) for c in colors.ravel()], white=min(int(raw.white_level), 65535),
                matrix=matrix, neutral=[wb[1] / x for x in wb])


def _tiles(data):
    """The mosaic as lossless JPEG tiles. Two neighbours travel as one pixel of two components, so that
    each value is compared with the last one of its own colour."""
    import imagecodecs
    import numpy as np
    h, w = data.shape
    for y in range(0, h, TILE):
        for x in range(0, w, TILE):
            t = data[y:y + TILE, x:x + TILE]
            if t.shape != (TILE, TILE):
                t = np.pad(t, ((0, TILE - t.shape[0]), (0, TILE - t.shape[1])), mode='edge')
            yield imagecodecs.jpeg8_encode(np.ascontiguousarray(t.reshape(TILE, TILE // 2, 2)), lossless=True,
                                           predictor=1, bitspersample=16)


def _fractions(values, scale=1000000):
    return [n for v in values for n in (int(round(float(v) * scale)), scale)]


def write(path, rgb, s, model):
    """Writes the developed picture and, behind it, the sensor data that sensor() took."""
    import tifffile
    model = (model or 'Camera').encode('ascii', 'replace').decode()
    first = [(50706, 'B', 4, (1, 4, 0, 0), True), (50707, 'B', 4, (1, 1, 0, 0), True),
             (50708, 's', 0, model, True),
             (50721, '2i', 9, _fractions(s['matrix'].ravel()), True), (50778, 'H', 1, 21, True),  # D65
             (50728, '2I', 3, _fractions(s['neutral']), True)]
    second = [(33421, 'H', 2, (2, 2), True), (33422, 'B', 4, tuple(s['cfa']), True),
              (50710, 'B', 3, (0, 1, 2), True), (50711, 'H', 1, 1, True),
              (50713, 'H', 2, (2, 2), True), (50714, 'I', 4, tuple(s['black']), True),
              (50717, 'I', 1, s['white'], True), (50829, 'I', 4, tuple(s['area']), True)]
    with tifffile.TiffWriter(path, bigtiff=False, byteorder='<') as t:
        t.write(rgb, subifds=1, subfiletype=1, photometric='rgb', compression='zlib', predictor=2,
                metadata=None, extratags=first)
        t.write(_tiles(s['data']), shape=s['data'].shape, dtype='uint16', subfiletype=0, photometric='cfa',
                compression=7, tile=(TILE, TILE), bitspersample=16, software=False, metadata=None,
                extratags=second)


def read(path):
    """The sensor data inside a file, or None when it has none. What is read is what a raw developer gets."""
    import imagecodecs
    import numpy as np
    import tifffile
    with tifffile.TiffFile(path) as t:
        page = t.pages[0]
        if 50706 not in page.tags or not page.subifds:
            return None
        cfa = page.pages[0]
        h, w = cfa.shape
        out = np.empty((h, w), 'uint16')
        f = t.filehandle
        spots = zip(cfa.dataoffsets, cfa.databytecounts)
        for y in range(0, h, TILE):
            for x in range(0, w, TILE):
                offset, count = next(spots)
                f.seek(offset)
                tile = imagecodecs.jpeg8_decode(f.read(count)).reshape(TILE, TILE)
                out[y:y + TILE, x:x + TILE] = tile[:h - y, :w - x]
        return out


def has_raw(path):
    import tifffile
    try:
        with tifffile.TiffFile(path) as t:
            return 50706 in t.pages[0].tags and bool(t.pages[0].subifds)
    except tifffile.TiffFileError:
        return False


def intact(path, s):
    """Whether the file holds every value of the sensor, read back from the disk."""
    import numpy as np
    if os.path.getsize(path) > MAX_BYTES:
        return False
    back = read(path)
    return back is not None and np.array_equal(back, s['data'])
