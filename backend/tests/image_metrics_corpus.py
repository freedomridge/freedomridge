"""The images rule 3.1 of image metrics as a server job holds fridge.compute_image_metrics to OpenCV's numbers on
(test_image_metrics_opencv_values.py): made here from a seed, with numpy and Pillow only, plus three small photos kept
in backend/tests/data/image_metrics (tiles of the EuroSAT satellite set, MIT licence, cut from the README's
screenshot).

What a pixel holds comes from Python's random.Random(SEED).randbytes, whose output for a seed is fixed from one Python
version to the next, not from numpy's generators, whose streams may change. The set covers what the two OpenCV calls
treat specially: flat colours, checkerboards, 1x1, 1xN and Nx1 images (the Laplacian's border), 16-bit, 32-bit and
float images, greyscale, alpha, palette and 1-bit images, noise, solid 2x2 blocks and single pixels at every edge and
corner (the 2x2 opening's anchor), and the grey levels at the thresholds (5, 10, 244, 250)."""

import random
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import numpy as np
from PIL import Image

SEED = 20261203
PHOTOS = Path(__file__).parent / 'data' / 'image_metrics'
# Grey levels each side of every threshold the metrics compare with.
THRESHOLDS = (0, 4, 5, 6, 9, 10, 11, 128, 243, 244, 245, 249, 250, 251, 254, 255)


class _Bytes:
    """Deterministic bytes from one seed (random.Random.randbytes), shaped into arrays."""

    def __init__(self, seed: int):
        self.random = random.Random(seed)

    def array(self, shape: tuple[int, ...], values: tuple[int, ...] | None = None) -> np.ndarray:
        size = int(np.prod(shape))
        raw = np.frombuffer(self.random.randbytes(size), dtype=np.uint8).reshape(shape)
        if values is None:
            return raw.copy()
        return np.array(values, dtype=np.uint8)[raw % len(values)]

    def wide(self, shape: tuple[int, ...]) -> np.ndarray:
        """Whole numbers of 16 bits."""
        size = int(np.prod(shape))
        return np.frombuffer(self.random.randbytes(2 * size), dtype='<u2').reshape(shape).copy()


def _grey(array: np.ndarray) -> Image.Image:
    return Image.fromarray(np.ascontiguousarray(array, dtype=np.uint8), 'L')


def _rgb(array: np.ndarray) -> Image.Image:
    return Image.fromarray(np.ascontiguousarray(array, dtype=np.uint8), 'RGB')


