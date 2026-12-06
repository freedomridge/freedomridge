"""The docs' recipe for packing masks into shared pictures (contract g13, section 0 point 1 and 9.12), run as printed:
every mask comes back exactly from its picture and number, a picture is saved as an 8-bit gray PNG, and more than 255
masks start another picture."""

import re
import struct
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

SDK_DOCS = Path(__file__).resolve().parents[2] / 'docs' / 'SDK.md'


@pytest.fixture(scope='module')
def recipe():
    """The one Python block under the heading "Packing masks into shared pictures", run as it is printed."""
    text = SDK_DOCS.read_text()
    section = text.split('#### Packing masks into shared pictures', 1)[1].split('\n#', 1)[0]
    block = re.search(r'```python\n(.*?)```', section, re.DOTALL)
    assert block is not None, 'the recipe has no Python block'
    namespace: dict = {}
    exec(compile(block.group(1), str(SDK_DOCS), 'exec'), namespace)
    return namespace


def _back(pictures, placements):
    return [pictures[index] == value for index, value in placements]


def test_every_mask_comes_back_exactly_and_masks_that_overlap_are_never_in_one_picture(recipe):
    rng = np.random.default_rng(13)
    yy, xx = np.mgrid[0:60, 0:80]
    masks = []
    for _ in range(40):
        cx, cy, r = rng.integers(0, 80), rng.integers(0, 60), rng.integers(2, 15)
        masks.append((xx - cx) ** 2 + (yy - cy) ** 2 <= r * r)
    masks += [masks[0] & masks[1], np.zeros((60, 80), dtype=bool), masks[3].copy()]  # a part, an empty mask, a twin
    pictures, placements = recipe['pack_masks'](masks)
    assert all(picture.dtype == np.uint8 and picture.shape == (60, 80) for picture in pictures)
    assert len(placements) == len(masks)
    for mask, back in zip(masks, _back(pictures, placements)):
        assert np.array_equal(mask, back)
    assert len(set(placements)) == len(placements)  # one number a mask, the empty one included
    for i, (index, _) in enumerate(placements):
        for j, (other, _) in enumerate(placements):
            if i < j and index == other:
                assert not (masks[i] & masks[j]).any()
    assert 1 < len(pictures) < len(masks)


def test_more_than_255_masks_that_do_not_overlap_start_another_picture(recipe):
    masks = []
    for n in range(300):
        mask = np.zeros((20, 20), dtype=bool)
        mask.flat[n] = True
        masks.append(mask)
    pictures, placements = recipe['pack_masks'](masks)
    assert len(pictures) == 2
    assert placements[:255] == [(0, value) for value in range(1, 256)]
    assert placements[255:] == [(1, value) for value in range(1, 46)]
    for mask, back in zip(masks, _back(pictures, placements)):
        assert np.array_equal(mask, back)


def test_a_picture_is_saved_as_an_8_bit_gray_png(recipe, tmp_path):
    mask = np.zeros((10, 12), dtype=bool)
    mask[2:5, 3:9] = True
    other = np.zeros((10, 12), dtype=bool)
    other[6:9, 1:4] = True
    pictures, placements = recipe['pack_masks']([mask, other])
    [picture] = pictures
    path = tmp_path / 'packed.png'
    recipe['save_picture'](picture, path)
    data = path.read_bytes()
    width, height, bit_depth, color_type = struct.unpack('>IIBB', data[16:26])
    assert (data[12:16], width, height, bit_depth, color_type) == (b'IHDR', 12, 10, 8, 0)  # 8 bits, gray
    with Image.open(path) as saved:
        assert saved.mode == 'L'
        assert np.array_equal(np.asarray(saved), picture)
    for value_mask, back in zip([mask, other], _back([np.asarray(Image.open(path))], placements)):
        assert np.array_equal(value_mask, back)
    # The trap the recipe exists for: a true/false array saved as it is has 1 bit, whose 1 reads as 255.
    recipe['save_picture'](mask, tmp_path / 'from-bool.png')
    assert (tmp_path / 'from-bool.png').read_bytes()[24] == 8
