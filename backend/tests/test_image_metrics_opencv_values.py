"""Rule 3.1 of image metrics as a server job: fridge.compute_image_metrics needs numpy and Pillow only, and its eight
numbers equal, bit for bit, what its OpenCV version gave (cv2.Laplacian for blurriness, cv2.morphologyEx's 2x2 opening
for salt_and_pepper).

The OpenCV version's numbers for the set of image_metrics_corpus.py were computed once, with opencv-python-headless
5.0.0, numpy 2.5.4 and Pillow 13.0.0, and are stored below as float.hex, in KEYS' order: every run holds the numpy
function to them, with no OpenCV installed. Where OpenCV is installed, the last test also computes both ways and
compares directly. Nothing in the repository needs OpenCV.
"""

import math

import numpy as np
import pytest
from fridge.core.dataset import _exposure_clipping, _mean_hsv_saturation, compute_image_metrics
from fridge.core.image_modes import to_rgb
from PIL import Image, ImageStat

from backend.tests.image_metrics_corpus import corpus

KEYS = (
    'brightness',
    'blurriness',
    'contrast',
    'entropy',
    'salt_and_pepper',
    'saturation',
    'pct_underexposed',
    'pct_overexposed',
)
IMAGES = dict(corpus())

# The OpenCV version's numbers, by image, as float.hex in KEYS' order.
OPENCV = {
    'flat RGB (0, 0, 0)': (
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'
    ),
    'flat RGB (255, 255, 255)': (
        '0x1.fdfffffffffffp+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6'
    ),
    'flat RGB (128, 128, 128)': (
        '0x1.0000000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    'flat RGB (10, 200, 30)': (
        '0x1.4d04b079ee374p+7 0x0.0p+0 0x1.7c00000000000p+7 0x1.95c01a39fbd68p+0 '
        '0x0.0p+0 0x1.e400000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    'flat RGB (244, 244, 244)': (
        '0x1.e800000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    'flat RGB (5, 5, 5)': (
        '0x1.4000000000000p+2 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'
    ),
    'flat RGB (250, 0, 250)': (
        '0x1.15f057f6463e6p+7 0x0.0p+0 0x1.f400000000000p+7 0x1.95c01a39fbd68p+0 '
        '0x0.0p+0 0x1.fe00000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    'flat L 0': ('0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'),
    'flat L 255': (
        '0x1.fdfffffffffffp+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6'
    ),
    'checker L 8x8 cell 1': (
        '0x1.fdfffffffffffp+6 0x1.fc02000000000p+19 0x1.fe00000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x1.8380000000000p+6 0x0.0p+0 0x1.9000000000000p+5 0x1.9000000000000p+5'
    ),
    'checker L 64x64 cell 1': (
        '0x1.fdfffffffffffp+6 0x1.fc02000000000p+19 0x1.fe00000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x1.8fce000000000p+6 0x0.0p+0 0x1.9000000000000p+5 0x1.9000000000000p+5'
    ),
    'checker L 64x64 cell 2': (
        '0x1.fdfffffffffffp+6 0x1.e471684000000p+17 0x1.fe00000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x1.8f9c000000000p+5 0x0.0p+0 0x1.9000000000000p+5 0x1.9000000000000p+5'
    ),
    'checker L 63x63 cell 3': (
        '0x1.fcd7f2116a3b3p+6 0x1.07aaddc02526ep+17 0x1.fe00000000000p+7 0x1.4adfedffc669cp+1 '
        '0x1.5aafd39fc424ep+5 0x0.0p+0 0x1.90e833157a7c3p+5 0x1.8f17ccea8583cp+5'
    ),
    'checker RGB 7x9 cell 1': (
        '0x1.f5e79e79e79e8p+6 0x1.fbe13bca98176p+19 0x1.fe00000000000p+7 0x1.4ada18754facfp+1 '
        '0x1.834d34d34d34dp+6 0x0.0p+0 0x1.9659659659659p+5 0x1.89a69a69a69a6p+5'
    ),
    '1x1 L 0': ('0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'),
    '1x1 L 4': (
        '0x1.0000000000000p+2 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'
    ),
    '1x1 L 5': (
        '0x1.4000000000000p+2 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'
    ),
    '1x1 L 6': ('0x1.8000000000000p+2 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 9': ('0x1.2000000000000p+3 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 10': ('0x1.4000000000000p+3 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 11': ('0x1.6000000000000p+3 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 128': ('0x1.0000000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 243': ('0x1.e600000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 244': ('0x1.e800000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 245': ('0x1.e9fffffffffffp+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 249': ('0x1.f200000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'),
    '1x1 L 250': (
        '0x1.f400000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6'
    ),
    '1x1 L 251': (
        '0x1.f5fffffffffffp+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6'
    ),
    '1x1 L 254': (
        '0x1.fc00000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6'
    ),
    '1x1 L 255': (
        '0x1.fdfffffffffffp+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6'
    ),
    '1x1 RGB (1, 2, 3)': (
        '0x1.e6df10d49fac1p+0 0x0.0p+0 0x1.0000000000000p+1 0x1.95c01a39fbd68p+0 '
        '0x0.0p+0 0x1.5400000000000p+7 0x1.9000000000000p+6 0x0.0p+0'
    ),
    '1x1 RGBA': (
        '0x1.029c96edfe7e1p+7 0x0.0p+0 0x1.2c00000000000p+7 0x1.95c01a39fbd68p+0 '
        '0x0.0p+0 0x1.7e00000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    '1x2 L random': (
        '0x1.4c00000000000p+7 0x1.b320000000000p+15 0x1.d800000000000p+6 0x1.4ae00d1cfdeb4p+1 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    '1x2 RGB random': (
        '0x1.38597758f7515p+6 0x1.0000000000000p+8 0x1.ae00000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x0.0p+0 0x1.e200000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    '1x2 L salt and pepper': (
        '0x1.0000000000000p+6 0x1.0000000000000p+16 0x1.0000000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x0.0p+0 0x0.0p+0 0x1.9000000000000p+5 0x0.0p+0'
    ),
    '2x1 L random': (
        '0x1.de00000000000p+6 0x1.6444000000000p+16 0x1.2e00000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    '2x1 RGB random': (
        '0x1.18c033ff335e0p+6 0x1.4400000000000p+12 0x1.0600000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x0.0p+0 0x1.4800000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    '2x1 L salt and pepper': (
        '0x1.0000000000000p+6 0x1.0000000000000p+16 0x1.0000000000000p+7 0x1.4ae00d1cfdeb4p+1 '
        '0x0.0p+0 0x0.0p+0 0x1.9000000000000p+5 0x0.0p+0'
    ),
    '1x3 L random': (
        '0x1.b6aaaaaaaaaabp+6 0x1.e2f0e38e38e38p+16 0x1.a800000000000p+7 0x1.95c01a39fbd68p+1 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    '1x3 RGB random': (
        '0x1.505c3ad0de4e9p+7 0x1.b031c71c71c73p+11 0x1.8a00000000000p+7 0x1.95c01a39fbd68p+1 '
        '0x0.0p+0 0x1.2d55555555555p+7 0x0.0p+0 0x0.0p+0'
    ),
    '1x3 L salt and pepper': (
        '0x1.5400000000000p+6 0x1.c390000000000p+17 0x1.fe00000000000p+7 0x1.406ac4e4a6813p+1 '
        '0x1.0aaaaaaaaaaaap+6 0x0.0p+0 0x1.0aaaaaaaaaaaap+6 0x1.0aaaaaaaaaaaap+5'
    ),
    '3x1 L random': (
        '0x1.0e00000000000p+7 0x1.0e8aaaaaaaaabp+14 0x1.1c00000000000p+7 0x1.95c01a39fbd68p+1 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    '3x1 RGB random': (
        '0x1.f0da364fb5a6ep+6 0x1.058c71c71c71dp+13 0x1.d000000000000p+7 0x1.95c01a39fbd68p+1 '
        '0x0.0p+0 0x1.b955555555555p+7 0x0.0p+0 0x0.0p+0'
    ),
    '3x1 L salt and pepper': (
        '0x1.feaaaaaaaaaabp+6 0x1.12ac71c71c71cp+17 0x1.fe00000000000p+7 0x1.95c01a39fbd68p+1 '
        '0x1.0aaaaaaaaaaaap+6 0x0.0p+0 0x1.0aaaaaaaaaaaap+5 0x1.0aaaaaaaaaaaap+5'
    ),
    '1x5 L random': (
        '0x1.2600000000000p+7 0x1.94f07ae147ae2p+15 0x1.3a00000000000p+7 0x1.f414fdb498222p+1 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    '1x5 RGB random': (
        '0x1.d31568261fbafp+6 0x1.794dc28f5c28fp+14 0x1.7400000000000p+7 0x1.f414fdb498222p+1 '
        '0x0.0p+0 0x1.2866666666666p+7 0x0.0p+0 0x0.0p+0'
    ),
    '1x5 L salt and pepper': (
        '0x1.3200000000000p+7 0x1.639b000000000p+17 0x1.fe00000000000p+7 0x1.472829099961fp+1 '
        '0x1.e000000000000p+5 0x0.0p+0 0x1.4000000000000p+5 0x1.e000000000000p+5'
    ),
    '5x1 L random': (
        '0x1.48cccccccccccp+6 0x1.fa170a3d70a3ep+12 0x1.b800000000000p+6 0x1.f414fdb498222p+1 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    '5x1 RGB random': (
        '0x1.592aa6064cf85p+7 0x1.ea1eb851eb853p+11 0x1.7c00000000000p+7 0x1.f414fdb498222p+1 '
        '0x0.0p+0 0x1.3a00000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    '5x1 L salt and pepper': (
        '0x1.fe66666666666p+6 0x1.779b851eb851ep+17 0x1.fe00000000000p+7 0x1.8dae974e31bbep+1 '
        '0x1.4000000000000p+6 0x0.0p+0 0x1.4000000000000p+5 0x1.4000000000000p+5'
    ),
    '1x17 L random': (
        '0x1.ba5a5a5a5a5a5p+6 0x1.5350f47c038b1p+15 0x1.f000000000000p+7 0x1.63817cc5a9b32p+2 '
        '0x1.7878787878787p+3 0x0.0p+0 0x1.7878787878787p+2 0x0.0p+0'
    ),
    '1x17 RGB random': (
        '0x1.06afc001a4063p+7 0x1.1207795b3d1f1p+13 0x1.fc00000000000p+7 0x1.688681caaeb83p+2 '
        '0x0.0p+0 0x1.5d69696969697p+7 0x0.0p+0 0x0.0p+0'
    ),
    '1x17 L salt and pepper': (
        '0x1.68f0f0f0f0f0fp+6 0x1.6e44bbcad9e8fp+15 0x1.fe00000000000p+7 0x1.7e577462934a3p+1 '
        '0x1.1a5a5a5a5a5a6p+5 0x0.0p+0 0x1.4969696969696p+5 0x1.7878787878787p+3'
    ),
    '17x1 L random': (
        '0x1.0d0f0f0f0f0f1p+7 0x1.e50eb2ef2b67ap+14 0x1.d400000000000p+7 0x1.6b09044d313acp+2 '
        '0x1.7878787878787p+2 0x0.0p+0 0x0.0p+0 0x1.7878787878787p+2'
    ),
    '17x1 RGB random': (
        '0x1.051e9eb33f040p+7 0x1.a4838b129a21bp+13 0x1.e600000000000p+7 0x1.60fefa4327309p+2 '
        '0x0.0p+0 0x1.725a5a5a5a5a6p+7 0x0.0p+0 0x0.0p+0'
    ),
    '17x1 L salt and pepper': (
        '0x1.fe5a5a5a5a5a6p+6 0x1.0579a5a5a5a5ap+16 0x1.fe00000000000p+7 0x1.8a573834b56e9p+1 '
        '0x1.4969696969696p+5 0x0.0p+0 0x1.4969696969696p+5 0x1.4969696969696p+5'
    ),
    '1x100 L random': (
        '0x1.c0851eb851eb8p+6 0x1.732ca02752548p+14 0x1.fc00000000000p+7 0x1.f34801312ef9cp+2 '
        '0x1.6000000000000p+3 0x0.0p+0 0x1.8000000000000p+2 0x1.0000000000000p+2'
    ),
    '1x100 RGB random': (
        '0x1.013d928b2a12ap+7 0x1.45f82cd9e83e4p+13 0x1.fa00000000000p+7 0x1.f9852d7ff8ccdp+2 '
        '0x0.0p+0 0x1.6af5c28f5c28fp+7 0x0.0p+0 0x0.0p+0'
    ),
    '1x100 L salt and pepper': (
        '0x1.ea5c28f5c28f6p+6 0x1.1449fb4a2339dp+16 0x1.fe00000000000p+7 0x1.94a04a72ba7cep+1 '
        '0x1.7800000000000p+5 0x0.0p+0 0x1.0800000000000p+5 0x1.cffffffffffffp+4'
    ),
    '100x1 L random': (
        '0x1.e9d70a3d70a3cp+6 0x1.3304aaf4f0d84p+15 0x1.fc00000000000p+7 0x1.f24047fa31850p+2 '
        '0x1.e000000000000p+3 0x0.0p+0 0x1.0000000000000p+2 0x1.c000000000001p+2'
    ),
    '100x1 RGB random': (
        '0x1.090ad4ed7a046p+7 0x1.8e3ac985f06f6p+13 0x1.fe00000000000p+7 0x1.f739d1463a171p+2 '
        '0x0.0p+0 0x1.5e33333333333p+7 0x0.0p+0 0x0.0p+0'
    ),
    '100x1 L salt and pepper': (
        '0x1.18d70a3d70a3dp+7 0x1.3019a837b4a23p+16 0x1.fe00000000000p+7 0x1.9453de917823ap+1 '
        '0x1.8800000000000p+5 0x0.0p+0 0x1.c000000000001p+4 0x1.3000000000000p+5'
    ),
    'I;16 random 40x30': (
        '0x1.fb740da740da6p+6 0x1.c70ece0925d1dp+16 0x1.fe00000000000p+7 0x1.2c76e3d4831d5p+3 '
        '0x1.5800000000000p+3 0x0.0p+0 0x1.8000000000000p+1 0x1.9555555555556p+1'
    ),
    'I;16 12-bit gradient 64x48': (
        '0x1.fdfffffffffffp+6 0x1.0c00000000000p+1 0x1.fe00000000000p+7 0x1.e570068e7ef74p+2 '
        '0x1.9000000000000p+0 0x0.0p+0 0x1.9000000000000p+1 0x1.9000000000000p+1'
    ),
    'I;16 flat 20x20': (
        '0x1.0000000000000p+7 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    'I 32-bit 25x35': (
        '0x1.0307507507507p+7 0x1.c7ba177d432a8p+16 0x1.fe00000000000p+7 0x1.2b753916e6a2fp+3 '
        '0x1.5f15f15f15f16p+3 0x0.0p+0 0x1.5f15f15f15f16p+1 0x1.5f15f15f15f16p+1'
    ),
    'F float 30x20': (
        '0x1.04a81b4e81b4fp+7 0x1.d13524aaf0926p+16 0x1.fe00000000000p+7 0x1.28928db414ec9p+3 '
        '0x1.1555555555556p+3 0x0.0p+0 0x1.1555555555556p+1 0x1.2aaaaaaaaaaabp+1'
    ),
    'L random 100x80': (
        '0x1.f7e6872b020c5p+6 0x1.a98811536933ap+16 0x1.fe00000000000p+7 0x1.31f577ae2f830p+3 '
        '0x1.1c00000000000p+3 0x0.0p+0 0x1.24ccccccccccdp+1 0x1.0e66666666667p+1'
    ),
    'L gradient 256x16': (
        '0x1.fdfffffffffffp+6 0x1.0000000000000p-5 0x1.fe00000000000p+7 0x1.32b803473f7c4p+3 '
        '0x1.9000000000000p-2 0x0.0p+0 0x1.2c00000000000p+1 0x1.2c00000000000p+1'
    ),
    'RGBA random 50x40': (
        '0x1.fd76a9faa86fdp+6 0x1.6c684d19d66aep+15 0x1.fe00000000000p+7 0x1.2fa9f5b0d65c0p+3 '
        '0x1.999999999999ap-3 0x1.53028f5c28f5cp+7 0x0.0p+0 0x0.0p+0'
    ),
    'LA random 50x40': (
        '0x1.fa6147ae147aep+6 0x1.9d8a670ae1049p+16 0x1.fe00000000000p+7 0x1.2faf9f00bc02ep+3 '
        '0x1.0666666666667p+3 0x0.0p+0 0x1.e666666666666p+0 0x1.e666666666666p+0'
    ),
    'RGBA half transparent 30x30': (
        '0x1.02c574929c674p+7 0x1.6e69ec89cec1bp+15 0x1.fe00000000000p+7 0x1.2ba54bd9a5a49p+3 '
        '0x1.c71c71c71c71cp-4 0x1.53f2ea61d950dp+7 0x0.0p+0 0x0.0p+0'
    ),
    'P 37 colours 50x40': (
        '0x1.0811cee6f405cp+7 0x1.90393dd933e36p+15 0x1.ce00000000000p+7 0x1.8360bf5f188a1p+2 '
        '0x0.0p+0 0x1.3d32b020c49bap+7 0x0.0p+0 0x0.0p+0'
    ),
    '1 bit 50x40': (
        '0x1.eba3d70a3d70ap+6 0x1.347467ba43fe5p+18 0x1.fe00000000000p+7 0x1.4ac16930d853dp+1 '
        '0x1.2eccccccccccdp+6 0x0.0p+0 0x1.9e66666666667p+5 0x1.8199999999999p+5'
    ),
    'RGB noise 320x240': (
        '0x1.fd52cb3e1effap+6 0x1.7d88b3a5179d5p+15 0x1.fe00000000000p+7 0x1.32a56f6f9c12fp+3 '
        '0x1.5000000000000p-3 0x1.53e247ae147aep+7 0x1.aaaaaaaaaaaabp-7 0x1.0000000000000p-7'
    ),
    'L sparse salt and pepper 200x150': (
        '0x1.ff35b1156f8c3p+6 0x1.4512667eda3d7p+14 0x1.fe00000000000p+7 0x1.fd82e9c5861c4p+0 '
        '0x1.9740da740da74p+2 0x0.0p+0 0x1.9f92c5f92c5f9p+1 0x1.8eeeeeeeeeeefp+1'
    ),
    'RGB threshold levels 30x40': (
        '0x1.0a0979eaec8b1p+7 0x1.eee8581b4e81bp+16 0x1.fe00000000000p+7 0x1.64bea6ba5e3ecp+2 '
        '0x1.46aaaaaaaaaabp+4 0x1.9b2cccccccccdp+7 0x1.aaaaaaaaaaaabp+1 0x1.6000000000000p+2'
    ),
    '2x2 block of 255 inside 6x6': (
        '0x1.c555555555554p+4 0x1.52ac000000000p+15 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+4 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    '2x2 block of 255 top left 6x6': (
        '0x1.c555555555554p+4 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.bc71c71c71c72p+3 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    '2x2 block of 255 top right 6x6': (
        '0x1.c555555555554p+4 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+3 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    '2x2 block of 255 bottom left 6x6': (
        '0x1.c555555555554p+4 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+3 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    '2x2 block of 255 bottom right 6x6': (
        '0x1.c555555555554p+4 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+3 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    '2x2 block of 255 top edge 6x6': (
        '0x1.c555555555554p+4 0x1.c390000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+4 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    '2x2 block of 255 left edge 6x6': (
        '0x1.c555555555554p+4 0x1.c390000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+4 0x0.0p+0 0x1.638e38e38e38ep+6 0x1.638e38e38e38ep+3'
    ),
    'pixel of 255 inside 7x7': (
        '0x1.4d0fac687d634p+2 0x1.9eb343eb1a1f6p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.05397829cbc15p+2 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 top left 7x7': (
        '0x1.4d0fac687d634p+2 0x1.73899e8c1a041p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.87d6343eb1a1fp+2 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 top right 7x7': (
        '0x1.4d0fac687d634p+2 0x1.73899e8c1a040p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 bottom left 7x7': (
        '0x1.4d0fac687d634p+2 0x1.73899e8c1a041p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 bottom right 7x7': (
        '0x1.4d0fac687d634p+2 0x1.73899e8c1a041p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 top edge 7x7': (
        '0x1.4d0fac687d634p+2 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.87d6343eb1a1fp+2 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 bottom edge 7x7': (
        '0x1.4d0fac687d634p+2 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 left edge 7x7': (
        '0x1.4d0fac687d634p+2 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.87d6343eb1a1fp+2 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    'pixel of 255 right edge 7x7': (
        '0x1.4d0fac687d634p+2 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5fp+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.87d6343eb1a1fp+6 0x1.05397829cbc15p+1'
    ),
    '2x2 block of 0 inside 6x6': (
        '0x1.c555555555554p+7 0x1.52ac000000000p+15 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+4 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    '2x2 block of 0 top left 6x6': (
        '0x1.c555555555554p+7 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.bc71c71c71c72p+3 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    '2x2 block of 0 top right 6x6': (
        '0x1.c555555555554p+7 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+3 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    '2x2 block of 0 bottom left 6x6': (
        '0x1.c555555555554p+7 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+3 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    '2x2 block of 0 bottom right 6x6': (
        '0x1.c555555555554p+7 0x1.1a3a000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+3 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    '2x2 block of 0 top edge 6x6': (
        '0x1.c555555555554p+7 0x1.c390000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+4 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    '2x2 block of 0 left edge 6x6': (
        '0x1.c555555555554p+7 0x1.c390000000000p+14 0x1.fe00000000000p+7 0x1.0b4ad201a46c7p+1 '
        '0x1.0aaaaaaaaaaaap+4 0x0.0p+0 0x1.638e38e38e38ep+3 0x1.638e38e38e38ep+6'
    ),
    'pixel of 0 inside 7x7': (
        '0x1.f397829cbc14ep+7 0x1.9eb343eb1a1f6p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.05397829cbc15p+2 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 top left 7x7': (
        '0x1.f397829cbc14ep+7 0x1.73899e8c1a041p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.87d6343eb1a1fp+2 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 top right 7x7': (
        '0x1.f397829cbc14ep+7 0x1.73899e8c1a040p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 bottom left 7x7': (
        '0x1.f397829cbc14ep+7 0x1.73899e8c1a041p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 bottom right 7x7': (
        '0x1.f397829cbc14ep+7 0x1.73899e8c1a041p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 top edge 7x7': (
        '0x1.f397829cbc14ep+7 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.87d6343eb1a1fp+2 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 bottom edge 7x7': (
        '0x1.f397829cbc14ep+7 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 left edge 7x7': (
        '0x1.f397829cbc14ep+7 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.87d6343eb1a1fp+2 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'pixel of 0 right edge 7x7': (
        '0x1.f397829cbc14ep+7 0x1.898ac5ad79716p+14 0x1.fe00000000000p+7 0x1.ba8b573973e5ep+0 '
        '0x1.05397829cbc15p+1 0x0.0p+0 0x1.05397829cbc15p+1 0x1.87d6343eb1a1fp+6'
    ),
    'photo eurosat_fields.png': (
        '0x1.0d2ac7803caf3p+7 0x1.94f8a2b3c4d5ep+0 0x1.f800000000000p+5 0x1.88c9417eeee7ep+2 '
        '0x0.0p+0 0x1.39e9d0369d037p+4 0x0.0p+0 0x0.0p+0'
    ),
    'photo eurosat_fields.png as L': (
        '0x1.0ed3c962fc963p+7 0x1.94f8a2b3c4d5ep+0 0x1.6000000000000p+5 0x1.7e55b83c158f9p+2 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    'photo eurosat_pivot.png': (
        '0x1.ed45d07748927p+6 0x1.c784e13060d91p-1 0x1.3800000000000p+6 0x1.22d1cc40e6a6fp+2 '
        '0x0.0p+0 0x1.4e34e81b4e81bp+6 0x0.0p+0 0x0.0p+0'
    ),
    'photo eurosat_pivot.png as L': (
        '0x1.da73f258bf259p+6 0x1.c784e13060d91p-1 0x1.2800000000000p+5 0x1.1aeeac8a9b8d5p+2 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    'photo eurosat_strips.png': (
        '0x1.330fb67264925p+7 0x1.6ac5cfa4fa4fap+1 0x1.d400000000000p+6 0x1.dc5256389a317p+2 '
        '0x0.0p+0 0x1.c5d4444444444p+4 0x0.0p+0 0x0.0p+0'
    ),
    'photo eurosat_strips.png as L': (
        '0x1.33b57e4b17e4bp+7 0x1.6ac5cfa4fa4fap+1 0x1.5800000000000p+6 0x1.da4f90f425cd1p+2 '
        '0x0.0p+0 0x0.0p+0 0x0.0p+0 0x0.0p+0'
    ),
    'random 0: P 2x3 blocks': (
        '0x1.b39a603178bdfp+7 0x0.0p+0 0x1.f400000000000p+7 0x1.95c01a39fbd68p+0 '
        '0x0.0p+0 0x1.fe00000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    'random 1: P 2x3 blocks': (
        '0x1.f4afb3411594cp+7 0x0.0p+0 0x1.4000000000000p+2 0x1.95c01a39fbd68p+0 '
        '0x0.0p+0 0x1.4000000000000p+2 0x0.0p+0 0x1.9000000000000p+6'
    ),
    'random 2: RGB 8x97 blocks': (
        '0x1.9ac71446835d4p+6 0x1.61ac2ae13a4e8p+13 0x1.fe00000000000p+7 0x1.e3ed04187c151p+1 '
        '0x1.28e83f5717c0bp+2 0x1.a6e83f5717c0bp+7 0x1.cddb0d3224f2cp+3 0x1.07eae2f8151d0p+2'
    ),
    'random 3: LA 160x97 blocks': (
        '0x1.f0292bcf706dcp+6 0x1.fd72c602b147fp+14 0x1.fe00000000000p+7 0x1.f2e44697490cdp+1 '
        '0x1.4cae2f8151d08p+4 0x0.0p+0 0x1.5b02a3a0fd5c6p+5 0x1.4702a3a0fd5c6p+5'
    ),
    'random 4: RGB 2x5 uniform': (
        '0x1.30473e7a6430cp+7 0x1.b2f051eb851ebp+13 0x1.f400000000000p+7 0x1.3a0a7eda4c113p+2 '
        '0x0.0p+0 0x1.3d66666666666p+7 0x0.0p+0 0x0.0p+0'
    ),
    'random 5: L 64x160 thresholds': (
        '0x1.0c7d333333333p+7 0x1.0de9b465c65c2p+18 0x1.fe00000000000p+7 0x1.6566dd65dcc98p+2 '
        '0x1.19c2000000000p+6 0x0.0p+0 0x1.31f0000000000p+4 0x1.8f88000000000p+4'
    ),
    'random 6: I;16 3x13 salt and pepper': (
        '0x1.e120d20d20d21p+6 0x1.7128e132ff7ebp+16 0x1.fe00000000000p+7 0x1.b46bd9b644c72p+2 '
        '0x1.4834834834834p+4 0x0.0p+0 0x1.4834834834834p+2 0x1.4834834834834p+1'
    ),
    'random 7: RGB 5x2 uniform': (
        '0x1.c2bef2b0370b2p+6 0x1.44af0a3d70a3dp+16 0x1.e000000000000p+7 0x1.3a0a7eda4c113p+2 '
        '0x0.0p+0 0x1.2700000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    'random 8: RGBA 13x160 salt and pepper': (
        '0x1.fe8b956488adep+6 0x1.898c81c577e94p+16 0x1.fe00000000000p+7 0x1.95b32f073b877p+1 '
        '0x1.e93b13b13b13cp+2 0x1.88d0bd0bd0bd1p+7 0x1.fec4ec4ec4ec4p+1 0x1.d3b13b13b13b2p+1'
    ),
    'random 9: RGBA 1x64 uniform': (
        '0x1.12c16d84ae4c2p+7 0x1.114f23c000000p+14 0x1.f600000000000p+7 0x1.d2ef3104b5a9ep+2 '
        '0x0.0p+0 0x1.5a70000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    'random 10: I;16 5x13 uniform': (
        '0x1.c0fc0fc0fc0fcp+6 0x1.e23d6a56a56a5p+16 0x1.fe00000000000p+7 0x1.da4f7bb9240dcp+2 '
        '0x1.589d89d89d89ep+3 0x0.0p+0 0x1.89d89d89d89d9p+0 0x1.89d89d89d89d9p+0'
    ),
    'random 11: LA 8x64 salt and pepper': (
        '0x1.fab4000000000p+6 0x1.97b6a730e0000p+17 0x1.fe00000000000p+7 0x1.95b26bd1a1fe0p+1 '
        '0x1.c840000000000p+5 0x0.0p+0 0x1.09a0000000000p+5 0x1.0360000000000p+5'
    ),
    'random 12: LA 3x160 uniform': (
        '0x1.0323333333333p+7 0x1.cca6840c83fb7p+16 0x1.fe00000000000p+7 0x1.261f4661ae114p+3 '
        '0x1.6800000000000p+3 0x0.0p+0 0x1.4000000000000p+1 0x1.4000000000000p+1'
    ),
    'random 13: P 3x160 thresholds': (
        '0x1.18dc5c38436cfp+7 0x1.1c1f72e000000p+17 0x1.fc00000000000p+7 0x1.7027823e1cc2fp+2 '
        '0x1.64aaaaaaaaaabp+4 0x1.99e8888888889p+7 0x1.2c00000000000p+3 0x1.aaaaaaaaaaaabp+2'
    ),
    'random 14: L 5x3 uniform': (
        '0x1.a6eeeeeeeeeefp+6 0x1.78fbd27d27d26p+16 0x1.e200000000000p+7 0x1.5f7a8568cb06bp+2 '
        '0x1.aaaaaaaaaaaabp+2 0x0.0p+0 0x0.0p+0 0x1.aaaaaaaaaaaabp+2'
    ),
    'random 15: I;16 8x97 salt and pepper': (
        '0x1.f2fab8be05474p+6 0x1.c401ecb6f2508p+16 0x1.fe00000000000p+7 0x1.2a6cbab7ebaa7p+3 '
        '0x1.354741fab8be1p+3 0x0.0p+0 0x1.49e59bb61a644p+1 0x1.07eae2f8151d0p+1'
    ),
    'random 16: I;16 160x8 salt and pepper': (
        '0x1.0014000000000p+7 0x1.ab6ad9970a3d6p+16 0x1.fe00000000000p+7 0x1.2d7c683c2d4abp+3 '
        '0x1.3100000000000p+3 0x0.0p+0 0x1.6800000000000p+1 0x1.2200000000000p+1'
    ),
    'random 17: P 160x2 blocks': (
        '0x1.f860af2953597p+6 0x1.3b23ccccccccdp+12 0x1.fe00000000000p+7 0x1.ea1ce3d4c0265p+1 '
        '0x1.4000000000000p+0 0x1.af5999999999ap+7 0x1.4000000000000p+1 0x1.4000000000000p+2'
    ),
    'random 18: RGBA 160x97 thresholds': (
        '0x1.0cd83d380c703p+7 0x1.e0ab498b2d649p+16 0x1.fe00000000000p+7 0x1.656351cfa1fa9p+2 '
        '0x1.4db61a6449e5ap+4 0x1.997ed86991279p+7 0x1.91a6449e59bb6p+1 0x1.5d4741fab8be0p+2'
    ),
    'random 19: P 160x13 salt and pepper': (
        '0x1.fb8a26411a9dcp+6 0x1.897f2f5619cfep+16 0x1.fe00000000000p+7 0x1.95ae3b2150460p+1 '
        '0x1.bb13b13b13b14p+2 0x1.8e13333333333p+7 0x1.9c4ec4ec4ec4ep+1 0x1.d9d89d89d89d9p+1'
    ),
    'random 20: RGB 8x160 thresholds': (
        '0x1.0e69b3564599fp+7 0x1.04cb677ab3333p+17 0x1.fe00000000000p+7 0x1.64b5338b3c310p+2 '
        '0x1.52c0000000000p+4 0x1.9177333333333p+7 0x1.4a00000000000p+1 0x1.a400000000000p+2'
    ),
    'random 21: RGB 2x1 blocks': (
        '0x1.8000000000000p+1 0x0.0p+0 0x0.0p+0 0x1.95c01a39fbd68p+0 0x0.0p+0 0x0.0p+0 0x1.9000000000000p+6 0x0.0p+0'
    ),
    'random 22: LA 2x8 thresholds': (
        '0x1.fac0000000001p+6 0x1.1bd2f1c000000p+18 0x1.f400000000000p+7 0x1.326b0553c7279p+2 '
        '0x1.c200000000000p+5 0x0.0p+0 0x1.2c00000000000p+4 0x1.9000000000000p+2'
    ),
    'random 23: LA 2x13 salt and pepper': (
        '0x1.4e27627627627p+6 0x1.8152c8245ae32p+17 0x1.fe00000000000p+7 0x1.83ddddc304951p+1 '
        '0x1.713b13b13b13bp+5 0x0.0p+0 0x1.9000000000000p+5 0x1.ec4ec4ec4ec4fp+3'
    ),
    'random 24: RGB 8x8 uniform': (
        '0x1.d73a95fe02fb4p+6 0x1.cd497b8000000p+15 0x1.fe00000000000p+7 0x1.d92f9bc99a507p+2 '
        '0x0.0p+0 0x1.5b38000000000p+7 0x0.0p+0 0x0.0p+0'
    ),
    'random 25: L 97x97 salt and pepper': (
        '0x1.00806bf618a68p+7 0x1.aae06856259f7p+17 0x1.fe00000000000p+7 0x1.95be70b84c70dp+1 '
        '0x1.f08bbd80f04d1p+5 0x0.0p+0 0x1.07a99660ea34ep+5 0x1.0b518ad7a68a5p+5'
    ),
    'random 26: RGB 97x160 thresholds': (
        '0x1.108c643ec234ap+7 0x1.dfd3a8a975b64p+16 0x1.fe00000000000p+7 0x1.6561533851866p+2 '
        '0x1.4c0fd5c5f02a4p+4 0x1.98b7d18cee94ep+7 0x1.6376c34c893cbp+1 0x1.5acddb0d3224fp+2'
    ),
    'random 27: LA 8x3 thresholds': (
        '0x1.2415555555555p+7 0x1.9ba8a9c71c71cp+17 0x1.fe00000000000p+7 0x1.31840b795e2dcp+2 '
        '0x1.b155555555555p+5 0x0.0p+0 0x1.2c00000000000p+5 0x1.4d55555555556p+4'
    ),
    'random 28: LA 64x64 thresholds': (
        '0x1.0d65a00000000p+7 0x1.0e39c60800000p+18 0x1.fe00000000000p+7 0x1.6536f3e4ad381p+2 '
        '0x1.1eb8000000000p+6 0x0.0p+0 0x1.26ec000000000p+4 0x1.89c0000000000p+4'
    ),
    'random 29: RGBA 2x160 salt and pepper': (
        '0x1.fc2d6b9a9d37ep+6 0x1.7e145328f5c29p+16 0x1.fe00000000000p+7 0x1.95405a7e65ca8p+1 '
        '0x1.0e00000000000p+3 0x1.923cccccccccdp+7 0x1.e000000000000p+1 0x1.4000000000000p+2'
    ),
    'random 30: LA 1x160 thresholds': (
        '0x1.034999999999ap+7 0x1.16bb4b5c28f5cp+16 0x1.fe00000000000p+7 0x1.5f54f43e07047p+2 '
        '0x1.4a00000000000p+5 0x0.0p+0 0x1.2200000000000p+4 0x1.0400000000000p+4'
    ),
    'random 31: RGB 1x8 salt and pepper': (
        '0x1.23a9ce40c4e2cp+7 0x1.833af00000000p+14 0x1.fe00000000000p+7 0x1.7a3d0260d3a50p+1 '
        '0x1.9000000000000p+3 0x1.5e80000000000p+7 0x0.0p+0 0x1.9000000000000p+3'
    ),
    'random 32: L 5x97 salt and pepper': (
        '0x1.d2882e73116b2p+6 0x1.b7d74107c61c4p+17 0x1.fe00000000000p+7 0x1.94971887d0964p+1 '
        '0x1.db0d3224f2cdep+5 0x0.0p+0 0x1.2741fab8be055p+5 0x1.c3f5717c0a8e8p+4'
    ),
    'random 33: I;16 1x160 uniform': (
        '0x1.0943333333333p+7 0x1.d17df1c28f5c3p+14 0x1.fc00000000000p+7 0x1.0bf6b2323281ap+3 '
        '0x1.0400000000000p+3 0x0.0p+0 0x1.1800000000000p+2 0x1.9000000000000p+1'
    ),
    'random 34: P 97x1 uniform': (
        '0x1.143672fe1877cp+7 0x1.d26d23c74c6d6p+13 0x1.f400000000000p+7 0x1.c5d89b1105726p+2 '
        '0x0.0p+0 0x1.46893cb376c35p+7 0x0.0p+0 0x0.0p+0'
    ),
    'random 35: LA 8x8 thresholds': (
        '0x1.2228000000000p+7 0x1.6ea15c1c00000p+18 0x1.fe00000000000p+7 0x1.5f397f6d691bbp+2 '
        '0x1.0cc0000000000p+6 0x0.0p+0 0x1.f400000000000p+3 0x1.db00000000000p+4'
    ),
    'random 36: L 3x64 thresholds': (
        '0x1.1070000000000p+7 0x1.336397f8e38e4p+18 0x1.fe00000000000p+7 0x1.6282ae0c4be3ap+2 '
        '0x1.b9aaaaaaaaaabp+5 0x0.0p+0 0x1.23aaaaaaaaaaap+4 0x1.b155555555555p+4'
    ),
    'random 37: RGBA 160x2 thresholds': (
        '0x1.0fe514e4086bep+7 0x1.0c593af800000p+17 0x1.fe00000000000p+7 0x1.633db7dc6b1e7p+2 '
        '0x1.2200000000000p+4 0x1.999cccccccccdp+7 0x1.4000000000000p+1 0x1.a400000000000p+2'
    ),
    'random 38: L 97x2 thresholds': (
        '0x1.05ae2f8151d08p+7 0x1.2dcc96842d2a5p+18 0x1.fe00000000000p+7 0x1.62a2133ce1294p+2 '
        '0x1.a8be054741facp+5 0x0.0p+0 0x1.20a8e83f5717cp+4 0x1.7b61a6449e59bp+4'
    ),
    'random 39: P 13x1 blocks': (
        '0x1.8c19ace8b8584p+7 0x1.57fcf86d10a9bp+13 0x1.f400000000000p+7 0x1.47d9a63a02486p+1 '
        '0x0.0p+0 0x1.aaec4ec4ec4ecp+7 0x0.0p+0 0x0.0p+0'
    ),
}


def _stored(name: str) -> dict[str, float]:
    return dict(zip(KEYS, (float.fromhex(text) for text in OPENCV[name].split())))


def test_the_stored_set_is_the_corpus():
    assert set(OPENCV) == set(IMAGES)


@pytest.mark.parametrize('name', sorted(IMAGES))
def test_the_numpy_function_gives_opencvs_numbers_bit_for_bit(name):
    computed = compute_image_metrics(IMAGES[name]())
    assert list(computed) == list(KEYS)
    assert all(type(value) is float and math.isfinite(value) for value in computed.values())
    assert {key: value.hex() for key, value in computed.items()} == {
        key: value.hex() for key, value in _stored(name).items()
    }


def test_the_2x2_opening_keeps_opencvs_shift():
    """OpenCV's 2x2 opening moves a solid 2x2 block a pixel down and right (contract 0.6): three of its four pixels
    count as lone specks, so salt_and_pepper of a mid-grey 6x6 image holding one such block of white is 3 / 36; a
    textbook opening would keep the block and count none."""
    pixels = np.full((6, 6), 128, dtype=np.uint8)
    pixels[2:4, 2:4] = 255
    computed = compute_image_metrics(Image.fromarray(pixels, 'L'))
    assert computed['salt_and_pepper'] == 3 / 36 * 100


def _opencv_metrics(img):
    """The OpenCV version of compute_image_metrics, as it was before rule 3.1."""
    import cv2

    if img.mode != 'RGB':
        img = to_rgb(img)
    gray = img.convert('L')
    stat = ImageStat.Stat(img)
    try:
        r, g, b = stat.mean
    except ValueError:
        r = g = b = stat.mean[0]
    rgb = np.asarray(img)
    gray_pixels = np.array(gray)
    salt = gray_pixels >= 244
    pepper = gray_pixels <= 10
    kernel = np.ones((2, 2), np.uint8)
    salt_open = cv2.morphologyEx(salt.astype(np.uint8), cv2.MORPH_OPEN, kernel)
    pepper_open = cv2.morphologyEx(pepper.astype(np.uint8), cv2.MORPH_OPEN, kernel)
    isolated = np.sum(salt & ~salt_open.astype(np.uint8)) + np.sum(pepper & ~pepper_open.astype(np.uint8))
    under, over = _exposure_clipping(gray)
    return {
        'brightness': float(np.sqrt(0.241 * r * r + 0.691 * g * g + 0.068 * b * b)),
        'blurriness': float(cv2.Laplacian(np.array(gray), cv2.CV_64F).var()),
        'contrast': float(int(rgb.max()) - int(rgb.min())),
        'entropy': float(img.entropy()),
        'salt_and_pepper': float(isolated / gray_pixels.size * 100),
        'saturation': _mean_hsv_saturation(rgb),
        'pct_underexposed': under,
        'pct_overexposed': over,
    }


@pytest.mark.parametrize('name', sorted(IMAGES))
def test_where_opencv_is_installed_both_ways_give_the_same_numbers(name):
    pytest.importorskip('cv2')
    image = IMAGES[name]()
    assert {key: value.hex() for key, value in compute_image_metrics(image).items()} == {
        key: value.hex() for key, value in _opencv_metrics(image).items()
    }