def _checker(height: int, width: int, cell: int) -> np.ndarray:
    rows, columns = np.mgrid[0:height, 0:width]
    return ((rows // cell + columns // cell) % 2 * 255).astype(np.uint8)


def _placed(size: int, background: int, value: int, top: int, left: int, block: int) -> Image.Image:
    array = np.full((size, size), background, dtype=np.uint8)
    array[top : top + block, left : left + block] = value
    return _grey(array)


def _new(mode: str, size: tuple[int, int], colour: int | tuple[int, ...]) -> Callable[[], Image.Image]:
    return partial(Image.new, mode, size, colour)


def _of(array: np.ndarray, mode: str | None = None) -> Callable[[], Image.Image]:
    return partial(Image.fromarray, np.ascontiguousarray(array), mode)


def _palette(array: np.ndarray, colours: int) -> Image.Image:
    return _rgb(array).quantize(colors=colours)


def _photo(path: Path, mode: str) -> Image.Image:
    with Image.open(path) as image:
        return image.convert(mode)


def _named() -> Iterator[tuple[str, Callable[[], Image.Image]]]:
    data = _Bytes(SEED)
    for flat in [(0, 0, 0), (255, 255, 255), (128, 128, 128), (10, 200, 30), (244, 244, 244), (5, 5, 5)]:
        yield f'flat RGB {flat}', _new('RGB', (32, 24), flat)
    yield 'flat RGB (250, 0, 250)', _new('RGB', (32, 24), (250, 0, 250))
    for value in (0, 255):
        yield f'flat L {value}', _new('L', (16, 16), value)
    for height, width, cell in [(8, 8, 1), (64, 64, 1), (64, 64, 2), (63, 63, 3)]:
        yield f'checker L {height}x{width} cell {cell}', _of(_checker(height, width, cell), 'L')
    yield 'checker RGB 7x9 cell 1', _of(np.repeat(_checker(7, 9, 1)[..., None], 3, 2), 'RGB')
    for value in THRESHOLDS:
        yield f'1x1 L {value}', _new('L', (1, 1), value)
    yield '1x1 RGB (1, 2, 3)', _new('RGB', (1, 1), (1, 2, 3))
    yield '1x1 RGBA', _new('RGBA', (1, 1), (200, 100, 50, 7))
    for n in (2, 3, 5, 17, 100):
        for shape, name in (((1, n), f'1x{n}'), ((n, 1), f'{n}x1')):
            grey, colour, specks = data.array(shape), data.array(shape + (3,)), data.array(shape, (0, 128, 255))
            yield f'{name} L random', _of(grey, 'L')
            yield f'{name} RGB random', _of(colour, 'RGB')
            yield f'{name} L salt and pepper', _of(specks, 'L')
    yield 'I;16 random 40x30', _of(data.wide((30, 40)))
    yield 'I;16 12-bit gradient 64x48', _of((np.mgrid[0:48, 0:64][1] * 64).astype(np.uint16))
    yield 'I;16 flat 20x20', _of(np.full((20, 20), 1000, np.uint16))
    yield 'I 32-bit 25x35', _of(data.wide((35, 25)).astype(np.int32) * 3 - 20000)
    yield 'F float 30x20', _of(data.array((20, 30)).astype(np.float32) / 7 + 3)
    yield 'L random 100x80', _of(data.array((80, 100)), 'L')
    yield 'L gradient 256x16', _of(np.tile(np.arange(256, dtype=np.uint8), (16, 1)), 'L')
    yield 'RGBA random 50x40', _of(data.array((40, 50, 4)), 'RGBA')
    yield 'LA random 50x40', _of(data.array((40, 50, 2)), 'LA')
    see_through = np.dstack(
        [data.array((30, 30, 3)), np.repeat(np.array([0, 255], np.uint8), 15)[None, :].repeat(30, 0)],
    )
    yield 'RGBA half transparent 30x30', _of(see_through, 'RGBA')
    yield 'P 37 colours 50x40', partial(_palette, data.array((40, 50, 3)), 37)
    yield '1 bit 50x40', _of(data.array((40, 50), (0, 1)).astype(bool))
    yield 'RGB noise 320x240', _of(data.array((240, 320, 3)), 'RGB')
    yield 'L sparse salt and pepper 200x150', _of(data.array((150, 200), (128,) * 30 + (0, 255)), 'L')
    yield 'RGB threshold levels 30x40', _of(data.array((40, 30, 3), THRESHOLDS), 'RGB')
    for value, background in ((255, 0), (0, 255)):
        for where, (top, left) in {
            'inside': (2, 2),
            'top left': (0, 0),
            'top right': (0, 4),
            'bottom left': (4, 0),
            'bottom right': (4, 4),
            'top edge': (0, 2),
            'left edge': (2, 0),
        }.items():
            yield f'2x2 block of {value} {where} 6x6', partial(_placed, 6, background, value, top, left, 2)
        for where, (top, left) in {
            'inside': (3, 4),
            'top left': (0, 0),
            'top right': (0, 6),
            'bottom left': (6, 0),
            'bottom right': (6, 6),
            'top edge': (0, 3),
            'bottom edge': (6, 3),
            'left edge': (3, 0),
            'right edge': (3, 6),
        }.items():
            yield f'pixel of {value} {where} 7x7', partial(_placed, 7, background, value, top, left, 1)
    for photo in sorted(PHOTOS.glob('*.png')):
        yield f'photo {photo.name}', partial(_photo, photo, 'RGB')
        yield f'photo {photo.name} as L', partial(_photo, photo, 'L')


def _random() -> Iterator[tuple[str, Callable[[], Image.Image]]]:
    """Images of random shapes, modes and contents, from the seed."""
    data = _Bytes(SEED + 1)
    choose = random.Random(SEED + 2)
    contents: dict[str, tuple[int, ...] | None] = {
        'uniform': None,
        'salt and pepper': (0, 128, 255),
        'thresholds': THRESHOLDS,
        'blocks': (0, 3, 128, 250, 255),
    }
    for index in range(40):
        height = (1, 2, 3, 5, 8, 13, 64, 97, 160)[choose.getrandbits(16) % 9]
        width = (1, 2, 3, 5, 8, 13, 64, 97, 160)[choose.getrandbits(16) % 9]
        mode = ('RGB', 'L', 'RGBA', 'LA', 'P', 'I;16')[choose.getrandbits(16) % 6]
        content = sorted(contents)[choose.getrandbits(16) % len(contents)]
        values = contents[content]
        name = f'random {index}: {mode} {width}x{height} {content}'
        if mode == 'I;16':
            yield name, _of(data.wide((height, width)))
            continue
        if content == 'blocks':  # constant 4x4 blocks
            small = data.array(((height + 3) // 4, (width + 3) // 4, 4), values)
            array = np.repeat(np.repeat(small, 4, 0), 4, 1)[:height, :width]
        else:
            array = data.array((height, width, 4), values)
        if mode == 'RGB':
            yield name, _of(array[..., :3], 'RGB')
        elif mode == 'L':
            yield name, _of(array[..., 0], 'L')
        elif mode == 'RGBA':
            yield name, _of(array, 'RGBA')
        elif mode == 'LA':
            yield name, _of(array[..., :2], 'LA')
        else:
            yield name, partial(_palette, np.ascontiguousarray(array[..., :3]), max(2, min(64, height * width)))


def corpus() -> list[tuple[str, Callable[[], Image.Image]]]:
    """(name, a function that makes the image), every name once."""
    images = [*_named(), *_random()]
    names = [name for name, _ in images]
    assert len(names) == len(set(names)), 'every image of the set has a name of its own'
    return images
