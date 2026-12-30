import io
import numbers
import os
import re
import threading
import time
import warnings
from datetime import datetime
from itertools import islice
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import requests

from ..flat_view import flat_projection
from .client import FieldTypeError, _check_everyone_level, get_client
from .copy_objects import (
    OBJECT,
    batch_field_types,
    copy_passes,
    image_paths,
    listing,
    parent_sample_id,
    parents_in_target,
    refuse_unknown,
    source_field_types,
)
from .path_prefixes import PathRule, check_collisions
from .sample import Sample, _jsonable
from .version_view import VersionView
from .view import Condition, DatasetView, SampleQuery, filters_from_view_content

# `field__op=value` suffixes accepted by Dataset.filter(), mapped to the wire operator that
# backend/routers/datasets.py's parse_filter_node actually implements.
#
# An unknown suffix RAISES — it must never silently degrade to equality. `brightness__between=[..]`
# used to become `brightness = '[0.3, 0.8]'` and `scene__nin=[...]` became `scene = [...]`, both
# matching zero rows with no error, so a typo returned a plausible wrong answer.
_FILTER_OPS: Dict[str, str] = {
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "ne": "!=",
    "in": "in",
    "nin": "not in",
    "not_in": "not in",
    "contains": "contains",
    "exists": "exists",
    "not_exists": "not_exists",
    "is_null": "is_null",
    "is_not_null": "is_not_null",
    "is_empty": "is_empty",
    "is_not_empty": "is_not_empty",
}

# Unary operators: the kwarg's bool chooses the polarity, so `reviewed__exists=False` means "the
# key is absent" rather than being compared against False. (when_true, when_false)
_FILTER_UNARY_OPS: Dict[str, tuple] = {
    "exists": ("exists", "not_exists"),
    "not_exists": ("not_exists", "exists"),
    "is_null": ("is_null", "is_not_null"),
    "is_not_null": ("is_not_null", "is_null"),
    "is_empty": ("is_empty", "is_not_empty"),
    "is_not_empty": ("is_not_empty", "is_empty"),
}


def _cgroup_headroom_bytes() -> Optional[int]:
    """Memory this process's cgroup (v2) may still allocate, or None without a limit. A memory-capped
    child (the scheduled map re-fit runs under systemd-run -p MemoryMax=...) is killed at its limit,
    not when the host runs out, so its fit must be sized by what the limit leaves."""
    try:
        with open("/proc/self/cgroup") as f:
            path = next(line.split(":", 2)[2].strip() for line in f if line.startswith("0::"))
        folder = os.path.join("/sys/fs/cgroup", path.lstrip("/"))
        with open(os.path.join(folder, "memory.max")) as f:
            limit = f.read().strip()
        if limit == "max":
            return None
        with open(os.path.join(folder, "memory.current")) as f:
            used = int(f.read().strip())
        # Page cache of files read (the exported vectors) is charged to the cgroup but reclaimed
        # before an out-of-memory kill, like the host's MemAvailable counts it as available.
        with open(os.path.join(folder, "memory.stat")) as f:
            stat = dict(line.split() for line in f)
        cached = int(stat.get("active_file", 0)) + int(stat.get("inactive_file", 0))
        return max(0, int(limit) - used + cached)
    except Exception:
        return None


def _available_ram_bytes() -> int:
    """Best-effort available RAM in bytes (psutil → /proc/meminfo → 8 GB), never more than the
    process's own cgroup memory limit leaves."""
    available = None
    try:
        import psutil

        available = int(psutil.virtual_memory().available)
    except Exception:
        pass
    if available is None:
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        available = int(line.split()[1]) * 1024
                        break
        except Exception:
            pass
    if available is None:
        available = 8 * 1024**3
    headroom = _cgroup_headroom_bytes()
    return available if headroom is None else min(available, headroom)


# The fit's peak memory per fit point, in float32 vectors of the field's dimension. Measured
# with `fridge.map_fit`'s code path in a cgroup scope (peak anonymous memory minus the
# resident vectors, per fit point; umap-learn defaults, cosine, 15 neighbours):
#   512-d: 18.3 KB at 300k fit points, 21.5 KB at 600k, 26.4 KB at 1.2M
#   1024-d: 29.8 KB at 300k, 35.9 KB at 600k
# plus one more vector (the sampled subset's copy) when the fit is a sample of the rows. The cost grows
# with the fit size until pynndescent's tree count stops growing (~1.4M points). 13 vectors covers the
# measured 512-d cost at that plateau to within the 25% headroom `_auto_fit_sample_size` keeps, and
# over-estimates 1024-d; the scheduled map re-fit then measures each fit and sizes the next from that.
# Was 10, which proved too small for 512-d fits inside a memory cap.
FIT_VECTOR_COPIES = 13
# The smallest fit _auto_fit_sample_size runs (or all points, if fewer): below it a map is not usable.
MINIMUM_FIT_POINTS = 50_000


def default_fit_bytes_per_point(dim: int) -> int:
    """The fit's memory per fit point when nothing better was measured: FIT_VECTOR_COPIES float32
    vectors of `dim` (it scales with the dimension; no fixed term, no cap)."""
    return dim * 4 * FIT_VECTOR_COPIES


def _auto_fit_sample_size(total: int, dim: int, bytes_per_point: Optional[int] = None) -> int:
    """Pick how many vectors to FIT UMAP on, scaled to available RAM (RAM is the only limit).

    ALL `total` points are projected regardless — this only sizes the fit subset. UMAP's manifold
    is well captured by a large random sample (more = better, with diminishing returns), so we fit
    on as many as RAM allows, up to `total` (fit-on-all = best fidelity). The full float32 vector
    array (total*dim*4) is already resident; `budget` is the headroom left for the fit's extra
    allocations, and the per-point cost scales with `dim`, so a 1024-d field is allotted ~half the
    points of a 512-d one — matching that clip@512 fit ALL where dinov3@1024 OOM'd at a similar N.
    `bytes_per_point` replaces that default with a measured cost (the scheduled map re-fit measures each
    fit's memory and sizes the next one from it).
    """
    # avail is read AFTER the vector array is resident, so it already excludes that array.
    avail = _available_ram_bytes()
    # Use ~75% of remaining free RAM for the fit; the other ~25% is headroom (the measured cost per point
    # still grows with the fit size). Want dinov3 to fit MORE? Free the prior field's RAM before fitting
    # the next one — see compute_visualization's caller. With FIT_VECTOR_COPIES=13 a 1024-d field gets
    # ~1.37M fit points at ~110 GB free. The scheduled re-fit measures its cost and sizes from that.
    budget = int(avail * 0.75)
    per_point = bytes_per_point or default_fit_bytes_per_point(dim)
    allowed = budget // per_point if per_point else total
    fit_n = int(min(total, max(0, allowed)))
    fit_n = max(min(total, MINIMUM_FIT_POINTS), fit_n)  # always fit on a usable minimum
    pct = 100.0 * fit_n / total
    tail = " — ALL points (max fidelity)" if fit_n >= total else ""
    print(f"  Auto fit-size: ~{avail / 1e9:.0f} GB free → fit UMAP on {fit_n:,}/{total:,} ({pct:.0f}%){tail}")
    if fit_n > 800_000:
        print(
            f"    (fitting on {fit_n:,} is high quality but CPU-heavy — can take 30+ min to a "
            f"few hours; pass a smaller fit_sample_size to trade a little fidelity for speed.)",
        )
    return fit_n


class _PlacementHold:
    """While this process writes a full layout of a map, the server places no new sample on it (each would keep
    a spot from the old layout): it holds placement, renewed from a thread until released. A process that dies
    stops renewing, and the hold lapses on its own.

    A hold that lapsed while this process was still working (renewals failing for longer than the hold lasts:
    the server unreachable, or a long call holding the GIL) let samples be placed from the old layout meanwhile.
    ``ensure_held`` says so: before the first coordinate is written it raises, with the old layout still whole.
    Its deadline is kept on this machine's monotonic clock, from before each renewal's request, so a clock
    difference with the server can't hide a lapse."""

    def __init__(self, client, dataset_id, field_name, enabled=True):
        self.client, self.dataset_id, self.field_name, self.enabled = client, dataset_id, field_name, enabled
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state = threading.Lock()
        self._deadline = 0.0
        self._lapsed = False

    def _renew(self, client) -> dict:
        began = time.monotonic()
        answer = client.hold_map_placement(self.dataset_id, self.field_name)
        with self._state:
            if self._deadline and began > self._deadline:
                self._lapsed = True  # the previous hold had ended before this one began
            self._deadline = began + (answer.get("hold_seconds") or 600)
        return answer

    def ensure_held(self, renew=True) -> None:
        """Raise if the hold lapsed at any point so far (renewing it first, from this thread)."""
        if not self.enabled:
            return
        if renew:
            try:
                self._renew(self.client)
            except Exception:
                pass  # judged by the last renewal that answered
        with self._state:
            lapsed = self._lapsed or time.monotonic() > self._deadline
        if lapsed:
            raise RuntimeError(
                f"The hold on placement of '{self.field_name}' lapsed (renewals failed for longer than it lasts), "
                "so new samples may have been placed from the old layout meanwhile",
            )

    def __enter__(self):
        if not self.enabled:
            return self
        answer = self._renew(self.client)
        if not answer.get("held_until"):  # a field without a map: nothing is placed on it, so nothing to hold
            self.enabled = False
            return self
        renewer = self.client.clone()  # its own session, for its own thread
        every = answer.get("renew_seconds") or 120

        def renew():
            while not self._stop.wait(every):
                try:
                    self._renew(renewer)
                except Exception as error:  # the next renewal tries again; the hold outlasts a few misses
                    warnings.warn(
                        f"Could not renew the hold on placement of '{self.field_name}': {error}",
                        stacklevel=2,
                    )

        self._thread = threading.Thread(target=renew, name="fridge-placement-hold", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        if not self.enabled:
            return False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        try:
            self.client.release_map_placement(self.dataset_id, self.field_name)
        except Exception as error:
            warnings.warn(
                f"Could not release the hold on placement of '{self.field_name}' (it lapses): {error}",
                stacklevel=2,
            )
        return False


def _parallel_queries(reducer):
    """Make the fitted UMAP project new points on every core: pynndescent answers a batch of queries on
    one thread unless ``parallel_batch_queries`` is set (measured 4x faster on 32 cores, 2026-10-21; the
    per-thread working memory is a visited-bitset of the index, ~n/8 bytes). The search function is
    rebuilt lazily with the setting.

    Not reproducible run to run for ~0.4% of the points (measured with a 150k fit, 30k projected,
    512-d): pynndescent's parallel search shares one random state across threads, so the hardest points
    get other neighbours, and ~0.3% land far from where another run put them. In aggregate the result
    is the same as serial (recall@15 0.974 either way). The re-fit computes coordinates once; only a
    comparison of two runs sees the difference. Serial is exact but
    about 3x slower."""
    index = getattr(reducer, "_knn_search_index", None)  # None for small fits (exact neighbours)
    if index is None or getattr(index, "parallel_batch_queries", True):
        return
    index.parallel_batch_queries = True
    for compiled in ("_search_function", "_deheap_function"):
        if compiled in index.__dict__:
            delattr(index, compiled)


def fit_reducer(vectors, fit_sample_size, method="umap", timings=None, n_components=2):
    """Fit UMAP (or PCA) on all ``vectors`` or a random subset of ``fit_sample_size`` (-1 = all), then
    project the rest through the fitted model in batches, on all cores. Returns ``(reducer, coords)``
    with one row of ``n_components`` numbers per input row: 2 for a map's 2D layout, 3 for its 3D one,
    which is a fit of its own with the same settings. ``timings`` (a dict), if given, gets ``fit_seconds``
    and ``transform_seconds``. Shared by ``Dataset.compute_visualization`` and the scheduled map re-fit's
    memory-capped child (``fridge.map_fit``).

    With a graphics card, the projection finds each left-out point's nearest fitted points by an exact
    search on the card (``fridge.exact_neighbours``). The re-fit's child calls this inside
    ``exact_neighbours.by_the_index()``: its memory allowance is reckoned for the fit alone, not for the
    card's libraries beside it."""
    import time

    import numpy as np

    from .. import exact_neighbours

    tqdm: Any
    try:
        from tqdm import tqdm  # type: ignore[no-redef]
    except ImportError:
        tqdm = None

    total = len(vectors)
    if method == "umap":
        try:
            import umap
        except ImportError:
            raise ImportError(
                "umap-learn is required. Install with: pip install umap-learn (or: pip install \"freedomridge[all]\")",
            )
        reducer = umap.UMAP(
            n_components=n_components,
            n_neighbors=min(15, total - 1),
            min_dist=0.1,
            metric='cosine',
            verbose=True,
        )
    elif method == "pca":
        from sklearn.decomposition import PCA

        reducer = PCA(n_components=n_components)
    else:
        raise ValueError(f"Unknown visualization method: {method!r} (use 'umap', 'pca', or 'tsne')")

    coords = np.empty((total, n_components), dtype=np.float32)
    started = time.monotonic()
    if fit_sample_size == -1 or total <= fit_sample_size:
        print(f"Running {method.upper()} on all {total:,} vectors...")
        coords = reducer.fit_transform(vectors)
        fitted = time.monotonic()
    else:
        # Fit on a random subset, then project the rest in batches.
        print(f"Fitting {method.upper()} on {fit_sample_size:,} random samples...")
        rng = np.random.default_rng(42)
        fit_indices = rng.choice(total, size=fit_sample_size, replace=False)
        fit_indices.sort()
        remaining_indices = np.setdiff1d(np.arange(total), fit_indices)

        coords[fit_indices] = reducer.fit_transform(vectors[fit_indices])
        fitted = time.monotonic()
        _parallel_queries(reducer)

        transform_batch = 50000
        print(f"Transforming remaining {len(remaining_indices):,} vectors...")
        pbar = tqdm(total=len(remaining_indices), desc="Transforming") if tqdm else None
        # With a graphics card, each batch's nearest fitted points are found by an exact search on it and not by
        # the index, which on a large fit is the slower of the two by far (fridge/exact_neighbours.py).
        with exact_neighbours.searching_exactly(reducer) as search:
            if search is not None:
                print("  Neighbours of the left-out points: an exact search on the graphics card")
            for i in range(0, len(remaining_indices), transform_batch):
                batch_idx = remaining_indices[i : i + transform_batch]
                coords[batch_idx] = reducer.transform(vectors[batch_idx])
                if pbar:
                    pbar.update(len(batch_idx))
        if pbar:
            pbar.close()
    if timings is not None:
        timings["fit_seconds"] = round(fitted - started, 1)
        timings["transform_seconds"] = round(time.monotonic() - fitted, 1)
    return reducer, coords


def _refusal_code(error: BaseException) -> Optional[str]:
    """The `code` of the server's answer that an HTTP error carries, None where there is none."""
    response = getattr(error, "response", None)
    try:
        body = response.json() if response is not None else None
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


def _layout_fits(map_dims: Optional[str], dims: Optional[int] = None) -> List[int]:
    """The fits compute_visualization makes, in order: 2 for a 2D layout, 3 for a 3D one. ``map_dims`` is the
    dataset's layouts setting, None where none applies (a patch scale, a server older than the setting)."""
    if map_dims is None:
        return [dims or 2]
    by_setting = {"2d": [2], "3d": [3], "both": [2, 3]}
    if map_dims not in by_setting:
        raise ValueError(f"This SDK does not know the dataset's map_dims {map_dims!r}: it is older than the server")
    fits = by_setting[map_dims]
    if dims is None:
        return fits
    if dims not in fits:
        raise ValueError(
            f"dims={dims} asks for a layout this dataset does not have: its map_dims is '{map_dims}'. A manager of "
            "the dataset can change that, with client.update_dataset(id, map_dims='both') "
            "(PATCH /datasets/{id} with map_dims)",
        )
    return [dims]


_PATCH_SCALE_RE = re.compile(r"^(?P<base>.+)_patch_(?P<rows>\d+)x(?P<cols>\d+)$")


def _stage_label(part: str, limit: int = 80) -> str:
    """A filter-bar chip label from a query part: the text itself, shortened when a long list makes it wide."""
    return part if len(part) <= limit else part[: limit - 1].rstrip() + "…"


def _patch_tile_fields(field_name: str) -> Optional[List[str]]:
    """Expand a patch-scale virtual field into its per-tile field names.

    A patch-scale field like ``clip_patch_8x8`` has no embeddings of its own — its data lives across
    one regular field per tile (``clip_patch_8x8_r0c0`` … ``_r7c7``, the full NxN grid). Returns that
    tile list (each a normal field the API already serves and accepts coordinates for), or None if
    ``field_name`` is not a patch-scale field.
    """
    m = _PATCH_SCALE_RE.match(field_name)
    if not m:
        return None
    rows, cols = int(m.group("rows")), int(m.group("cols"))
    if rows < 1 or cols < 1:
        return None  # a malformed 0xN / Nx0 grid is not a real patch-scale field
    return [f"{field_name}_r{r}c{c}" for r in range(rows) for c in range(cols)]


def _media_metadata(img, filepath):
    """Basic media metadata from a PIL image: width/height/aspect_ratio/megapixels,
    plus file_size_bytes when the filepath is a readable local file. PIL reads image
    dimensions from the header without decoding pixels, so this is cheap."""
    w, h = img.size
    meta = {
        "width": int(w),
        "height": int(h),
        "aspect_ratio": round(w / h, 4) if h else 0.0,
        "megapixels": round(w * h / 1e6, 3),
    }
    try:
        if os.path.isfile(filepath):
            meta["file_size_bytes"] = os.path.getsize(filepath)
    except OSError:
        pass
    return meta


def _saturation(img):
    """Mean saturation (0-255) of an RGB image, as PIL's HSV conversion gives it — washed-out/grayscale
    images score low, vivid ones high."""
    import numpy as np

    return _mean_hsv_saturation(np.asarray(img))


# Pixels per strip in _mean_hsv_saturation: its temporary arrays (up to 8 bytes a pixel) then stay in a
# core's cache. Several times larger and the strips no longer fit, and with the whole image at once (about
# 200 MB of temporaries for an 8 MP photo) 16 processes computed it 14 times slower than in strips.
_SATURATION_STRIP_PIXELS = 1 << 16


def _mean_hsv_saturation(rgb):
    """``float(_hsv_saturation(rgb).mean())``, the same value, computed a strip of rows at a time so that the
    temporary arrays stay in cache: memory bandwidth is what limits processes computing metrics side by side.
    The S values are integers, so their sum is exact in any order, as it is in ``mean()``."""
    import numpy as np

    rows = max(1, _SATURATION_STRIP_PIXELS // rgb.shape[1])
    total = 0
    for start in range(0, rgb.shape[0], rows):
        total += int(_hsv_saturation(rgb[start : start + rows]).sum(dtype=np.uint64))
    return float(np.float64(total) / (rgb.shape[0] * rgb.shape[1]))


def _hsv_saturation(rgb):
    """The S channel of ``Image.convert("HSV")`` for an RGB uint8 array, identical value for value but
    faster than converting the whole image. PIL computes each pixel's S as
    ``(int)((float)(max - min) / (float)max * 255.0)``, and 0 where ``max == min``."""
    import numpy as np

    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    high = np.maximum(np.maximum(r, g), b)
    low = np.minimum(np.minimum(r, g), b)
    # max - min is 0 wherever max is, so skipping those divisions leaves the 0 PIL gives them.
    ratio = np.divide(high - low, high, out=np.zeros(high.shape, np.float32), where=high != 0, dtype=np.float32)
    return (ratio.astype(np.float64) * 255.0).astype(np.uint8)


def _exposure_clipping(gray):
    """(pct_underexposed, pct_overexposed): percentage of pixels clipped at the
    histogram extremes of the grayscale image — crushed shadows / blown highlights."""
    import numpy as np

    g = np.asarray(gray)
    return float((g <= 5).mean() * 100.0), float((g >= 250).mean() * 100.0)


def _require_metric_dependencies():
    try:
        import numpy  # noqa: F401
        from PIL import ImageStat  # noqa: F401
    except ImportError:
        raise ImportError("Please install: pip install numpy Pillow  (or: pip install \"freedomridge\")")


def _laplacian_variance(gray):
    """The variance of the Laplacian of a grey-level PIL image, exactly as OpenCV's
    ``cv2.Laplacian(np.array(gray), cv2.CV_64F).var()`` gives it, bit for bit, with numpy alone: the 3x3 kernel
    [[0, 1, 0], [1, -4, 1], [0, 1, 0]] with the border reflected without repeating the edge (OpenCV's
    BORDER_REFLECT_101, numpy's pad mode "reflect"; an axis of length 1 repeats its one value in both), in whole
    numbers (the sums lie in -1020..1020), then float64, and the variance over the H x W array (another shape sums
    in another order)."""
    import numpy as np

    pixels = np.array(gray, dtype=np.int16)
    around = np.pad(pixels, 1, mode="reflect")
    laplacian = around[1:-1, :-2] + around[1:-1, 2:]
    laplacian += around[:-2, 1:-1]
    laplacian += around[2:, 1:-1]
    del around
    pixels *= 4
    laplacian -= pixels
    del pixels
    return float(np.ascontiguousarray(laplacian, dtype=np.float64).var())


def _opened_2x2(mask):
    """``cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))`` for a boolean mask, as OpenCV computes
    it: an erosion then a dilation, both with the kernel's anchor at (1, 1), so each takes the minimum (maximum) of a
    pixel, the one above it, the one to its left and the one above-left, pixels outside the image ignored. With an
    even kernel that shifts the opened mask a pixel down and right (a solid 2x2 block comes back moved, so three of
    its four pixels count as lone specks); the copy keeps that, so the numbers stay what they always were."""
    eroded = mask.copy()
    eroded[1:, :] &= mask[:-1, :]
    eroded[:, 1:] &= mask[:, :-1]
    eroded[1:, 1:] &= mask[:-1, :-1]
    opened = eroded.copy()
    opened[1:, :] |= eroded[:-1, :]
    opened[:, 1:] |= eroded[:, :-1]
    opened[1:, 1:] |= eroded[:-1, :-1]
    return opened


def compute_image_metrics(img):
    """Image-quality metrics for one PIL image, exactly as ``Dataset.compute_metrics`` stores them.

    Returns a dict with the keys ``brightness``, ``blurriness``, ``contrast``, ``entropy``,
    ``salt_and_pepper``, ``saturation``, ``pct_underexposed`` and ``pct_overexposed`` (all floats).
    A non-RGB image is converted to RGB first. Use this to compute the same metrics before upload.

    Needs numpy and Pillow only, both in the base install. The numbers are the ones the OpenCV version of this
    function gave, bit for bit; the server's image metrics job computes them with this function too.
    """
    _require_metric_dependencies()
    import numpy as np
    from PIL import ImageStat

    from .image_modes import to_rgb

    if img.mode != "RGB":
        img = to_rgb(img)
    gray = img.convert("L")

    stat = ImageStat.Stat(img)
    try:
        r, g, b = stat.mean
    except ValueError:
        r = g = b = stat.mean[0]
    brightness = float(np.sqrt(0.241 * r * r + 0.691 * g * g + 0.068 * b * b))

    blurriness = _laplacian_variance(gray)

    # The spread of the channel values: what the last minus the first non-empty bin of a 256-bin
    # histogram gives, without the histogram (which took most of this function's time).
    rgb = np.asarray(img)
    contrast = float(int(rgb.max()) - int(rgb.min()))

    gray_pixels = np.array(gray)
    salt = gray_pixels >= 244
    pepper = gray_pixels <= 10
    isolated = np.count_nonzero(salt & ~_opened_2x2(salt)) + np.count_nonzero(pepper & ~_opened_2x2(pepper))
    salt_and_pepper = float(isolated / gray_pixels.size * 100)

    under, over = _exposure_clipping(gray)
    return {
        "brightness": brightness,
        "blurriness": blurriness,
        "contrast": contrast,
        "entropy": float(img.entropy()),
        "salt_and_pepper": salt_and_pepper,
        "saturation": _mean_hsv_saturation(rgb),
        "pct_underexposed": under,
        "pct_overexposed": over,
    }


# What each field Dataset.compute_metadata() and compute_metrics() write means, as (description, unit), unit None
# where there is none: true of how the code above makes each value (the metrics are compute_image_metrics() on the
# image as 8-bit RGB, its grey levels Pillow's convert("L"); the metadata is _media_metadata()). A run of either
# gives them to the fields it wrote a value of, where a field has none of its own (Dataset._describe_computed).
# Exported as fridge.COMPUTED_FIELD_DESCRIPTIONS, so a dataset computed before can be given them with
# set_field_description.
COMPUTED_FIELD_DESCRIPTIONS: Dict[str, tuple[str, Optional[str]]] = {
    'width': ("The image's width in pixels, as stored in the file (a camera's rotation tag isn't applied).", 'px'),
    'height': ("The image's height in pixels, as stored in the file (a camera's rotation tag isn't applied).", 'px'),
    'aspect_ratio': (
        'Width divided by height, rounded to 4 decimal places: above 1 for a landscape image, below 1 for portrait.',
        None,
    ),
    'megapixels': ('Width times height in millions of pixels, rounded to 3 decimal places.', 'MP'),
    'file_size_bytes': (
        "The image file's size, recorded only when the sample's path named a file on the disk of the machine that "
        'ran compute_metadata() (never for s3:// files).',
        'bytes',
    ),
    'brightness': (
        "Perceived brightness of the image's average colour, the square root of 0.241·R² + 0.691·G² + 0.068·B² of "
        'its mean red, green and blue values, from 0 (black) to 255 (white).',
        None,
    ),
    'blurriness': (
        'Variance of the Laplacian of the grey-level image: low values suggest a blurry image and high values a '
        'sharp one, despite the name.',
        None,
    ),
    'contrast': ('The highest minus the lowest value over all pixels and all three colour channels, 0 to 255.', None),
    'entropy': (
        'Shannon entropy of the red, green and blue values taken as one 768-bin histogram, from about 1.6 for a single '
        'flat colour to about 9.6 when every value is equally common.',
        'bits',
    ),
    'salt_and_pepper': (
        'Share of pixels that are lone near-white (grey level 244 or more) or near-black (10 or less) specks, the '
        'ones a 2×2 morphological opening removes: a sign of salt-and-pepper noise.',
        '%',
    ),
    'saturation': (
        'Mean colour saturation of the pixels on the HSV scale, from 0 (grey) to 255 (fully saturated colour).',
        None,
    ),
    'pct_underexposed': ('Share of pixels whose grey level is 5 or less (of 255): crushed shadows.', '%'),
    'pct_overexposed': ('Share of pixels whose grey level is 250 or more (of 255): blown highlights.', '%'),
}


# The eight fields compute_image_metrics() gives and compute_metrics() writes, in that order.
METRIC_FIELDS = (
    'brightness',
    'blurriness',
    'contrast',
    'entropy',
    'salt_and_pepper',
    'saturation',
    'pct_underexposed',
    'pct_overexposed',
)


def _held_values(metadata, written=()):
    """The COMPUTED_FIELD_DESCRIPTIONS fields a sample already holds a value of, less those a run wrote for it
    (`written`): values the run can't vouch for, which keep their field from its description."""
    return {name for name in COMPUTED_FIELD_DESCRIPTIONS if name not in written and metadata.get(name) is not None}


def _default_s3_image_loader():
    """Returns a callable that downloads images from S3 or local paths.

    Supported inputs:
      - s3://bucket/key       → bucket is parsed from the path (no env var needed)
      - any other path        → opened as a local file via PIL: an absolute path as it is (an external drive
                                mounted at /media/<user>/... included), a relative one under FRIDGE_DATA_ROOT

    The loader uses the ambient boto3 credential chain (env vars, ~/.aws,
    IAM role) — for per-dataset credentials in the web UI, use the backend's
    /api/samples/{id}/media proxy instead.
    """
    from PIL import Image

    from .image_modes import to_rgb

    s3_client = None

    def open_rgb(path):
        with Image.open(path) as image:
            return to_rgb(image)

    def loader(filepath: str) -> Image.Image | None:
        nonlocal s3_client
        if filepath.startswith("s3://"):
            parts = filepath[5:].split("/", 1)
            b, key = parts[0], parts[1]
        else:
            if not os.path.isabs(filepath):
                filepath = os.path.join(os.environ.get('FRIDGE_DATA_ROOT', ''), filepath)
            return open_rgb(filepath)

        # Local demo backfills need neither boto3 nor an AWS credential lookup.
        if s3_client is None:
            import boto3

            s3_client = boto3.client('s3')
        buf = io.BytesIO()
        s3_client.download_fileobj(Bucket=b, Key=key, Fileobj=buf)
        buf.seek(0)
        return open_rgb(buf)

    return loader


class Dataset:
    """
    The main interface for working with Freedom Ridge datasets.

    Creating/Loading:
        dataset = Dataset("my_dataset")  # Creates or loads

    Querying (3 syntaxes):
        # 1. Direct attribute access
        s = dataset.samples
        view = s[(s.brightness > 0.5) & (s.scene == "highway")]

        # 2. SQL-like string
        view = dataset.query("brightness > 0.5 AND scene = 'highway'")

        # 3. Django-style keyword args
        view = dataset.filter(scene="highway", brightness__gt=0.5)

    Iterating:
        for sample in view:
            print(sample.filepath)
    """

    def __init__(
        self,
        name: str,
        description: Optional[str] = None,
        media_fields: Optional[List[str]] = None,
        storage_config_id: Optional[int] = None,
        is_global: bool = False,
        everyone_level: Optional[str] = None,
    ):
        """Load an existing dataset by name, or create it if none exists.

        Args:
            name: Dataset name (unique).
            description, media_fields, storage_config_id, is_global, everyone_level: used only
                when CREATING a new dataset; ignored if one named ``name``
                already exists (with a warning when ``is_global=True`` or an
                ``everyone_level`` differs from its own). ``media_fields`` defaults
                to ``["filepath"]``.
                A new dataset is private unless ``is_global=True``: admins and the
                users and groups it is shared with see it (its creator is given an
                edit share). ``is_global=True`` gives every signed-in user view, its
                everyone level; ``set_everyone_level("edit")`` raises it.
                ``everyone_level`` ("view", "tag" or "edit") sets that level when the
                dataset is created: ``Dataset(name, is_global=True,
                everyone_level="edit")`` makes it global at edit in one call. Given
                without ``is_global=True``, the dataset stays private and holds that
                level for when it is made global.

        Raises:
            ValueError: an everyone_level other than "view", "tag" or "edit", before any request.

        To load strictly by numeric id, use ``Dataset.from_id(id)``.
        """
        _check_everyone_level(everyone_level, "everyone_level")
        self.name = name
        self.client = get_client()
        self._id: Optional[int] = None
        self._info: Optional[dict] = None  # cached dataset row (description, etc.)
        self._array_field_names: List[str] = []  # cached so __getitem__ avoids a network call
        self._samples_query: Optional[SampleQuery] = None
        self._dirty: bool = False  # Track if changes were made that need stats refresh
        self._create_kwargs = {
            "description": description,
            "media_fields": media_fields,
            "storage_config_id": storage_config_id,
            "is_global": is_global,
        }
        if everyone_level is not None:
            self._create_kwargs["everyone_level"] = everyone_level
        self._load_or_create()

    @classmethod
    def from_id(cls, dataset_id: int) -> "Dataset":
        """Load an existing dataset by its numeric id (does not create)."""
        client = get_client()
        data = client.get_dataset_by_id(dataset_id)
        ds = cls.__new__(cls)
        ds.name = data["name"]
        ds.client = client
        ds._id = data["id"]
        ds._info = data
        ds._array_field_names = []
        ds._samples_query = None
        ds._dirty = False
        ds._create_kwargs = {}
        try:
            ds.list_array_fields()
        except Exception:
            pass
        return ds

    @property
    def id(self) -> Optional[int]:
        """The dataset's numeric id."""
        return self._id

    @property
    def description(self) -> Optional[str]:
        """The dataset description (None if unset)."""
        return (self._info or {}).get("description")

    @property
    def media_fields(self) -> Optional[List[str]]:
        """The dataset's media field names."""
        return (self._info or {}).get("media_fields")

    @property
    def created_at(self):
        """When the dataset was created."""
        return (self._info or {}).get("created_at")

    @property
    def map_dims(self) -> Optional[str]:
        """Which layouts a fit of a map stores: "2d", "3d" or "both" (None from a server without the setting)."""
        return (self._info or {}).get("map_dims")

    def __enter__(self):
        """Context manager for automatic stats refresh on exit.

        Example:
            with Dataset("my_dataset") as ds:
                for sample in ds.iter_samples():
                    ds.client.update_sample(ds._id, sample.id, metadata={"reviewed": True})
                # Stats automatically refresh when the block exits
        """
        self._dirty = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._dirty:
            self.refresh_stats()
        return False

    def mark_dirty(self):
        """Mark that changes were made requiring a stats refresh."""
        self._dirty = True

    def _load_or_create(self):
        data = self.client.get_dataset(self.name)
        if data:
            self._id = data['id']
            self._info = data
            print(f"Loaded dataset '{self.name}' (id: {self._id})")
            given = {k: v for k, v in self._create_kwargs.items() if k in ("is_global", "everyone_level") and v}
            if any(data.get(key) != value for key, value in given.items()):
                warnings.warn(
                    f"Dataset '{self.name}' exists: is_global and everyone_level apply only when a dataset is created, "
                    "so it keeps its own. Change them with set_everyone_level.",
                    stacklevel=3,
                )
            # Populate known array fields
            try:
                self.list_array_fields()
            except Exception:
                pass
        else:
            # Create new, passing through any creation kwargs from __init__.
            try:
                data = self.client.create_dataset(self.name, **self._create_kwargs)
                self._id = data['id']
                self._info = data
                print(f"Created dataset '{self.name}' (id: {self._id})")
            except Exception as e:
                raise RuntimeError(f"Failed to create dataset: {e}")

    def create_array_field(self, name: str, *, timeout: float = 3600):
        """Create a list field kept in a column of its own for this dataset.

        Creates a real TEXT[] column with a GIN index on the samples table, or registers one another dataset made.
        Once created, you can set it on samples: sample.my_field = ["val1", "val2"]. A sample never given a list holds
        no value for it: ``sample.my_field`` is None, apart from an empty list ([]).

        When another dataset made the column and this dataset is large, the server makes the field this dataset's in a
        job (its empty lists from before become never set first): this waits for it, up to ``timeout`` seconds.

        Example:
            dataset.create_array_field("inferred_tags")
            sample.inferred_tags = ["ANIMAL:DOG", "VEHICLE:TRUCK"]
        """
        result = self.client.create_array_field(self._id, name, timeout=timeout)
        Sample._known_array_fields.add(name)
        if name not in self._array_field_names:
            self._array_field_names.append(name)
        return result

    def list_array_fields(self) -> list:
        """List all array fields available for this dataset (refreshes the cache)."""
        fields = self.client.list_array_fields(self._id)
        for f in fields:
            Sample._known_array_fields.add(f['name'])
        self._array_field_names = [f['name'] for f in fields]
        return list(self._array_field_names)

    def add_samples(
        self,
        samples: List[Sample],
        on_duplicate: str = 'error',
        *,
        replace_tags: bool = False,
        field_types: Optional[Dict[str, str]] = None,
    ):
        """Add samples and return the response (includes 'ids' of created samples).

        Embeddings AND hashes set on a Sample ride inline in the same request, written
        in the same transaction as the row (see Sample.to_dict). To backfill hashes onto
        skipped/existing samples, use missing()/coverage() + set_hashes/compute_hashes.

        Args:
            samples: List of Sample objects to add.
            on_duplicate: How to handle duplicate filepaths:
                'error' — add new samples and return duplicate conflicts with ids + existing (default)
                'skip'  — silently skip duplicates
                'update' — replace an existing sample's metadata, location, heading and array fields; its
                tags are merged (tags it had stay) unless replace_tags, and the embeddings and hashes given
                replace those of the same name, leaving its others
            replace_tags: With 'update', an existing sample's tags become exactly the ones given, so tags
                added in the app are removed too, and a sample sent with no tags has its tags cleared. Off by
                default.
            field_types: The type of each field named, one of number, string, boolean, datetime, list and
                object, which a field with no type yet in the dataset takes whatever this batch's values are:
                an importer's fields typed alike in every batch. The values are judged by it, so naming number
                stores a CSV column's "4" as 4. A field that has a type keeps it.

        In 'error' mode, a duplicate HTTP 409 is returned as a dictionary, not raised.
        Validation and write failures still raise and roll back the request.
        """
        if replace_tags and on_duplicate != 'update':
            raise ValueError(
                "replace_tags works only with on_duplicate='update': other modes never change an existing sample",
            )
        if not samples:
            return {"ids": []}

        payload = [s.to_dict() for s in samples]
        result = self.client.add_samples(
            self._id,
            payload,
            on_duplicate=on_duplicate,
            replace_tags=replace_tags,
            field_types=field_types,
        )

        sample_ids = result.get("ids", [])
        if sample_ids:
            self._dirty = True
        if replace_tags and not result.get("replace_tags"):
            raise RuntimeError(
                "The server merged the tags of these samples instead of replacing them: it is older than "
                "replace_tags. The rest of the update was written. Upgrade the server, or take the extra tags "
                "off with untag_samples.",
            )
        added = len(sample_ids)
        skipped = result.get("skipped", 0)
        existing = result.get("existing", {})
        if existing:
            print(f"Duplicates: {len(existing)} already exist in '{self.name}'")
        elif skipped:
            print(f"Added {added} samples to '{self.name}' ({skipped} duplicates skipped)")
        else:
            print(f"Added {added} samples to dataset '{self.name}'")
        return result

    def __getitem__(self, filepath: str) -> Sample:
        """Get a sample by filepath: ``dataset[filepath]``.

        Args:
            filepath: The filepath to look up.

        Returns:
            Sample object with id, metadata, tags, etc.

        Raises:
            KeyError: If no sample with that filepath exists.
        """
        result = self.client.lookup_samples(self._id, 'filepath', [filepath])
        if filepath not in result:
            raise KeyError(f"No sample with filepath '{filepath}' in dataset '{self.name}'")

        sample_id = result[filepath]
        # Fetch full sample data
        resp = self.client.query_samples(
            self._id,
            limit=1,
            offset=0,
            filters={"field": "id", "operator": "=", "value": sample_id},
        )
        items = resp.get("items", [])
        if not items:
            raise KeyError(f"Sample {sample_id} not found")

        row = items[0]
        sample = Sample(
            filepath=row.get("filepath", ""),
            tags=row.get("tags", []),
            metadata=row.get("metadata", {}),
        )
        sample.id = row["id"]
        sample._dataset = self
        if row.get("location"):
            sample.location = row["location"]
        heading = row.get("heading")
        if heading is None and isinstance(row.get("location"), dict):
            heading = row["location"].get("heading")  # the samples endpoints nest it in location
        if heading is not None:
            sample.heading = heading
        # Populate array fields (uses the cached names — no extra network call): a list, or None for one never set.
        for af in self._array_field_names:
            if af != 'tags' and af in row:
                sample.array_fields[af] = row[af]
        sample._loaded_unset_arrays = {name for name, value in sample.array_fields.items() if value is None}
        return sample

    def get_or_create(self, filepath: str, **kwargs) -> tuple:
        """Get existing sample by filepath, or create it if not found.

        Args:
            filepath: Sample filepath.
            **kwargs: Passed to Sample() if creating (tags, metadata, location, etc.)

        Returns:
            (sample, created) tuple. created is True if the sample was newly added.
        """
        try:
            sample = self[filepath]
            return sample, False
        except KeyError:
            sample = Sample(filepath=filepath, **kwargs)
            result = self.add_samples([sample])
            existing = result.get("existing", {})
            if existing:
                # Race condition — another process added it between our lookup and insert
                return self[filepath], False
            sample.id = result["ids"][0]
            sample._dataset = self
            return sample, True

    def create_view(
        self,
        name: str,
        view_stages: Optional[list] = None,
        description: Optional[str] = None,
        is_public: bool = False,
        query: Optional[str] = None,
    ) -> dict:
        """Create a saved view on this dataset, from stages or from a filter query.

        Args:
            name: View name (must be unique per dataset)
            view_stages: List of ViewStage dicts (same format as FilterContext)
            description: Optional description
            is_public: Whether every user can see it. Default False (2.0): only you, and those you share it
                with, as client.create_view() and the app's Save View already did. A dataset's default
                view must be public.
            query: The filter as text instead of view_stages (docs/FILTER_QUERY.md): each top-level
                AND part becomes one stage, one chip in the app's filter bar.

        Returns:
            dict: Created view object with id, slug, etc.

        Example:
            dataset.create_view("Serials", query="serial in (103000752 103001025) AND split = train")
            dataset.create_view("My Selection", view_stages=[{
                "type": "selection",
                "description": "500 Selected",
                "filter": {"field": "id", "operator": "in", "value": [1, 2, 3]},
            }])
        """
        if (view_stages is None) == (query is None):
            raise ValueError("create_view takes view_stages or query, not both or neither")
        if query is not None:
            parsed = self.client.parse_filter_query(self._id, query)
            view_stages = [
                {"type": "filter", "description": _stage_label(part), "filter": node}
                for node, part in zip(parsed["filters"], parsed["parts"])
            ]
        return self.client.create_view(
            self._id,
            name,
            content={"viewStages": view_stages},
            description=description,
            is_public=is_public,
        )

    def view(self):
        """Print the web UI URL for this dataset.

        Derived from the client's base_url (minus the trailing /api) rather than hard-coded —
        it used to print port 5173, a Vite dev port this app has never served, so the SDK's only
        "open the UI" helper always handed out a URL that failed to connect.
        """
        base = re.sub(r"/api/?$", "", self.client.base_url)
        # The API and the UI are the same origin behind nginx; in local dev the UI is on :3000.
        if re.search(r":8000$", base):
            base = base[: -len(":8000")] + ":3000"
        print(f"View your dataset at: {base}/datasets/{self._id}")

    # =========================================================================
    # DATASET METADATA & FIELD MANAGEMENT
    # =========================================================================

    def delete(self, *, wait=True, timeout=1800):
        """Delete this dataset (needs manage), or return its Job with wait=False."""
        return self.client.delete_dataset(self._id, wait=wait, timeout=timeout)

    def resume_deletion(self, *, wait=True, timeout=1800):
        """Resume a cancelled or failed deletion (needs manage); already removed data stays removed."""
        return self.client.resume_dataset_deletion(self._id, wait=wait, timeout=timeout)

    def delete_samples(self, sample_ids, *, wait=True, timeout=1800):
        """Delete IDs or a captured view in resumable chunks (needs edit). Deleting an image deletes its object
        samples: the result's ``objects_deleted`` counts those the target didn't include, ``deleted_count`` the
        samples it did."""
        target = sample_ids._bulk_target() if hasattr(sample_ids, '_bulk_target') else {'sample_ids': sample_ids}
        return self.client.bulk_delete_samples(self._id, wait=wait, timeout=timeout, **target)

    def delete_embeddings(self, field, sample_ids, *, wait=True, timeout=1800):
        """Delete the vectors of embedding field ``field`` for ``sample_ids`` in resumable chunks (needs edit).
        Samples and their metadata are untouched; the cleared samples are listed by
        ``missing('embedding', field=field)`` and vectors of the same dimension can be uploaded again.

        ``sample_ids``: a list of ids (sent in requests of 50,000) or a view. Use ``delete_embedding_field``
        for every sample. With wait=True returns ``{'deleted': n}``; with wait=False the Job (one request's
        worth of ids at most).
        """
        if sample_ids is None:
            raise TypeError(
                'delete_embeddings needs sample_ids (a list or a view); '
                'use delete_embedding_field to delete the whole field',
            )
        if hasattr(sample_ids, '_bulk_target'):
            if sample_ids._dataset.id != self._id:
                raise ValueError(
                    f'The view belongs to dataset {sample_ids._dataset.id}, not to this dataset ({self._id})',
                )
            return sample_ids.delete_embeddings(field, wait=wait, timeout=timeout)
        return self.client.delete_embeddings(self._id, field, sample_ids, wait=wait, timeout=timeout)

    def delete_embedding_field(self, field, *, wait=True, timeout=1800):
        """Delete the vectors of embedding field ``field`` for every sample of the dataset (needs edit).
        Only the vectors go: map state, the field's model record and ANN index stay. Returns ``{'deleted': n}``,
        or the Job with wait=False."""
        return self.client.delete_embeddings(self._id, field, filters={}, wait=wait, timeout=timeout)

    def unlinked_objects(self) -> dict:
        """The object samples with no image, by kind, as 0029 counts them::

            {'total': 3, 'kinds': {'image_gone': 2, 'other_dataset': 0, 'object': 0, 'not_a_sample_id': 1,
             'no_parent_id': 0}, 'linkable': 0, 'linked': 0, 'mirror': False, 'filter': {...}}

        For a user who may edit the dataset, objects whose image is there but not linked yet are linked first
        (``linked``); for anyone else they are ``linkable``. See unlinked_objects_view() to look at them.
        """
        return self.client.find_unlinked_objects(self._id)

    def unlinked_objects_view(self, kinds: Optional[List[str]] = None) -> DatasetView:
        """A view of the object samples with no image, of these kinds (all of them by default): 'image_gone',
        'other_dataset', 'object', 'not_a_sample_id', 'no_parent_id'."""
        leaf = {'field': 'parent_id', 'operator': 'unlinked_object', 'value': list(kinds or [])}
        return DatasetView(self, {'logic': 'AND', 'filters': [leaf]})

    def delete_unlinked_objects(self, kinds=('image_gone',), *, wait=True, timeout=1800):
        """Delete the object samples with no image of these kinds (needs edit), by default only those whose image
        is gone, as a bulk delete job: the result's ``deleted_count`` says how many. Objects whose image is there are
        linked first, never deleted. Refused on a mirror: its objects change only through its sync. With none to
        delete there is no job, and the answer says ``deleted_count: 0``."""
        return self.client.delete_unlinked_objects(self._id, kinds, wait=wait, timeout=timeout)

    def delete_sample(self, sample_id: int) -> dict:
        """Delete a sample from this dataset. Deleting an image deletes its object samples: the answer's
        ``objects_deleted`` says how many."""
        return self.client.delete_sample(self._id, sample_id)

    def get_schema(self, filters=None) -> list:
        """Get the field schema for this dataset.

        Returns list of field dicts with name, type, min/max, values, etc., and what each field means:
        ``description``, ``unit``, ``description_source`` (``"set"`` when someone wrote it, ``"default"`` for the
        server's own description of a field every dataset has, such as ``created_at``, None when there is none) and
        ``values_private``.
        """
        return self.client.get_schema(self._id, filters=filters)

    def set_field_type(self, field_name: str, field_type: str, *, wait: bool = True, timeout: float = 3600) -> dict:
        """Change a metadata field's type, converting what converts (docs/SDK.md, "A value must fit its field's
        type"): a stored text written as a plain decimal number becomes a number, "true" and "false" become yes/no.
        A stored value that neither fits the new type nor converts to it refuses the change (422,
        ``type_change_refused``, with how many and one sample) and nothing changes; to unknown, any stored value does.

        Choose unknown, boolean, number, string, datetime, list, or object.
        Demote indexed fields first. Existing statistics are invalidated and refresh separately.
        Refused (409) while a bulk job on the dataset is unfinished, a stopped one too: its values
        were judged by the type the field had when it was asked for. A change with many values to convert runs in a
        server job, which this waits for (``wait=False`` returns the Job): until it ends, a write of the field is
        held back (a 409 the SDK retries) and writes of other fields go on.
        """
        options = {} if wait and timeout == 3600 else {'wait': wait, 'timeout': timeout}
        result = self.client.set_field_type(self._id, field_name, field_type, **options)
        self._dirty = True
        return result

    def set_field_description(self, field: str, description: Optional[str] = None, unit: Optional[str] = None) -> dict:
        """Say what a field means: a description (at most 1,000 characters) and a unit (at most 40), shown in the app
        and returned with the schema. Needs edit access to the dataset.

        Only the arguments given are changed; pass ``""`` to clear one (a field every dataset has, such as
        ``created_at``, gets the server's own description back). Returns the field's ``description``, ``unit``,
        ``values_private`` and ``description_source``. On a mirror, the primary's fields are described on the
        primary."""
        return self.client.set_field_description(self._id, field, description=description, unit=unit)

    def set_field_classes(self, field_name: str, names, colors=None) -> dict:
        """Name a mask or class-probability field's classes, and optionally colour them.

        ``names`` is a list (class index i is ``names[i]``) or a ``{index: name}`` dict; ``colors`` is a list or dict
        of ``"#rrggbb"`` by index. Other fields' entries and this field's other settings are kept (needs edit)."""

        def by_index(values):
            items = enumerate(values) if isinstance(values, (list, tuple)) else values.items()
            return {str(int(index)): value for index, value in items}

        config = self.client.get_dataset_by_id(self._id).get("segmentation_config") or {}
        config.setdefault("mask_targets", {})[field_name] = by_index(names)
        if colors is not None:
            fields = config.setdefault("color_scheme", {}).setdefault("fields", {})
            fields[field_name] = {
                **fields.get(field_name, {}),
                "colorByAttribute": "label",
                "idColors": by_index(colors),
            }
        return self.client.update_dataset(self._id, segmentation_config=config)

    def set_default_rule(self, field_name: str, rule: Optional[dict]) -> dict:
        """A class-probability field's default rule (:func:`fridge.argmax_rule`, :func:`fridge.threshold_rule`, or the
        dict form), which the app opens it with and the grid draws. None removes it (argmax)."""
        return self.client.set_class_rule(self._id, field_name, rule)

    def promote_field(self, field_name: str, *, wait=True, timeout=3600):
        """Promote a field for indexed filtering (the index builds in a server job;
        ``wait=False`` returns its Job)."""
        return self.client.promote_field(self._id, field_name, wait=wait, timeout=timeout)

    def demote_field(self, field_name: str, *, wait=True, timeout=3600):
        """Demote a field (its index is removed online in a server job; ``wait=False`` returns its Job)."""
        return self.client.demote_field(self._id, field_name, wait=wait, timeout=timeout)

    def rename_field(self, field_name: str, new_name: str, *, wait=True, timeout=1800):
        """Rename a metadata field across every sample in the dataset."""
        result = self.client.rename_field(self._id, field_name, new_name, wait=wait, timeout=timeout)
        self._dirty = True
        return result

    def clone_field(self, field_name: str, new_name: str, *, wait=True, timeout=1800):
        """Copy a metadata field's values into a new field on every sample."""
        result = self.client.clone_field(self._id, field_name, new_name, wait=wait, timeout=timeout)
        self._dirty = True
        return result

    def clear_field(self, field_name: str, *, wait=True, timeout=1800):
        """Remove a metadata field from every sample in the dataset."""
        result = self.client.clear_field(self._id, field_name, wait=wait, timeout=timeout)
        self._dirty = True
        return result

    def merge_samples(self, source, key_field: str = "filepath", fields=None, skip_existing: bool = False) -> int:
        """Merge metadata (incl. typed labels) from ``source`` into existing samples.

        Args:
            source: iterable of Sample objects whose metadata should be merged in.
            key_field: how to match a source sample to an existing one —
                "filepath" or any metadata key (e.g. "source_id").
            fields: optional list of metadata keys to merge (default: all).
            skip_existing: if True, don't overwrite keys already present on the
                target (default False = source wins).

        Returns the number of samples updated.
        """
        src = {}
        for s in source:
            key = s.filepath if key_field == "filepath" else s.metadata.get(key_field)
            if key is None:
                continue
            md = dict(s.metadata)
            if fields is not None:
                md = {k: v for k, v in md.items() if k in fields}
            if md:
                src[key] = md
        if not src:
            return 0

        key_to_id = self.client.lookup_samples(self._id, key_field, list(src.keys()))
        updates = {sid: src[key] for key, sid in key_to_id.items() if key in src}

        if skip_existing and updates:
            existing = self.client.query_samples(
                self._id,
                limit=len(updates),
                filters={"field": "id", "operator": "in", "value": list(updates.keys())},
            )
            existing_md = {it["id"]: (it.get("metadata") or {}) for it in existing.get("items", [])}
            for sid in list(updates.keys()):
                updates[sid] = {k: v for k, v in updates[sid].items() if k not in existing_md.get(sid, {})}
                if not updates[sid]:
                    del updates[sid]

        n = self.set_values_per_sample_multi(updates) if updates else 0
        print(f"merge_samples: merged into {n} samples")
        return n

    def add_samples_from(
        self,
        source,
        *,
        embedding_fields=None,
        hash_fields=None,
        batch_size: int = 500,
        path_prefixes: Optional[Dict[str, str]] = None,
    ) -> dict:
        """Copy samples from ``source`` into this dataset, adding the ones that aren't here.

        Unlike ``merge_samples`` (which only merges metadata into samples that already exist), this
        inserts missing samples with everything they carry: metadata, tags, location, heading, array
        fields, embeddings and hashes. A sample is matched by ``filepath``; one that already exists in
        this dataset is left exactly as it is (nothing is overwritten, merged or re-embedded).

        Runs client-side in a stream: it pages the source in ``batch_size`` samples, fetches only those
        samples' vectors and hashes, and writes each batch before reading the next, so memory stays
        bounded however large the source is. Interrupted? Run it again; samples already copied are
        skipped.

        A sample's path can't be changed once it is added, so this is also how samples get new paths
        when their media has moved: ``path_prefixes`` replaces the start of each copy's path (see
        docs/SDK.md, "Paths, and when media moves").

        Objects (``media_type`` ``object``) stay with their images: the images are copied first, and each
        object's ``metadata.parent_id`` becomes the id, here, of the sample at its image's path (after
        ``path_prefixes``), or null when this dataset has no image there. Another sample's ``parent_id``, and
        one that isn't a sample id, are copied as they are.

        Args:
            source: a Dataset (copy everything), a DatasetView (copy just that selection), or a
                version's view (``dataset.version(...)``, copy the samples as the version holds them). The
                source may live on a different Freedom Ridge instance.
            embedding_fields: embedding fields to copy (default: every stored field, patch embeddings
                included; ``[]`` for none).
            hash_fields: hash fields to copy (default: all; ``[]`` for none).
            batch_size: samples per request.
            path_prefixes: ``{old: new}``: the copies get new paths. A path that starts with ``old`` at a
                folder boundary (it is ``old``, or ``old`` then ``/``) has that start replaced by ``new``;
                the rest of the path is kept exactly. The longest ``old`` that fits wins; a trailing ``/``
                makes no difference; a path no ``old`` fits is copied unchanged. ``new`` may be a local
                folder, a path relative to the server's data root (``""`` is the data root itself) or a
                cloud location such as ``s3://bucket/prefix``. The same replacement is made in every text
                value of the copy's metadata, at any depth (its other media paths). A sample is matched in
                this dataset by its new path, so a rerun skips what it already copied. Before anything is
                written, the copy is refused when the rule would give two samples of the source the same
                path. ``{}`` is no rule.

        Returns:
            dict: ``{"seen": n, "added": n, "skipped": n}`` (``skipped`` = already in this dataset), and
            with ``path_prefixes``, ``"rewritten"``: how many of the samples added got a new ``filepath``.
            When the view holds objects, ``"objects_without_image"``: how many objects were added with
            ``parent_id`` null (0 when every object found its image).

        Raises:
            ValueError: a bad ``path_prefixes`` (not a dict, an empty ``old``, an ``old`` or ``new`` that
                isn't text, the same path twice), or a rule that would give two samples the same path.
            TypeError: a source of another kind, before anything is read.

        Example:
            target.add_samples_from(source.filter(split="eval"))
            # select by a metadata key:
            target.add_samples_from(source.filter(source_id__in=source_ids))
            # the media moved from a USB drive to /data/photos:
            moved = Dataset("photos (moved)")
            moved.add_samples_from(Dataset("photos"), path_prefixes={"/media/usb/photos": "/data/photos"})
        """
        rule = PathRule.parse(path_prefixes)
        view = source.all() if isinstance(source, Dataset) else source
        refuse_unknown(view)
        src = view._dataset
        if src.client.base_url == self.client.base_url and src.id == self._id:
            raise ValueError("source and target are the same dataset")
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        stored_embeddings = [f['field_name'] for f in src.client.get_embedding_field_inventory(src.id)]
        embeddings = stored_embeddings if embedding_fields is None else list(embedding_fields)
        stored_hashes = src.client.get_hash_fields(src.id)
        hashes = stored_hashes if hash_fields is None else list(hash_fields)
        for kind, wanted, stored in (("embedding", embeddings, stored_embeddings), ("hash", hashes, stored_hashes)):
            missing = sorted(set(wanted) - set(stored))
            if missing:
                raise ValueError(f"source dataset '{src.name}' has no {kind} field(s) {missing}")
        # A source filters would change (cut, a similarity result, a cut version's view) is listed once: its ids, paths
        # and media types serve the collision check, the passes and its objects' images (copy_objects.py).
        listed = listing(view, batch_size)
        if rule is not None:
            check_collisions(rule, view, batch_size, None if listed is None else [path for _, path, _ in listed])

        # Listing the source's array fields also registers them, so iterating it returns their values.
        array_names = [name for name in src.list_array_fields() if name != 'tags']
        if array_names:
            existing = set(self.list_array_fields())
            for name in array_names:
                if name not in existing:
                    self.create_array_field(name)

        # The source's field types, read once: each batch names its fields' (field_types), so the copy's fields have
        # the source's types whatever order and batches the samples are written in (images first, below).
        types = source_field_types(view)
        # Every image before any object, so each object finds the copy of its image (copy_objects.py).
        has_objects, passes = copy_passes(view, listed, batch_size)
        images_of = image_paths(view, listed)
        seen = added = skipped = rewritten = without_image = 0
        for samples in passes:
            while batch := list(islice(samples, batch_size)):
                ids = [sample.id for sample in batch]
                vectors = src.client.get_vectors_by_ids(src.id, ids, embeddings) if embeddings else {}
                hash_values = src.client.get_hashes_by_ids(src.id, ids, hashes) if hashes else {}
                objects = [sample for sample in batch if sample.media_type == OBJECT]
                parents = parents_in_target(images_of, self, rule, objects) if objects else {}
                # Written apart by (new path, object without its image), so the server's ids count the added ones.
                groups: Dict[Tuple[bool, bool], List[Dict[str, Any]]] = {}
                for sample in batch:
                    row = sample.to_dict()
                    # The source's list fields only (a version's rows carry every list column of the server), each a
                    # list or, when never set, left out: never set here too (to_dict).
                    lists = {
                        name: value for name, value in (row.get("array_fields") or {}).items() if name in array_names
                    }
                    row.pop("array_fields", None)
                    if lists:
                        row["array_fields"] = lists
                    row["embeddings"] = vectors.get(sample.id)
                    row["hashes"] = hash_values.get(sample.id)
                    moved = orphan = False
                    if rule is not None:
                        row["filepath"] = rule.apply(sample.filepath)
                        row["metadata"] = rule.apply_metadata(row["metadata"])
                        moved = row["filepath"] != sample.filepath
                    if sample.media_type == OBJECT:
                        parent = parent_sample_id(sample.metadata.get("parent_id"))
                        if parent is not None:
                            # The target's id of its image, or null: never the source's id.
                            row["metadata"]["parent_id"] = parents.get(parent)
                        elif "parent_id" in sample.metadata:
                            row["metadata"]["parent_id"] = _jsonable(sample.metadata["parent_id"])  # as it is
                        orphan = parent not in parents
                    groups.setdefault((moved, orphan), []).append(row)
                seen += len(batch)
                if rule is not None:
                    paths = [row["filepath"] for group in groups.values() for row in group]
                    if len(set(paths)) != len(paths):
                        # Checked before the copy started: only a sample added to the source since can do this.
                        raise ValueError(
                            "path_prefixes gives two samples of this batch the same path: the source changed during "
                            f"the copy. {added} samples were added before it stopped; run it again to check it whole.",
                        )
                for (moved, orphan), group in groups.items():
                    result = self.client.add_samples(
                        self._id,
                        group,
                        on_duplicate='skip',
                        field_types=batch_field_types(types, group),
                    )
                    count = len(result.get("ids", []))
                    added += count
                    skipped += result.get("skipped", 0)
                    rewritten += count if moved else 0
                    without_image += count if orphan else 0
        if added:
            self._dirty = True
        note = f", {rewritten} of them with a new path" if rule is not None else ""
        note += f", {without_image} objects without their image here" if has_objects else ""
        print(f"add_samples_from: {added} added{note}, {skipped} already present ({seen} read from '{src.name}')")
        answer = {"seen": seen, "added": added, "skipped": skipped}
        if rule is not None:
            answer["rewritten"] = rewritten
        if has_objects:
            answer["objects_without_image"] = without_image
        return answer

    def list_views(self) -> list:
        """List all saved views for this dataset."""
        return self.client.list_views(self._id)

    def load_view(self, name: str) -> DatasetView:
        """Load a saved view as a DatasetView: the samples the app shows for it.

        The view is the AND of the saved stages' filters, exactly as the app combines them, so the
        result supports the usual operations (``len``, ``filter``, iteration, ``tag_samples``,
        aggregations, ...). It is the saved *definition*, so it follows the dataset as samples change.

        Raises:
            ValueError: no saved view has that name, or the view has a stage that can't be reproduced
                faithfully (see ``fridge.core.view.filters_from_view_stages``).

        Example:
            subset = dataset.load_view("evaluation subset")
            print(len(subset))
            for sample in subset.filter(dataset.samples.split == "val"):
                ...
        """
        views = self.list_views()
        matches = [v for v in views if v.get("name") == name]
        if not matches:
            known = sorted(str(v.get("name")) for v in views)
            raise ValueError(f"No saved view named {name!r} on dataset {self.name!r}; saved views: {known}")
        return DatasetView(self, filters_from_view_content(name, matches[0].get("content")))

    def delete_view(self, view_id: int) -> dict:
        """Delete a saved view by ID."""
        return self.client.delete_view(view_id)

    def revert(
        self,
        version_name: Optional[str] = None,
        version_id: Optional[int] = None,
        restore_deleted: bool = False,
        exact_membership: bool = False,
        restore_settings: bool = False,
    ) -> dict:
        """Revert dataset to a specific version. Needs edit.

        The public saved views the version recorded come back too, with their
        filters: a view deleted since is made again, one changed since is given
        its recorded filters. Private views are never touched.

        Args:
            version_name: Version name (e.g., "v1.0")
            version_id: Or version ID directly
            restore_deleted: Also re-create samples deleted since the version,
                from their snapshot (original id, filepath, metadata, tags,
                location, heading, array fields). Embeddings/hashes are NOT
                restored — backfill via missing()/coverage().
            exact_membership: Restore deleted samples and remove samples added
                since the version, and remove the public saved views added since.
                Defaults to False. An image added since goes with its object samples
                (added since too): ``samples_removed`` in the result counts them all.
            restore_settings: Also put the dataset's settings back as the version
                recorded them: its description, media fields, segmentation
                classes and colours, and the view it opens on (not its name).
                Defaults to False: they stay as they are.

        Raises:
            ValueError: restore_settings was asked of a server that doesn't do it
                (the revert itself was done; upgrade the server to restore them).
        """
        if version_id is None:
            versions = self.list_versions()
            match = [v for v in versions if v['name'] == version_name]
            if not match:
                raise ValueError(f"Version '{version_name}' not found")
            version_id = match[0]['id']
        result = self.client.revert_version(
            self._id,
            version_id,
            restore_deleted=restore_deleted,
            exact_membership=exact_membership,
            restore_settings=restore_settings,
        )
        self._dirty = True
        if restore_settings and not result.get('settings_restored'):
            raise ValueError(
                "The dataset was reverted, but its settings were not restored: this server doesn't restore them. "
                "Upgrade the server and revert again with restore_settings=True.",
            )
        return result

    def get_embedding_fields(self) -> list:
        """List available embedding field names (e.g., ['clip', 'dinov2'])."""
        return self.client.get_embedding_fields(self._id)

    def get_hash_fields(self) -> list:
        """List available hash field names (e.g., ['dhash_8', 'phash_8'])."""
        return self.client.get_hash_fields(self._id)

    def get_hash_stats(self, filters=None) -> dict:
        """Get hash coverage and duplicate statistics."""
        return self.client.get_hash_stats(self._id, filters=filters)

    # =========================================================================
    # QUERY API - Three ways to filter/query your data
    # =========================================================================

    @property
    def samples(self) -> SampleQuery:
        """
        Access samples via attribute-based querying.

        Example:
            s = dataset.samples
            view = s[(s.brightness > 0.5) & (s.scene == "highway")]
            view = s[(s.weather == "rainy") | (s.weather == "foggy")]
            view = s[~(s.tags.contains("invalid"))]  # NOT

        Returns:
            SampleQuery: A query builder for constructing filters
        """
        if self._samples_query is None:
            self._samples_query = SampleQuery(self)
        return self._samples_query

    def query(self, query_string: str) -> DatasetView:
        """
        Filter samples with the filter query language (docs/FILTER_QUERY.md), the same text the app's
        filter bar and saved views take. The server checks every field, operator and value against this
        dataset, and raises ValueError with the line, the column and a suggestion when one doesn't fit.

        Example:
            view = dataset.query("brightness > 0.5 AND scene = 'highway'")
            view = dataset.query("serial in (103000752 103001025 103004080) AND split = train")
            view = dataset.query("brightness BETWEEN 0.3 AND 0.8")
            view = dataset.query("NOT (scene = city OR weather is null)")

        Operators: = != > >= < <=, in (...) and not in (...) with commas or spaces between values,
        contains, between ... and ..., exists, not exists, is null, is not null, is empty, is not empty,
        with AND, OR, NOT and brackets. AND binds tighter than OR. ``is null`` finds no value (never set);
        ``is empty`` a list that holds nothing, such as ``detections is empty``.

        Args:
            query_string: the filter, as text

        Returns:
            DatasetView: A filtered view of the dataset
        """
        parsed = self.client.parse_filter_query(self._id, query_string)
        return DatasetView(self, parsed["filter"] if parsed["filters"] else None)

    def filter(self, *conditions: Condition, **kwargs) -> DatasetView:
        """
        Filter samples using Django-style keyword arguments.

        Example:
            view = dataset.filter(scene="highway")
            view = dataset.filter(brightness__gt=0.5, brightness__lt=0.9)
            view = dataset.filter(scene__in=["highway", "city"])
            view = dataset.filter(tags__contains="validated")

        Supported operators (via double underscore):
            - field=value      → equals
            - field__gt=5      → greater than
            - field__gte=5     → greater than or equal
            - field__lt=5      → less than
            - field__lte=5     → less than or equal
            - field__ne=5      → not equal
            - field__in=[...]  → in list
            - field__nin=[...] / field__not_in=[...] → not in list
            - field__contains="x" → contains substring
            - field__exists=True   → the metadata key is present (False → absent)
            - field__is_null=True  → no value: missing or null (False → has a value; an empty list is one)
            - field__is_empty=True → the value is an empty list (False → a value that isn't one)

        An unrecognised suffix raises ValueError. It used to fall back to equality, so
        ``filter(brightness__between=[0.3, 0.8])`` quietly became ``brightness = '[0.3, 0.8]'``
        and returned an empty view — a typo produced a plausible wrong answer instead of an error.
        A field whose NAME contains ``__`` is still reachable: pass it as a ``Condition``
        (``F("odd__name") == 1``) or via ``query()``.

        Args:
            *conditions: Optional Condition objects to apply
            **kwargs: Field conditions as keyword arguments

        Returns:
            DatasetView: A filtered view of the dataset

        Raises:
            ValueError: if a ``__`` suffix is not a supported operator.
        """
        view = DatasetView(self)
        all_conditions = []

        # Add any Condition objects passed directly
        for cond in conditions:
            if not isinstance(cond, Condition):
                # Skipping it made `ds.filter(s.reviewed)` or a dict no filter at all: the whole dataset.
                raise TypeError(
                    f"filter() takes conditions such as s.brightness > 0.5, got {cond!r}. "
                    "Pass a comparison, keyword arguments (brightness__gt=0.5), or filter-language text to query().",
                )
            all_conditions.append(cond.to_dict())

        # Parse kwargs into conditions
        for key, value in kwargs.items():
            if "__" in key:
                field, op = key.rsplit("__", 1)
                if op not in _FILTER_OPS:
                    # NEVER fall back to equality. `brightness__between=[0.3, 0.8]` used to become
                    # `brightness = '[0.3, 0.8]'` -> 0 rows, and `scene__nin=[...]` (a natural
                    # guess) became `scene = [...]` -> 0 rows. The caller saw a plausible empty
                    # result and no error, which is worse than a crash.
                    raise ValueError(
                        f"unknown filter operator {op!r} in {key!r}; supported: "
                        f"{sorted(_FILTER_OPS)}. If {field + '__' + op!r} is a real field name, "
                        f"use a Condition (F({key!r}) == value) or query() instead.",
                    )
                operator = _FILTER_OPS[op]
                # exists/is_null/is_empty are unary on the wire; the kwarg's bool picks the polarity so
                # `reviewed__exists=False` means "the key is absent" rather than "== False".
                if op in _FILTER_UNARY_OPS:
                    if not isinstance(value, bool):
                        raise ValueError(f"{key!r} takes True or False, got {value!r}")
                    when_true, when_false = _FILTER_UNARY_OPS[op]
                    operator = when_true if value else when_false
                    value = None
            else:
                field = key
                operator = "="

            all_conditions.append({"field": field, "operator": operator, "value": _jsonable(value)})

        if all_conditions:
            if len(all_conditions) == 1:
                view._filters = all_conditions[0]
            else:
                view._filters = {"logic": "AND", "filters": all_conditions}

        return view

    def count(self) -> int:
        """Number of samples in the dataset (counted in the database)."""
        return self.all().count()

    def __len__(self) -> int:
        return self.count()

    def __bool__(self) -> bool:
        # A dataset is always true, as before __len__: `if dataset:` asks no count and an empty one isn't false.
        return True

    def all(self) -> DatasetView:
        """
        Get a view of all samples (no filters).

        Example:
            for sample in dataset.all():
                print(sample.filepath)

        Returns:
            DatasetView: An unfiltered view of the dataset
        """
        return DatasetView(self)

    # =========================================================================
    # ACCESS CONTROL API
    # =========================================================================

    def grant_access(
        self,
        user_id: Optional[int] = None,
        *,
        group: Optional[str] = None,
        level: Optional[str] = None,
    ) -> dict:
        """Share this dataset with a user or a group at a level (needs manage). Levels: "view", "tag", "edit",
        "manage", each including the ones before it (docs/AUTHENTICATION.md).

        Args:
            user_id: The user's id; or
            group: The group's name (an administrator creates groups, under Settings → User Management).
            level: Without it, a new share is edit and an existing share keeps its level, as a grant did before
                levels. Granting again with a level sets that level.

        Returns the share: ``dataset_id``, ``user_id`` (or ``group_id`` and ``group``) and ``level``.

        Raises:
            ValueError: neither or both of user_id and group, or an unknown level; nothing is sent.
            RuntimeError: a level other than edit, on a server older than access levels (it would ignore it); the
                dataset is read first, and nothing is changed.

        Example:
            dataset.grant_access(group="team-2", level="view")
            dataset.grant_access(17, level="tag")
        """
        return self.client.grant_dataset_access(self._id, user_id, group=group, level=level)

    def revoke_access(self, user_id: Optional[int] = None, *, group: Optional[str] = None) -> None:
        """Remove a user's or a group's (by name) share of this dataset (needs manage). No-op if there is none.

        A user may still reach the dataset through a group's share or, for a global dataset, its everyone level.
        """
        return self.client.revoke_dataset_access(self._id, user_id, group=group)

    def list_access(self) -> dict:
        """Who this dataset is shared with, and at what level (needs manage)::

            {"is_global": False, "everyone_level": "view",
             "grants": [{"user_id": 17, "username": "ada", "email": None, "role": "power_user", "level": "tag",
                         "granted_by_user_id": 1, "granted_by_username": "admin", "created_at": ...}],
             "group_grants": [{"group_id": 3, "name": "team-2", "level": "view",
                               "granted_by_user_id": 1, "granted_by_username": "admin", "created_at": ...}]}

        ``everyone_level`` is what the dataset gives every signed-in user while ``is_global``. ``email`` is filled
        in for an administrator only.
        """
        return self.client.list_dataset_access(self._id)

    def set_everyone_level(self, level: Optional[str]) -> None:
        """Make this dataset global, giving every signed-in user ``level`` ("view", "tag" or "edit"), or private
        with None (needs manage). Shares are kept either way; a user gets the highest of their own share, their
        groups' shares and the everyone level.

        ``Dataset(name, is_global=True)`` creates a dataset that is global at view; ``set_everyone_level("edit")``
        lets every power user edit it, as a global dataset did before levels.

        Raises:
            ValueError: any other level; nothing is sent.
            RuntimeError: "view" or "tag", on a server older than access levels (it would ignore the level); the
                dataset is read first, and nothing is changed.
        """
        return self.client.set_dataset_everyone_level(self._id, level)

    @property
    def access_level(self) -> Optional[str]:
        """Your level in this dataset as the server reports it: "view", "tag", "edit" or "manage". Asked of the
        server each time, so a share changed since the dataset was loaded counts. An administrator has manage in
        every dataset; a guest has view at most."""
        return self.client.get_dataset_by_id(self._id).get("access_level")

    # =========================================================================
    # VERSIONING API
    # =========================================================================

    def create_version(
        self,
        name: str,
        description: Optional[str] = None,
        include_metadata: bool = True,
        created_at: Optional[datetime] = None,
        created_by: Optional[str] = None,
    ) -> dict:
        """Create a named snapshot of the current dataset state.

        Args:
            name: Version name (e.g., "v1.0")
            description: Optional description
            include_metadata: If True, stores full metadata per sample,
                dataset settings and the public saved views, for historical
                browsing and checkout.
                If False, stores hashes and array fields for limited
                comparisons; historical checkout and restore are unavailable.
            created_at: When the version dates from, for history brought in from
                another system: a datetime with a timezone, not in the future.
                The version is listed, and is the latest or not, by this date.
                Default: now.
            created_by: Who made the version, for history brought in from another
                system: its author there. Default: you; or, with created_at, no
                one: the version's maker is then recorded as unknown. A version
                given a created_at or a created_by also records you as who
                brought it in (``imported_by``).

        Raises:
            ValueError: created_at has no timezone; or the server didn't record
                created_at or created_by as given (a server from before versions
                took them creates the version dated now and without its maker:
                delete that version and upgrade the server).

        Example:
            dataset.create_version("v1.0", "Initial import")
            dataset.create_version("v2.0", include_metadata=False)  # lightweight
            dataset.create_version(
                "v0.9",
                created_at=datetime(2024, 9, 7, 16, 21, tzinfo=timezone.utc),
                created_by="ada",
            )
        """
        if created_at is not None and created_at.tzinfo is None:
            raise ValueError("created_at needs a timezone, e.g. datetime(2024, 9, 7, tzinfo=timezone.utc)")
        given: Dict[str, str] = {}
        if created_at is not None:
            given['created_at'] = created_at.isoformat()
        if created_by is not None:
            given['created_by'] = created_by
        result = self.client.create_version(self._id, name, description, include_metadata, **given)
        ignored = []
        if created_at is not None and datetime.fromisoformat(result['created_at']) != created_at:
            ignored.append('created_at')
        if created_by is not None and result.get('created_by') != created_by.strip():
            ignored.append('created_by')
        if ignored:
            raise ValueError(
                f"Version '{name}' was created, but without the {' and '.join(ignored)} given: this server "
                "doesn't take them. Delete the version and upgrade the server.",
            )
        # An older server, and a hash-only version, record no saved views.
        views = result.get('saved_view_count')
        recorded = f"{result['sample_count']:,} samples" + ("" if views is None else f", {views} saved views")
        print(f"Created version '{name}' ({recorded})")
        return result

    def list_versions(self) -> list:
        """List all versions, newest first."""
        return self.client.list_versions(self._id)

    def version_status(self) -> dict:
        """Current version status: latest version + whether there are uncommitted changes.

        Returns a dict with ``has_changes`` and (if any version exists) the
        current/latest version info.
        """
        return self.client.get_version_status(self._id)

    def diff(self, version_name: Optional[str] = None, version_id: Optional[int] = None) -> dict:
        """Compare a version against the current dataset state.

        Args:
            version_name: Version name to compare (e.g., "v1.0")
            version_id: Or version ID directly

        Returns:
            Dict with added, removed, modified, unchanged counts

        Example:
            diff = dataset.diff("v1.0")
            print(f"{diff['added']} added, {diff['modified']} modified")
        """
        if version_id is None:
            versions = self.list_versions()
            match = [v for v in versions if v['name'] == version_name]
            if not match:
                raise ValueError(f"Version '{version_name}' not found")
            version_id = match[0]['id']

        return self.client.get_current_diff(self._id, version_id)

    def version(self, version_name: Optional[str] = None, version_id: Optional[int] = None) -> VersionView:
        """A read-only, queryable view of a version (snapshot): count, distinct, filter, iterate.

        Queries run server-side against the version's stored data, like a DatasetView on the live
        dataset. With no argument, the newest version.

        Args:
            version_name: Version name (e.g., "v1.8")
            version_id: Or version ID directly

        Example:
            v = dataset.version("v1.8")
            v.count_values("split")
            v.filter(F("split").is_in(["train", "val"])).select_fields(["source_id"]).distinct("source_id")
        """
        versions = self.list_versions()
        if version_id is not None:
            match = [v for v in versions if v['id'] == version_id]
            label = f"id {version_id}"
        elif version_name is not None:
            match = [v for v in versions if v['name'] == version_name]
            label = f"'{version_name}'"
        else:
            match, label = versions[:1], "(newest)"
        if not match:
            raise ValueError(f"Version {label} not found")
        if match[0].get('include_metadata') is False:
            raise ValueError(f"Version '{match[0]['name']}' is hash-only and has no sample data to query")
        return VersionView(self, match[0])

    def checkout(self, version_name: Optional[str] = None, version_id: Optional[int] = None):
        """Iterate over the samples as they were at a specific version.

        Returns samples with their snapshotted metadata, tags, and filepath —
        not the current state. Snapshot samples are read-only; save() is refused.

        Args:
            version_name: Version name (e.g., "v1.0")
            version_id: Or version ID directly

        Yields:
            Sample objects with the versioned metadata

        Example:
            for sample in dataset.checkout("v1.0"):
                print(sample.filepath, sample.metadata.get("reviewed"))
        """
        if version_id is None:
            versions = self.list_versions()
            match = [v for v in versions if v['name'] == version_name]
            if not match:
                raise ValueError(f"Version '{version_name}' not found")
            version_id = match[0]['id']

        after_id = None
        offset = 0
        batch_size = 500

        while True:
            data = self.client.get_version_samples(
                self._id,
                version_id,
                limit=batch_size,
                offset=offset,
                full=True,
                after_id=after_id,
            )
            items = data.get('items', [])

            if not items:
                break
            if after_id is not None and items[0]['id'] <= after_id:
                raise ValueError("Snapshot cursor did not advance; update the backend before checking out this version")

            for item in items:
                yield Sample.from_row({**item, "version_id": version_id}, self)

            if 'snapshot_format' in data:
                after_id = items[-1]['id']
                offset = 0
            else:
                offset += len(items)
            if len(items) < batch_size:
                break

    # =========================================================================
    # SAMPLE MODIFICATION API
    # =========================================================================

    def tag_samples(self, sample_ids, tags: list, *, wait=True, timeout=1800):
        """
        Add tags to multiple samples. Needs tag in the dataset: this changes the ``tags`` field only.

        Args:
            sample_ids: List of sample IDs to tag (or a DatasetView)
            tags: List of tags to add

        Returns:
            dict: Update confirmation with count

        Example:
            # Tag samples from a view
            view = dataset.filter(scene="highway").limit(100)
            dataset.tag_samples(view.ids(), ["reviewed", "highway_subset"])
        """
        # Handle DatasetView passed directly
        target = sample_ids._bulk_target() if hasattr(sample_ids, '_bulk_target') else {'sample_ids': sample_ids}

        return self.client.bulk_tag_samples(self._id, add_tags=tags, wait=wait, timeout=timeout, **target)

    def untag_samples(self, sample_ids, tags: list, *, wait=True, timeout=1800):
        """
        Remove tags from multiple samples. Needs tag in the dataset: this changes the ``tags`` field only.

        Args:
            sample_ids: List of sample IDs to untag (or a DatasetView)
            tags: List of tags to remove

        Returns:
            dict: Update confirmation with count

        Example:
            # Remove tags from samples
            view = dataset.filter(tags__contains="needs_review")
            dataset.untag_samples(view.ids(), ["needs_review"])
        """
        # Handle DatasetView passed directly
        target = sample_ids._bulk_target() if hasattr(sample_ids, '_bulk_target') else {'sample_ids': sample_ids}

        return self.client.bulk_tag_samples(self._id, remove_tags=tags, wait=wait, timeout=timeout, **target)

    def set_values(self, sample_ids, field: str, value, *, wait=True, timeout=1800):
        """
        Set a metadata field value on multiple samples.

        Args:
            sample_ids: List of sample IDs to update (or a DatasetView)
            field: Name of the metadata field to set
            value: Value to set

        Returns:
            int: Number of samples updated

        Example:
            # Mark samples as reviewed
            view = dataset.filter(scene="highway").limit(100)
            dataset.set_values(view.ids(), "reviewed_by", "john@example.com")
        """
        # Handle DatasetView passed directly
        target = sample_ids._bulk_target() if hasattr(sample_ids, '_bulk_target') else {'sample_ids': sample_ids}

        # One bulk request instead of a PATCH per sample.
        result = self.client.bulk_set_metadata(self._id, metadata={field: value}, wait=wait, timeout=timeout, **target)
        self._dirty = True
        return result["updated_count"] if wait else result

    def lookup_samples(self, field: str, values: list) -> dict:
        """Fast bulk lookup: metadata field values -> sample IDs.

        Args:
            field: Metadata field name (e.g. 'source_id', 'filepath')
            values: Values to look up

        Returns:
            Dict mapping field values to sample IDs

        Example:
            name_to_id = dataset.lookup_samples('source_id', ['img1.jpg', 'img2.jpg'])
        """
        return self.client.lookup_samples(self._id, field, values)

    def set_hashes(self, sample_ids, hashes: dict):
        """Set image hashes on existing samples.

        Args:
            sample_ids: List of sample IDs (or a DatasetView)
            hashes: Dict of {field_name: hash_hex} to set on each sample

        Example:
            dataset.set_hashes([1, 2, 3], {"dhash_8": "abc123", "phash_8": "def456"})

            # Or from a view:
            view = dataset.filter(tags__contains="needs_hashing")
            dataset.set_hashes(view.ids(), {"dhash_8": "abc123"})
        """
        if hasattr(sample_ids, 'ids'):
            sample_ids = sample_ids.ids()

        payload = []
        for sid in sample_ids:
            for field_name, hash_hex in hashes.items():
                payload.append(
                    {
                        "sample_id": sid,
                        "field_name": field_name,
                        "hash_hex": hash_hex,
                    },
                )

        if payload:
            self.client.upload_hashes(self._id, payload)

        return len(sample_ids)

    def compute_hashes(self, image_loader=None, algorithms=None, batch_size=100, overwrite=False):
        """Compute missing perceptual image hashes, skipping object rows.

        Existing fields are read through the paginated hash export. Fully hashed
        images are never opened; partially hashed images compute only missing
        fields. Memory stays bounded by one export page per requested field.
        Pixels are converted to RGB without EXIF transposition, then imagehash
        performs grayscale conversion. Hashes are zero-padded lowercase hex.

        Args:
            image_loader: Callable(filepath) -> PIL.Image. If None, uses
                          the default local/S3 loader.
            algorithms: Standard imagehash names: dhash_N, phash_N, ahash_N or
                        whash_N, e.g. ['dhash_8', 'phash_16']. None uses dhash_8 +
                        phash_8. Custom hash functions are not accepted.
            batch_size: Samples per iteration/upload batch (default: 100).
            overwrite: Recompute existing fields when True (default: False).

        Returns:
            Counts of computed images, already-hashed images skipped, object rows
            skipped, and images with loading or hashing errors.

        Example:
            dataset.compute_hashes()

            # Other standard hashes (overwrite=True recomputes existing values):
            dataset.compute_hashes(algorithms=['dhash_16', 'whash_8'])
        """
        from .hashes import resolve_hash_algorithms

        if isinstance(algorithms, dict):
            raise ValueError(
                'compute_hashes takes standard hash names (dhash_N, phash_N, ahash_N, whash_N), not custom functions',
            )
        return self._compute_hashes(image_loader, resolve_hash_algorithms(algorithms), batch_size, overwrite)

    def _compute_hashes(self, image_loader, algorithms, batch_size, overwrite):
        """Hash image rows with {field: function(PIL.Image) -> str}; see compute_hashes."""
        if batch_size < 1:
            raise ValueError('batch_size must be positive')

        def stored_ids(field):
            # Both exports and iter_samples use ascending sample-ID keysets.
            after_id = 0
            while True:
                items = self.client.export_hashes(self._id, field, after_id=after_id, limit=batch_size)['items']
                yield from (item['sample_id'] for item in items)
                if len(items) < batch_size:
                    break
                after_id = items[-1]['sample_id']

        exports = {} if overwrite else {name: iter(stored_ids(name)) for name in algorithms}
        current = {name: next(ids, None) for name, ids in exports.items()}
        counts = dict(computed=0, skipped=0, objects_skipped=0, errors=0)
        hash_batch = []
        for sample in self.iter_samples(
            selected_fields=['filepath', 'media_type'],
            progress=True,
            batch_size=batch_size,
        ):
            if sample.media_type == 'object':
                counts['objects_skipped'] += 1
                continue
            missing = {}
            for name, function in algorithms.items():
                if not overwrite:
                    while current[name] is not None and current[name] < sample.id:
                        current[name] = next(exports[name], None)
                if overwrite or current[name] != sample.id:
                    missing[name] = function
            if not missing:
                counts['skipped'] += 1
                continue
            img = None
            try:
                if image_loader is None:
                    image_loader = _default_s3_image_loader()
                img = image_loader(sample.filepath)
                if img is None:
                    counts['errors'] += 1
                    continue
                if img.mode != 'RGB':
                    from .image_modes import to_rgb

                    rgb = to_rgb(img)
                    img.close()
                    img = rgb
                failed = False
                for name, function in missing.items():
                    try:
                        hash_batch.append(
                            {'sample_id': sample.id, 'field_name': name, 'hash_hex': function(img)},
                        )
                    except Exception:
                        failed = True
                counts['errors'] += int(failed)
                counts['computed'] += 1
            except Exception:
                counts['errors'] += 1
            finally:
                if img is not None:
                    img.close()

            if len(hash_batch) >= batch_size * len(algorithms):
                self.client.upload_hashes(self._id, hash_batch)
                hash_batch = []

        if hash_batch:
            self.client.upload_hashes(self._id, hash_batch)

        print(
            f"Hashes: {counts['computed']} computed, {counts['skipped']} already hashed, "
            f"{counts['objects_skipped']} objects skipped, {counts['errors']} errors",
        )
        return counts

    def patch_similarity_search(
        self,
        sample_id,
        patch_scale="4x4",
        patch_row=0,
        patch_col=0,
        field_name="clip",
        limit=50,
        filters=None,
    ):
        """Search for images with patches similar to a selected patch.

        Returns the best-matching patch per image with its grid position.

        Example:
            results = dataset.patch_similarity_search(
                sample_id=12345, patch_scale="4x4", patch_row=2, patch_col=3
            )
            for r in results:
                print(f"Sample {r['sample_id']}: patch r{r['patch_row']}c{r['patch_col']}")
        """
        return self.client.patch_similarity_search(
            dataset_id=self._id,
            sample_id=sample_id,
            field_name=field_name,
            patch_scale=patch_scale,
            patch_row=patch_row,
            patch_col=patch_col,
            limit=limit,
            filters=filters,
        )

    def list_jobs(self, *, limit=50, cursor=None, include_system_statistics=False) -> dict:
        """Page history, optionally including successful automatic incremental statistics from the last day."""
        return self.client.list_jobs(
            self._id,
            limit=limit,
            cursor=cursor,
            include_system_statistics=include_system_statistics,
        )

    def schedules(self) -> list:
        """This dataset's schedules (Jobs panel → Schedules), each with its last and next run."""
        return self.client.list_schedules(self._id)

    def add_schedule(self, field_name, **rule) -> dict:
        """Schedule map re-fits of an embedding field. Defaults: weekly on Sunday at 03:00 UTC, only
        with >= 20,000 new samples, no minimum gap, switched off (pass ``enabled=True``)."""
        return self.client.create_schedule(self._id, field_name, **rule)

    def run_schedule(self, schedule_id, *, wait=False, timeout=6 * 3600):
        """Run a schedule's job now, ignoring its conditions. Returns the Job, or its result with wait=True."""
        job = self.client.run_schedule(self._id, schedule_id)
        return job.wait(timeout=timeout) if wait else job

    def map_state(self, field_name) -> dict:
        """The field's map: ``current_points`` (0 when the field has no map yet: new samples are placed only on
        a map, so a field needs a first ``compute_visualization`` or re-fit), its version ``model_id`` and
        ``refitted_at`` after a scheduled re-fit, and ``active`` while one runs."""
        return self.client.get_map_state(self._id, field_name)

    def refresh_stats(self, *, wait=True, timeout=1800, force=False):
        """Refresh committed changes without waiting for future incoming samples.

        Returns the completed result by default, or a reconnectable Job with wait=False.
        force=True rebuilds all statistics; ordinary calls process changed blocks only.
        Timeout raises JobTimeout with the job ID and does not cancel server work.
        """
        result = self.client.refresh_stats(self._id, wait=wait, timeout=timeout, force=force)
        if wait:
            print(f"Field stats refreshed for '{self.name}'")
        return result

    def compute_metadata(self, image_loader=None, batch_size=500, skip_existing=True):
        """Record basic media metadata for every sample: width, height, aspect_ratio,
        megapixels, and file_size_bytes (local files). Enables filtering/faceting by
        resolution and aspect ratio.

        Cheap: PIL reads dimensions from the image header without decoding pixels.
        Needs only the base install (Pillow). Skips samples that already have 'width'
        unless skip_existing=False.

        Each field the run wrote a value of gets its description and unit
        (COMPUTED_FIELD_DESCRIPTIONS) where it has none of its own; if the server
        refuses them, the values stay and a warning says which fields and why.
        A run that skipped a sample because it already had its values describes
        nothing: those values may be your own, in another scale. Nor is a field
        described that a sample the run didn't write it for already holds (an
        unreadable image's sample, or an s3:// sample's file_size_bytes).
        """
        try:
            from PIL import Image  # noqa: F401 — base dep, but fail with a clear message
        except ImportError:
            raise ImportError("Pillow is required: pip install Pillow")

        if image_loader is None:
            image_loader = _default_s3_image_loader()

        processed = 0
        skipped = 0
        errors = 0
        pending: Dict[int, Dict[str, Any]] = {}
        written: set = set()  # the fields this run wrote a value of (file_size_bytes only for local files)
        unvouched: set = set()  # fields a sample the run didn't write them for already holds

        def _flush():
            if pending:
                self.set_values_per_sample_multi(pending)
                pending.clear()

        for sample in self.iter_samples(progress=True, batch_size=batch_size):
            if skip_existing and sample.metadata.get("width") is not None:
                skipped += 1
                continue
            try:
                img = image_loader(sample.filepath)
                if img is None:
                    errors += 1
                    unvouched.update(_held_values(sample.metadata))
                    continue
            except Exception as e:
                print(f"  Error loading {sample.filepath}: {e}")
                errors += 1
                unvouched.update(_held_values(sample.metadata))
                continue
            pending[sample.id] = _media_metadata(img, sample.filepath)
            written.update(pending[sample.id])
            unvouched.update(_held_values(sample.metadata, pending[sample.id]))
            processed += 1
            if len(pending) >= batch_size:
                _flush()

        _flush()
        print(f"Metadata: {processed} computed, {skipped} skipped, {errors} errors")
        if not skipped:  # values that were already there may be the user's own, in another scale
            self._describe_computed("compute_metadata", written - unvouched)
        if processed > 0:
            self.refresh_stats()

    def compute_metrics(self, image_loader=None, batch_size=100, skip_existing=True, on_server=False, wait=True):
        """Compute image quality metrics (brightness, blurriness, contrast, entropy,
        salt_and_pepper, saturation, pct_underexposed, pct_overexposed).

        Without ``on_server``, the numbers are computed here: each image is read with
        ``image_loader``, measured with ``compute_image_metrics`` and written to its
        sample's metadata, and the field stats refresh when done. By default
        (``skip_existing=True``) only what is missing is filled in: a sample whose
        eight keys all hold a value is skipped without its image being read, and for
        the others only the keys a sample lacks are sent, so a number someone typed
        stays. ``skip_existing=False`` computes again for all and sends all eight.
        Before it reads an image, a run refuses (``fridge.FieldTypeError``, nothing
        written) when one of the eight fields exists and is not a number field, as
        the server's run does: change its type, or rename or clear it. Each field the
        run wrote a value of gets its description and unit (COMPUTED_FIELD_DESCRIPTIONS)
        where it has none of its own; if the server refuses them, the values stay and a
        warning says which fields and why. A run that skipped a sample because it
        already had its values describes nothing: those values may be your own, in
        another scale. Nor is a field described that a sample whose image could not
        be read already holds.

        With ``on_server=True`` the server computes, as a job (progress and Cancel in
        the dataset's Jobs; Dataset Settings > Image metrics starts the same run): it
        reads each image, object and sample of unknown kind from its file as the app
        shows it, with the dataset's storage configuration, so nothing is downloaded
        here. ``skip_existing=False`` is its "compute again for all". With ``wait``
        (the default) returns the run's result: how many samples were computed, had
        the numbers, hold something else in a key, were not images, were too large for
        the server, could not be read (by cause) or were gone, how many are video or
        audio, up to twenty of each kind left alone, and whether the ranges are
        ``"ready"`` (None when the run is someone else's, which this joins). With
        ``wait=False`` returns the Job. ``batch_size`` has no meaning there, and an
        ``image_loader`` is a ValueError: the server reads the files.

        Args:
            image_loader: Callable(filepath) -> PIL.Image. If None, uses a default
                          S3 loader (requires boto3 and AWS credentials).
            batch_size: Samples per iteration batch (default: 100)
            skip_existing: Fill in only what is missing (default: True)
            on_server: Compute on the server, as a job (default: False)
            wait: With on_server, wait for the run's result (default: True)

        Example:
            dataset = Dataset("my_dataset")
            dataset.compute_metrics()

            # Custom loader for local files:
            dataset.compute_metrics(image_loader=lambda p: Image.open(p))

            # On the server:
            dataset.compute_metrics(on_server=True)
        """
        if on_server:
            if image_loader is not None:
                raise ValueError("compute_metrics(on_server=True) takes no image_loader: the server reads the files")
            return self.client.compute_image_metrics_on_server(self._id, recompute=not skip_existing, wait=wait)
        _require_metric_dependencies()
        self._refuse_metric_fields_of_another_type()
        if image_loader is None:
            image_loader = _default_s3_image_loader()

        processed = 0
        skipped = 0
        errors = 0
        pending: Dict[int, Dict[str, Any]] = {}  # sample_id -> metrics; flushed in batches (bulk, not N+1 PATCH)
        written: set = set()  # the fields this run wrote a value of
        unvouched: set = set()  # fields a sample the run didn't write them for already holds

        def _flush():
            if pending:
                self.set_values_per_sample_multi(pending)
                pending.clear()

        for sample in self.iter_samples(progress=True, batch_size=batch_size):
            # Only the keys the sample lacks (none, or null) are sent: a value that is there stays, whoever wrote it.
            missing = [name for name in METRIC_FIELDS if sample.metadata.get(name) is None]
            if skip_existing and not missing:
                skipped += 1
                continue

            try:
                img = image_loader(sample.filepath)
                if img is None:
                    errors += 1
                    unvouched.update(_held_values(sample.metadata))
                    continue
                if img.mode != "RGB":
                    from .image_modes import to_rgb

                    img = to_rgb(img)
            except Exception as e:
                print(f"  Error loading {sample.filepath}: {e}")
                errors += 1
                unvouched.update(_held_values(sample.metadata))
                continue

            values = compute_image_metrics(img)
            pending[sample.id] = values if not skip_existing else {name: values[name] for name in missing}
            written.update(pending[sample.id])
            unvouched.update(_held_values(sample.metadata, pending[sample.id]))
            processed += 1
            if len(pending) >= batch_size:
                _flush()

        _flush()
        print(f"Metrics: {processed} computed, {skipped} skipped, {errors} errors")
        if not skipped:  # values that were already there may be the user's own, in another scale
            self._describe_computed("compute_metrics", written - unvouched)
        if processed > 0:
            self.refresh_stats()

    def _refuse_metric_fields_of_another_type(self) -> None:
        """FieldTypeError, before anything is read or written, when one of the eight metric fields exists with a type
        other than number or no type yet (a list column's is list): the numbers would not fit it, as the server's run
        refuses (its 422 value_does_not_fit, without count, sample or value)."""
        types = {field.get("name"): field.get("declared_type") for field in self.get_schema()}
        fields = [
            {"field": name, "type": types[name]}
            for name in METRIC_FIELDS
            if types.get(name) not in (None, "number", "unknown")
        ]
        if fields:
            named = ", ".join(f"'{field['field']}' ({field['type']})" for field in fields)
            what = "is not a number field" if len(fields) == 1 else "are not number fields"
            raise FieldTypeError(
                f"Nothing was computed: {named} {what}, and the image metrics are numbers written under these fixed "
                "names. Change the type to number, or rename or clear the field.",
                fields=fields,
            )

    def _describe_computed(self, method: str, written: set) -> None:
        """Give each field in `written` (those `method` wrote a value of in this run) its description and unit from
        COMPUTED_FIELD_DESCRIPTIONS, each only where the field has none of its own: what someone wrote is never
        replaced. The schema shows a field's own description and unit only, as the server describes none of these
        fields by name. Written with set_field_description, as the user running the SDK.

        A request that fails (the server refuses: below edit, a mirror's field, an older server without the route)
        leaves the values as they are: it warns once, naming the fields not described and why, and stops there, as
        the next request would fail the same way."""
        remaining = [name for name in COMPUTED_FIELD_DESCRIPTIONS if name in written]
        if not remaining:
            return
        try:
            schema = {field["name"]: field for field in self.get_schema()}
            todo = []
            for name in remaining:
                description, unit = COMPUTED_FIELD_DESCRIPTIONS[name]
                own = schema.get(name, {})
                changes = {} if own.get("description") else {"description": description}
                if unit is not None and not own.get("unit"):
                    changes["unit"] = unit
                if changes:
                    todo.append((name, changes))
            remaining = [name for name, _ in todo]
            for name, changes in todo:
                self.set_field_description(name, **changes)
                remaining.remove(name)
        except requests.RequestException as error:
            warnings.warn(
                f"{method}() stored its values but could not describe {', '.join(remaining)}: {error}. Describe them "
                "with set_field_description (fridge.COMPUTED_FIELD_DESCRIPTIONS holds the texts).",
                stacklevel=3,
            )

    def compute_embeddings(
        self,
        model_name="clip-ViT-B-32",
        field_name="clip",
        image_loader=None,
        batch_size=50,
        force_register=False,
        skip_existing=False,
        model_source="sentence-transformers",
    ):
        """Compute image embeddings for every sample (or just those lacking the field) and upload them.

        Loads each image, encodes a batch through the model, and uploads the
        vectors. All requests go through the authenticated SDK client, so this
        works on private (non-global) datasets.

        Args:
            model_name: model id for ``model_source`` (default: the sentence-transformers CLIP
                "clip-ViT-B-32").
            field_name: embedding field to write (default: "clip").
            image_loader: Callable(filepath) -> PIL.Image. If None, uses the
                default loader (handles s3:// and local
                paths; S3 needs boto3 + AWS credentials).
            force_register: re-point the field's model registration when it is already
                registered to a DIFFERENT checkpoint. Without it the mismatch is reported as a
                warning and the old registration stands, so text search keeps using the old
                text tower against the vectors you just wrote.
            batch_size: images encoded/uploaded per batch (default: 50).
            skip_existing: embed only samples that have no ``field_name`` vector yet (listed by the
                server via ``missing('embedding', field_name)``), e.g. a nightly run after new samples
                were added. Default False re-embeds every sample and overwrites existing vectors,
                which is what a model change needs. Existing vectors are not checked against
                ``model_name``, so do not use it to switch models on a field.
            model_source: "sentence-transformers" (default; vectors L2-normalized) or "huggingface":
                a Transformers image model such as DINOv3, with its vectors as the model outputs them
                (see fridge.core.image_encoders.load_image_encoder). Needs
                ``pip install "freedomridge[huggingface-embeddings]"``.

        Returns:
            Counts for total, written and dropped embeddings, plus dropped_sample_ids.
            Missing sample IDs are warned about and dropped; other upload errors raise.

        Example:
            dataset.compute_embeddings()
            # local files only:
            from PIL import Image
            dataset.compute_embeddings(image_loader=lambda p: Image.open(p))
            # DINOv3 (its CLS token), for the samples that don't have it yet:
            dataset.compute_embeddings(
                model_name="facebook/dinov3-vitl16-pretrain-sat493m",
                field_name="dinov3",
                model_source="huggingface",
                skip_existing=True,
            )
        """
        from .image_encoders import load_image_encoder

        if image_loader is None:
            image_loader = _default_s3_image_loader()

        print(f"Loading model {model_name}...")
        encode = load_image_encoder(model_name, model_source)

        processed = 0
        written_total = 0
        dropped_total = 0
        dropped_sample_ids: set[int] = set()
        errors = 0
        batch_imgs: List[Any] = []
        batch_ids: List[int] = []

        def flush():
            nonlocal processed, written_total, dropped_total, batch_imgs, batch_ids
            if not batch_imgs:
                return
            vectors = encode(batch_imgs)
            payload = [
                {"sample_id": sid, "vector": vec.tolist(), "field_name": field_name}
                for sid, vec in zip(batch_ids, vectors)
            ]
            result = self.client.upload_embeddings(self._id, payload)
            processed += len(payload)
            written_total += result["written"]
            dropped_total += result["dropped"]
            dropped_sample_ids.update(result["dropped_sample_ids"])
            print(f"Uploaded {result['written']} embeddings (total: {written_total})")
            batch_imgs = []
            batch_ids = []

        def missing_samples():
            """Samples lacking field_name, paged by id cursor so ones that fail to load are not re-listed."""
            after_id = None
            while True:
                page = self.missing("embedding", field=field_name, limit=1000, after_id=after_id)
                if after_id is None:
                    print(f"{page['total']} samples lack '{field_name}'")
                if not page["items"]:
                    return
                yield from (SimpleNamespace(**item) for item in page["items"])
                after_id = page["items"][-1]["id"]

        if skip_existing:
            samples = missing_samples()
        else:
            samples = self.iter_samples(progress=True, batch_size=1000)
        for sample in samples:
            try:
                img = image_loader(sample.filepath)
                if img is None:
                    errors += 1
                    continue
                if img.mode != "RGB":
                    from .image_modes import to_rgb

                    img = to_rgb(img)
            except Exception as e:
                errors += 1
                if errors <= 3:
                    print(f"  Error loading {sample.filepath}: {e}")
                continue
            batch_imgs.append(img)
            batch_ids.append(sample.id)
            if len(batch_imgs) >= batch_size:
                flush()
        flush()

        print(f"Embeddings: {written_total} written, {dropped_total} dropped, {errors} load errors")

        # Register which checkpoint produced this field (text search consults it to
        # pick the matching CLIP text tower). Best-effort ONLY for the 404 an older server
        # returns — a bare `except Exception: pass` also swallowed the 409 that means "this
        # field is already registered to a DIFFERENT checkpoint". Re-embedding with another
        # same-dimension model (clip-ViT-B-32 -> openai/clip-vit-base-patch32, both 512-d, so
        # the dim guard doesn't fire) then overwrote every vector while text search kept using
        # the OLD model's text tower — quietly wrong nearest neighbours, no error anywhere.
        if processed:
            try:
                self.client.register_field_model(self._id, field_name, model_name, force=force_register)
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status == 404:
                    pass  # server predates the registry
                elif status == 409:
                    warnings.warn(
                        f"Field '{field_name}' is registered to a different model. Its vectors were "
                        f"just overwritten with '{model_name}', but text search and text concepts "
                        f"will keep using the previously registered checkpoint — results will be "
                        f"wrong. Re-run with force_register=True to re-point the field.\n  {e}",
                        stacklevel=2,
                    )
                else:
                    raise

        return {
            "total": processed,
            "written": written_total,
            "dropped": dropped_total,
            "dropped_sample_ids": sorted(dropped_sample_ids),
        }

    def import_patch_vectors(self, prefix, *, field_name="clip", build_indexes=True, wait=True, timeout=86400):
        """Import patch vectors computed elsewhere (``fridge.compute_image_patch_vectors``, say in a batch job next
        to the images) from Parquet files under an S3 prefix, as a server job. Admin only.

        The prefix (``s3://bucket/path/``) holds an ``info.json`` (``scale``, ``shape`` [tiles, values], ``dtype``
        float32) and Parquet files with ``filepath``, ``vectors`` and ``scale`` columns. The bucket must be one a
        storage configuration serves to this dataset. Rows match samples by filepath, and their tiles become
        ``<field_name>_patch_<scale>_r{row}c{col}``. With ``build_indexes`` the job then queues each tile
        position's search index.

        Returns the job's result with ``wait=True`` (files, images, unmatched and bad files with examples,
        fields, index_jobs), or its Job with ``wait=False``. ``timeout`` is in seconds, a day by default; a
        timeout never cancels the import, which ``Job(client, id).wait()`` can follow again.
        """
        return self.client.import_patch_vectors(
            self._id,
            prefix,
            field_name=field_name,
            build_indexes=build_indexes,
            wait=wait,
            timeout=timeout,
        )

    def compute_patch_embeddings(
        self,
        model_name="openai/clip-vit-base-patch32",
        field_name="clip",
        scales=None,
        image_loader=None,
        batch_size=50,
        reduce=True,
        partition=None,
        total_partitions=None,
        num_threads=4,
    ):
        """Compute CLIP embeddings for image patches at specified grid scales.

        Divides each image into grid patches, encodes each through CLIP, and
        uploads to Freedom Ridge. Uses a threaded pipeline for performance:
        [thread pool: load+crop] → [GPU: encode] → [background: upload]

        Args:
            model_name: HuggingFace CLIP model ID (default: openai/clip-vit-base-patch32)
            field_name: Base embedding field name (default: "clip")
            scales: Grid scales e.g. ["2x2", "4x4"]. Default: ["2x2", "4x4"]
            image_loader: Optional callable(filepath) -> PIL.Image
            batch_size: Images per GPU batch
            reduce: Run UMAP after computing for embeddings panel (default: True)
            partition: Which partition this worker handles (1-indexed). None = all.
            total_partitions: Total number of partitions. Required if partition is set.
            num_threads: Threads for image loading (default: 4)

        Returns:
            Counts for total, written and dropped patches, plus dropped_sample_ids.
            Missing sample IDs are warned about and dropped; other upload errors raise.

        Distributed usage:
            # On worker 1 of 10:
            dataset.compute_patch_embeddings(partition=1, total_partitions=10)
            # On worker 2 of 10:
            dataset.compute_patch_embeddings(partition=2, total_partitions=10)
        """
        try:
            import threading
            from concurrent.futures import ThreadPoolExecutor, as_completed

            import torch  # noqa: F401 — load_patch_model and encode_patches use it
            import transformers  # noqa: F401
        except ImportError:
            raise ImportError("pip install transformers torch Pillow")
        from .patches import (
            PATCH_MODEL_ID,
            PATCH_MODEL_REVISION,
            encode_patches,
            load_patch_model,
            parse_scale,
            patch_boxes,
        )

        tqdm: Any
        try:
            from tqdm import tqdm  # type: ignore[no-redef]
        except ImportError:
            tqdm = None

        if scales is None:
            scales = ["2x2", "4x4"]

        if (partition is None) != (total_partitions is None):
            raise ValueError("partition and total_partitions must both be set or both be None")
        if partition is not None:
            if partition < 1 or partition > total_partitions:
                raise ValueError(f"partition must be 1..{total_partitions}, got {partition}")

        parsed_scales = [(*parse_scale(s), s) for s in scales]

        # The default model loads at its pinned revision, so these vectors match compute_image_patch_vectors'.
        print(f"Loading CLIP model {model_name}...")
        revision = PATCH_MODEL_REVISION if model_name == PATCH_MODEL_ID else None
        model, processor, device = load_patch_model(model_name, revision)
        print(f"Using device: {device}")

        # Reuse the shared loader (handles s3:// and local
        # paths) so patch embeddings work on S3-backed datasets and a missing
        # FRIDGE_DATA_ROOT surfaces loudly instead of silently using './data'.
        loader = image_loader or _default_s3_image_loader()

        # Get total sample count
        count_data = self.client.get_samples(self._id, limit=1, offset=0)
        total_samples = count_data.get("total", 0)

        # Compute partition range
        if partition is not None:
            chunk_size = (total_samples + total_partitions - 1) // total_partitions
            start_offset = (partition - 1) * chunk_size
            end_offset = min(partition * chunk_size, total_samples)
            partition_size = end_offset - start_offset
            print(
                f"Partition {partition}/{total_partitions}: samples {start_offset}-{end_offset} ({partition_size} samples)",  # noqa: E501
            )
        else:
            start_offset = 0
            end_offset = total_samples
            partition_size = total_samples

        total_patches_per_image = sum(r * c for r, c, _ in parsed_scales)
        print(f"Computing patch embeddings for {partition_size} samples")
        print(f"  Scales: {scales} ({total_patches_per_image} patches/image)")
        print(f"  Total patches: ~{partition_size * total_patches_per_image:,}")
        print(f"  Threads: {num_threads}")

        # Background upload thread — uses its own requests.Session for thread safety, with the
        # same cookies, headers and Bearer auth (else token-authed uploads 401 or fall back to netrc).
        upload_client = self.client.clone()
        upload_error = None
        upload_lock = threading.Lock()
        upload_totals = {"total": 0, "written": 0, "dropped": 0}
        dropped_sample_ids: set[int] = set()

        def upload_batch(payload):
            nonlocal upload_error
            try:
                result = upload_client.upload_patch_embeddings(self._id, payload)
                for key in upload_totals:
                    upload_totals[key] += result[key]
                dropped_sample_ids.update(result["dropped_sample_ids"])
            except Exception as e:
                with upload_lock:
                    upload_error = e

        # Threaded image load + crop
        def load_and_crop(item):
            """Load image and crop all patches. Returns list of (crop, sample_id, row, col, scale)."""
            try:
                img = loader(item["filepath"])
            except Exception:
                return None, item.get("filepath", "?")

            w, h = img.size
            patches = []
            for rows, cols, scale_str in parsed_scales:
                for index, box in enumerate(patch_boxes(w, h, rows, cols)):
                    patches.append((img.crop(box), item["id"], index // cols, index % cols, scale_str))
            return patches, None

        offset = start_offset
        processed = 0
        load_failures = 0
        pbar = tqdm(total=partition_size, desc="Patch embeddings") if tqdm else None
        upload_thread = None

        while offset < end_offset:
            fetch_size = min(batch_size, end_offset - offset)
            data = self.client.get_samples(self._id, limit=fetch_size, offset=offset)
            items = data.get("items", [])
            if not items:
                break
            # Patches are fixed-grid tiles of SOURCE images. Skip media_type='object' rows
            # (per-detection crops in the object/patch view) — tiling a crop is meaningless
            # and would write clip_patch_* onto object rows. In a pure-image dataset this is
            # a no-op. (Offsets still advance over the skipped rows — count is approximate.)
            items = [it for it in items if it.get("media_type") != "object"]

            # Stage 1: Load + crop in thread pool
            all_patches = []
            with ThreadPoolExecutor(max_workers=num_threads) as pool:
                futures = {pool.submit(load_and_crop, item): item for item in items}
                for future in as_completed(futures):
                    patches, err = future.result()
                    if patches is None:
                        load_failures += 1
                        if load_failures <= 3:
                            print(f"  Warning: failed to load {err}")
                        elif load_failures == 4:
                            print("  (suppressing further load warnings)")
                    else:
                        all_patches.extend(patches)

            if not all_patches:
                offset += fetch_size
                continue

            # Wait for previous upload to finish before reusing the GPU
            if upload_thread is not None:
                upload_thread.join()
                if upload_error:
                    raise RuntimeError(f"Upload failed: {upload_error}")

            # Stage 2: Encode on GPU
            embeddings = encode_patches(model, processor, device, [p[0] for p in all_patches])

            # Build payload using the dedicated patch format
            payload = []
            for (_, sample_id, r, c, scale_str), emb in zip(all_patches, embeddings):
                payload.append(
                    {
                        "sample_id": sample_id,
                        "vector": emb.tolist(),
                        "field_name": field_name,
                        "patch_scale": scale_str,
                        "patch_row": r,
                        "patch_col": c,
                    },
                )

            # Stage 3: Upload in background thread
            upload_thread = threading.Thread(target=upload_batch, args=(payload,))
            upload_thread.start()

            processed += len(items)
            if pbar:
                pbar.update(len(items))
            else:
                print(f"  {processed}/{partition_size} images ({len(payload)} patches)")

            offset += fetch_size

        # Wait for final upload
        if upload_thread is not None:
            upload_thread.join()
            if upload_error:
                raise RuntimeError(f"Upload failed: {upload_error}")

        if pbar:
            pbar.close()

        if load_failures > 0:
            print(f"Warning: {load_failures} images failed to load")
        print(f"Done. Processed {processed} images, ~{processed * total_patches_per_image} patches.")

        # Run UMAP reduction (only if this is a full run or explicitly requested).
        # Use the client-side compute_visualization (fetches tiles, fits RAM-scaled, uploads coords
        # over the API) rather than the server-side in-process /reduce endpoint — the latter holds
        # every tile vector in the uvicorn worker and drops the connection on large patch fields
        # (e.g. an 8x8 grid over thousands of frames is hundreds of thousands of tiles).
        if reduce and partition is None:
            failed = []
            for _, _, scale_str in parsed_scales:
                patch_field = f"{field_name}_patch_{scale_str}"
                print(f"\nRunning UMAP reduction for {patch_field}...")
                try:
                    self.compute_visualization(field_name=patch_field)
                except Exception as e:
                    print(f"  UMAP reduction failed for {patch_field}: {e}")
                    failed.append((patch_field, e))
            if failed:
                # Don't accept a failed reduce as success — a non-interactive job must fail loudly
                # (the patch vectors are already uploaded; only the regenerable scatter is missing).
                names = ", ".join(f for f, _ in failed)
                raise RuntimeError(
                    f"Patch embeddings were computed, but UMAP reduction failed for: {names}. "
                    f"Re-run e.g. Dataset(name).compute_visualization(field_name='{failed[0][0]}').",
                )
        elif reduce and partition is not None:
            # compute_visualization (client-side, RAM-scaled) — NOT client.reduce_embeddings, whose
            # in-process server fit drops the connection on large patch fields.
            print("\nSkipping UMAP reduction (run after all partitions complete):")
            for _, _, scale_str in parsed_scales:
                print(f"  Dataset(name).compute_visualization(field_name='{field_name}_patch_{scale_str}')")

        return {**upload_totals, "dropped_sample_ids": sorted(dropped_sample_ids)}

    def iter_samples(self, selected_fields=None, progress=False, batch_size=1000, filters=None):
        """
        Iterate over samples in the dataset.

        Args:
            selected_fields: Optional list of field names for faster iteration.
                           Examples: ["filepath", "tags"], ["metadata.weather", "filepath"]
                           When set, only those columns are fetched from the DB.
            progress: If True, display a progress bar using tqdm (default: False)
            batch_size: Number of samples per API call (default: 1000)
            filters: Optional filter dict to scope the iteration

        Yields:
            Sample: Sample objects with requested fields populated
        """
        tqdm: Any
        try:
            from tqdm import tqdm  # type: ignore[no-redef]
        except ImportError:
            if progress:
                print("Warning: tqdm not installed. Install with: pip install tqdm")
            tqdm = None

        use_slim = selected_fields is not None
        fields_str = ','.join(selected_fields) if selected_fields else None

        # First batch: get the total count (for progress bar)
        data = self.client.query_samples(
            self._id,
            limit=batch_size,
            offset=0,
            filters=filters,
            fields=fields_str,
            slim=use_slim,
            skip_count=False,
        )
        total = data.get('total', 0)
        items = data.get('items', [])

        pbar = None
        if progress and tqdm and total > 0:
            pbar = tqdm(total=total, desc=f"Iterating {self.name}", unit="samples")

        try:
            last_id = None
            while True:
                if not items:
                    break

                for item in items:
                    # Pass self so `for s in dataset.iter_samples(): s.x = 1; s.save()` works —
                    # it used to omit the dataset and raise ValueError on save().
                    sample = Sample.from_row(item, self)
                    last_id = sample.id
                    yield sample

                    if pbar:
                        pbar.update(1)

                # End of data?
                if len(items) < batch_size:
                    break

                # Subsequent batches: keyset pagination (id > last_id), skip COUNT
                data = self.client.query_samples(
                    self._id,
                    limit=batch_size,
                    filters=filters,
                    fields=fields_str,
                    slim=use_slim,
                    skip_count=True,
                    after_id=last_id,
                )
                items = data.get('items', [])

        finally:
            if pbar:
                pbar.close()

    def _map_state(self, field_name):
        """Servers predating /map-state have unmanaged maps; other failures still propagate."""
        try:
            return self.client.get_map_state(self._id, field_name)
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
            return {}

    def compute_visualization(self, field_name="clip", fit_sample_size="auto", method="umap", dims=None):
        """Compute the layouts of a field's embeddings for the Embeddings panel: the 2D map, its 3D layout, or both.

        Which ones is the dataset's ``map_dims`` setting: ``'2d'``, ``'3d'`` or ``'both'`` (two fits, the 2D first).
        Under ``'3d'`` the map is flat: its 2D places are the 3D layout seen from its widest side. The setting does
        not apply to a patch scale, nor to a server without it: there ``dims`` alone decides, 2 when not given.

        Fetches vectors via API, reduces them locally, uploads coordinates back.
        Works over the network — no direct database connection needed.
        Managed maps are skipped before fetching vectors or fitting: run a scheduled re-fit to
        change their layout. New samples are placed on any map by the server, from their nearest mapped
        neighbours, so no model is kept.

        ``dims`` makes that one layout only; one the setting lacks raises ``ValueError``.

        ``dims=3`` fits a second layout of the same points, in three dimensions, for the panel's 3D view. It is
        a fit of its own with the same settings: it does not move the 2D map, and laying the 2D map out again
        does not move it. A point is on a map by its 2D place, so except under ``'3d'`` the field needs its 2D map
        first (this raises ``ValueError`` otherwise), and a sample that is not on it is left out and counted in
        ``not_on_map``. A sample whose vector changes while the 3D layout is being fitted gets its place from the
        vector the fit read: fit the 3D layout again to place it from the new one. A patch scale's tiles are fitted
        together and stored tile by tile, so its counts are of points (one a sample and tile).

        Args:
            field_name: Embedding field name (default: "clip")
            fit_sample_size: How many samples to FIT UMAP/PCA on; ALL points are
                then projected through the fitted model in batches (every sample
                gets a position). "auto" (default) scales the fit to available RAM
                — a big-memory host fits on more (better fidelity), up to all.
                Pass an int to fix it, or -1 to fit on all. Ignored by t-SNE.
            method: "umap" (default), "pca" (cheap/deterministic), or "tsne".
            dims: 2 for the map, 3 for its 3D layout; None (default) follows the dataset's ``map_dims``.

        Returns:
            Counts in total_embeddings, reduced (points placed), and fit_sample_size
            (resolved fit size), plus ranked (False when the coordinates were saved but
            the map's ranking failed), or skipped=True with reason='map_managed'.
            With dims=3: dims, total_embeddings, reduced, not_on_map and fit_sample_size (a 3D layout
            is not ranked: the map's ranks are its 2D layout's; on a flat map it is, and ranked is there).
            Where the setting applies, layouts lists what was stored, of "2d" and "3d".

        Example:
            dataset.compute_visualization(field_name="embeddings_clip_vit_base32_torch")
            dataset.compute_visualization(field_name="embeddings_clip_vit_base32_torch", dims=3)
        """

        method = method.lower()
        if dims not in (None, 2, 3):
            raise ValueError(f"dims must be 2 (the map) or 3 (its 3D layout), not {dims!r}")

        tqdm: Any
        try:
            from tqdm import tqdm  # type: ignore[no-redef]
        except ImportError:
            tqdm = None

        # --- Step 1: Fetch IDs + vectors, streaming each page straight into a
        # preallocated float32 array. We never build a Python list of all vectors
        # or a float64 copy, so peak RAM for the raw data is ~total*dim*4 bytes
        # (≈4 GB for 2M×512, ≈8 GB for 2M×1024) on ANY machine. ---
        # A patch-scale field ('clip_patch_8x8') has no embeddings of its own — its data lives across
        # one regular field per tile. Expand it and reduce ALL tiles jointly (one shared 2D space),
        # fetching/uploading per tile through the normal API; this is why a field of hundreds of
        # thousands of tiles reduces here (client-side, RAM-scaled) when the server-side in-process
        # endpoint cannot. None ⇒ a regular single field.
        tile_fields = _patch_tile_fields(field_name)
        # Condition on `tile_fields is not None` (not the bool alias) so the type narrows to list[str].
        fetch_fields = tile_fields if tile_fields is not None else [field_name]
        is_patch = tile_fields is not None
        for field in dict.fromkeys([field_name, *fetch_fields]):
            state = self._map_state(field)
            if state.get('managed') or state.get('model_id'):
                print(
                    f"Skipping '{field_name}': This map is managed by scheduled re-fits; "
                    "run a re-fit to change its layout.",
                )
                return {
                    'skipped': True,
                    'reason': 'map_managed',
                    'field_name': field_name,
                    'total_embeddings': 0,
                    'reduced': 0,
                }

        # Read once, here: the whole fit follows this answer, and the server refuses it if the setting changes. A
        # mirror's copy of the setting is its primary's: its own maps are fitted as before the setting, as the server
        # stores them.
        map_dims = None
        if not is_patch:
            info = self.client.get_dataset_by_id(self._id)
            map_dims = None if info.get("mirror") else info.get("map_dims")
        fits = _layout_fits(map_dims, dims)
        sent = {} if map_dims is None else {"map_dims": map_dims}

        if (
            fits == [3]
            and map_dims != "3d"
            and not self.client.query_embeddings(self._id, field=field_name, sample_pct=1).get('total')
        ):
            # Asked before the vectors are read and fitted, which is the long part.
            raise ValueError(
                f"'{field_name}' has no map yet. A 3D layout is a second layout of a map's points: "
                f"run compute_visualization('{field_name}') first, then again with dims=3",
            )

        if 3 in fits:
            # The fit of a large map takes hours: a caller without the edit level, or a server older than 3D layouts,
            # is refused now, by an upload of no places (403, 404), not after it. A scale's places go under its tiles'
            # names, so a tile is asked; a server with 3D layouts of whole images only answers that 400.
            try:
                self.client.upload_coordinates3(self._id, fetch_fields[0], [], **sent)
            except requests.HTTPError as error:
                older = error.response is not None and error.response.status_code == 400
                if not (is_patch and older and "not a patch scale" in str(error)):
                    raise
                raise requests.HTTPError(
                    "The server is older than 3D layouts of patch maps: update it to a release newer than 3.4.0",
                    response=error.response,
                ) from error

        # From before the vectors are read until the new layout is ranked, the server places no new sample on this
        # map: those arriving meanwhile wait, and are placed on the new layout. A fit of the 3D layout holds it too: a
        # sample is placed in both layouts at once, and one placed meanwhile would get its 3D place from the layout
        # being replaced, and keep it in the new one. Patch maps aren't placed.
        with _PlacementHold(self.client, self._id, field_name, enabled=not is_patch) as hold:
            result = self._lay_out(
                field_name,
                fit_sample_size,
                method,
                fetch_fields,
                is_patch,
                tqdm,
                hold,
                fits,
                map_dims,
            )
        return {"dims": 3, **result} if dims == 3 else result

    def _lay_out(self, field_name, fit_sample_size, method, fetch_fields, is_patch, tqdm, hold, fits, map_dims):
        """compute_visualization's fetch, fits, uploads and last call for every vector of the field (or patch
        tiles): ``fits`` as _layout_fits gives them, ``map_dims`` the setting, None where none applies."""
        import numpy as np

        suffix = f" ({len(fetch_fields)} tiles)" if is_patch else ""
        print(f"Fetching embeddings for field '{field_name}'{suffix}...")
        page_size = 10000
        all_ids: list = []
        all_field_idx: list = []  # index into fetch_fields per point (patch only — for grouped upload)
        all_vectors_np: Any = None
        dim = 0
        filled = 0

        for fidx, fld in enumerate(fetch_fields):
            after = 0  # keyset cursor: last sample_id fetched (0 = from the start)
            while True:
                data = self.client.get_vectors(self._id, field_name=fld, limit=page_size, after_id=after)
                items = data.get("items", [])
                if not items:
                    break

                if all_vectors_np is None:
                    dim = len(items[0]["vector"])
                    # Lower-bound preallocation, grown below if under-estimated. For a patch field the
                    # true total is this tile's count × tile count (every tile is the same full grid).
                    cap = max(int(data.get("total", 0)) * len(fetch_fields), len(items))
                    all_vectors_np = np.empty((cap, dim), dtype=np.float32)
                    print(f"  ~{cap:,} embeddings — {dim}-d, float32 ≈ {cap * dim * 4 / 1e9:.1f} GB")

                for item in items:
                    if filled >= all_vectors_np.shape[0]:
                        # under-estimated — extend the buffer by one page.
                        all_vectors_np = np.concatenate(
                            [all_vectors_np, np.empty((page_size, dim), dtype=np.float32)],
                            axis=0,
                        )
                    all_vectors_np[filled] = item["vector"]
                    all_ids.append(item["sample_id"])
                    if is_patch:
                        all_field_idx.append(fidx)
                    filled += 1

                after = items[-1]["sample_id"]  # items are ORDER BY sample_id → last is the max
                if len(items) < page_size:
                    break

        total = filled
        if total < 5:
            raise ValueError(f"Not enough embeddings for field '{field_name}' (found {total}, need at least 5)")
        if all_vectors_np is not None and all_vectors_np.shape[0] != total:
            all_vectors_np = all_vectors_np[:total]  # trim any over-allocation
        print(f"Fetched {total:,} embeddings")

        # Resolve fit size. "auto" scales the UMAP fit to available RAM, so a
        # big-memory host fits on (and best-represents) more points; all points
        # are projected either way.
        if fit_sample_size in (None, "auto"):
            fit_sample_size = _auto_fit_sample_size(total, all_vectors_np.shape[1])

        # --- Step 2: Reduce (method-specific), once for each layout ---

        if method == "tsne":
            # t-SNE has no transform() for new points, so it must embed everything
            # at once — slow/memory-heavy for very large N (no subset fitting).
            from sklearn.manifold import TSNE

            if fit_sample_size != -1 and total > fit_sample_size:
                print(
                    f"  Note: t-SNE embeds all {total:,} points at once (it can't "
                    f"project new points); this is slow/memory-heavy for large datasets.",
                )
        places: dict = {}  # dims -> one row of coordinates per point
        for dims in fits:
            if method == "tsne":
                print(f"Running t-SNE on {total:,} vectors...")
                perplexity = min(30, max(1, total - 1))  # must be < n_samples
                tsne = TSNE(n_components=dims, metric='cosine', init='pca', perplexity=perplexity)
                places[dims] = tsne.fit_transform(all_vectors_np)
            else:
                _, places[dims] = fit_reducer(all_vectors_np, fit_sample_size, method, n_components=dims)

        # Free the full vectors array
        del all_vectors_np

        # A flat map's 2D places are a view of its 3D ones: one view for the whole fit, sent with every upload.
        flat = {"flat_projection": flat_projection(places[3])} if map_dims == "3d" else {}

        # --- Step 3: Upload coordinates via API ---
        # Nothing is written yet, so the old layout is still whole: if the hold on placement lapsed during the fit,
        # samples may have been placed from it meanwhile, and writing the new layout would keep them there.
        try:
            hold.ensure_held()
        except RuntimeError as error:
            raise RuntimeError(f"{error}; nothing was uploaded, and the map is unchanged: run it again") from None
        upload_batch = 5000

        # (field, its points) for each upload. Coordinates are keyed by (field, sample_id), so a patch scale's jointly
        # reduced points are grouped by their tile field and uploaded under that tile's own field name.
        groups: list = [(field_name, range(total))]
        if is_patch:
            from collections import defaultdict

            idx_by_field: Dict[int, list] = defaultdict(list)
            for j in range(total):
                idx_by_field[all_field_idx[j]].append(j)
            groups = [(fetch_fields[fidx], idxs) for fidx, idxs in idx_by_field.items()]

        sent = {} if map_dims is None else {"map_dims": map_dims}
        layout_ids: dict = {}  # of what this fit stored, for its last call
        not_on_map = 0
        any_stored = False
        for dims in fits:
            print(f"Uploading {total:,} {dims}D coordinates...")
            pbar = tqdm(total=total, desc="Uploading") if tqdm else None
            coords = places[dims]
            tiles_stored = 0
            try:
                for fld, idxs in groups:
                    for i in range(0, len(idxs), upload_batch):
                        if dims == 2:
                            batch = [
                                {"sample_id": int(all_ids[j]), "x": float(coords[j][0]), "y": float(coords[j][1])}
                                for j in idxs[i : i + upload_batch]
                            ]
                            answer = self.client.upload_coordinates(
                                self._id,
                                fld,
                                batch,
                                batch_size=len(batch),
                                **sent,
                            )
                        else:
                            batch = [
                                {
                                    "sample_id": int(all_ids[j]),
                                    "x3": float(coords[j][0]),
                                    "y3": float(coords[j][1]),
                                    "z3": float(coords[j][2]),
                                }
                                for j in idxs[i : i + upload_batch]
                            ]
                            answer = self.client.upload_coordinates3(
                                self._id,
                                fld,
                                batch,
                                batch_size=len(batch),
                                **sent,
                                **flat,
                            )
                            not_on_map += answer["not_on_map"]
                        any_stored = True
                        if pbar:
                            pbar.update(len(batch))
                    tiles_stored += 1
            except Exception as error:
                if not any_stored or (map_dims is None and not (is_patch and dims == 3)):
                    raise
                if is_patch:
                    raise RuntimeError(
                        f"The 3D layout of '{field_name}' is incomplete: {tiles_stored} of {len(fetch_fields)} tiles "
                        f"were stored before an upload failed ({error}). "
                        f"Run compute_visualization('{field_name}', dims=3) again",
                    ) from error
                raise RuntimeError(
                    f"The layout of '{field_name}' is incomplete: an upload failed after an earlier one went through "
                    f"({error}). Run compute_visualization('{field_name}') again",
                ) from error
            if pbar:
                pbar.close()
            if map_dims is None:
                continue
            if dims == 2:
                layout_ids["layout_id"] = answer["layout_id"]
            else:
                layout_ids["layout3_id"] = answer["layout3_id"]
                if answer["flat"]:  # the upload wrote 2D places too
                    layout_ids["layout_id"] = answer["layout_id"]

        try:
            hold.ensure_held()
        except RuntimeError as error:
            if 2 in fits:
                message = (
                    f"{error} while the coordinates were uploaded: samples placed then may sit where the old layout "
                    f"had their neighbours. Run compute_visualization('{field_name}') again to lay them out"
                )
            else:
                message = (
                    f"{error} while the 3D places were uploaded: samples placed then may sit where the old 3D "
                    f"layout had their neighbours. Run compute_visualization('{field_name}', dims=3) again"
                )
            print(f"  Warning: {message}")
            warnings.warn(message, stacklevel=3)

        # --- Step 4: Finish ---
        # The ranking precomputes the even-coverage scatter sample-priority (viz_cell_rank) so the visualization
        # query is an index range scan instead of a per-request grid window-sort.
        ranked = None  # None: nothing to rank
        retry = f"client.recompute_viz_rank({self._id}, {field_name!r}, full=True)"
        if map_dims is not None:
            # The fit's last call: the server drops what the setting does not keep, and ranks the map.
            try:
                last = self.client.layout_complete(self._id, field_name, map_dims, **layout_ids)
            except Exception as error:
                if _refusal_code(error) == "map_dims_changed":
                    # That call would be refused for good: the places are stored under the setting that was.
                    raise RuntimeError(
                        f"The layout of '{field_name}' is incomplete: its places were uploaded, but the dataset's "
                        f"layouts setting was changed before the fit ended ({error}). "
                        f"Run compute_visualization('{field_name}') again: it follows the setting as it is now",
                    ) from error
                again = ", ".join(f"{name}={value!r}" for name, value in layout_ids.items())
                raise RuntimeError(
                    f"The layout of '{field_name}' is incomplete: its places were uploaded, but the fit's last call "
                    f"failed ({error}). Make that call again, without fitting: "
                    f"client.layout_complete({self._id}, {field_name!r}, {map_dims!r}, {again})",
                ) from error
            ranked = last["ranked"]
            if last["reason"]:
                # The server gives a reason only where there is something to read: the drop held back because
                # another fit stored a layout meanwhile, or the rank failed.
                message = f"The fit of '{field_name}' is stored, but: {last['reason']}"
                if ranked is False:
                    message += f". From the SDK: {retry}"
                print(f"  Warning: {message}")
                warnings.warn(message, stacklevel=3)
        elif 2 in fits:
            # full=True re-ranks all points for this fresh projection. A patch-scale reduce spans many tile fields
            # with no single field to rank (the patch scatter uses the grid sampler), so skip it for patches.
            ranked = True
            if not is_patch:
                try:
                    print("Computing scatter sample-priority (viz_cell_rank)...")
                    self.client.recompute_viz_rank(self._id, field_name, full=True)
                except Exception as e:
                    ranked = False
                    print(
                        f"  Warning: ranking the map failed ({e}); the coordinates are saved, but the Embeddings "
                        f"panel does not list '{field_name}' until ranking succeeds. Retry without re-fitting: {retry}",
                    )

        if not_on_map:
            counted = "points" if is_patch else "samples"
            print(f"  {not_on_map:,} {counted} are not on the map and have no 3D place: lay the map out first.")
        reduced = total - not_on_map if fits == [3] else total
        print(f"Done! A 3D layout of {reduced:,} points." if fits == [3] else f"Done! {total:,} embeddings reduced.")
        result = {
            "total_embeddings": total,
            "reduced": reduced,
            "fit_sample_size": total if method == "tsne" or fit_sample_size == -1 else min(total, fit_sample_size),
        }
        if fits == [3] and map_dims != "3d":  # under '3d' a place puts its sample on the map: none is left off
            result["not_on_map"] = not_on_map
        if ranked is not None:
            result["ranked"] = ranked
        if map_dims is not None:
            result["layouts"] = [f"{dims}d" for dims in fits]
        return result

    def embedding_fields(self, include_patch=False):
        """List this dataset's embedding field names.

        Whole-image fields only by default; patch-scale virtual fields are excluded
        unless ``include_patch=True``.
        """
        fields = self.client.get_embedding_fields(self._id)
        if include_patch:
            return fields
        return [f for f in fields if "_patch_" not in f]

    def compute_all(self, field_name="clip", model_name="clip-ViT-B-32", image_loader=None):
        """One call from bare filepaths to a fully-explorable dataset.

        Chains media metadata → embeddings → UMAP coordinates → perceptual hashes → quality
        metrics, skipping any step ``coverage()`` says is already complete (so
        it's cheap to re-run after adding samples). Each step is also available
        individually (``compute_embeddings`` / ``compute_visualization`` /
        ``compute_hashes`` / ``compute_metrics``).

        Needs the compute extras: ``pip install "freedomridge[all]"``.
        """
        cov = self.coverage()
        total = cov.get("total_samples", 0)
        if not total:
            print("Dataset has no samples — nothing to compute.")
            return cov

        print("[1/5] media metadata (width/height/aspect — incremental)")
        self.compute_metadata(image_loader=image_loader)

        emb = next((e for e in cov.get("embeddings", []) if e.get("field") == field_name), None)
        did_embed = emb is None or emb.get("missing", 0) > 0
        print(
            f"[2/5] embeddings '{field_name}': "
            + (
                f"{emb['present']:,}/{total:,} present — recomputing (upsert)"
                if emb and did_embed
                else ("none yet — computing" if did_embed else "complete, skipping")
            ),
        )
        if did_embed:
            self.compute_embeddings(model_name=model_name, field_name=field_name, image_loader=image_loader)

        # Probe for ACTUAL 2-D coordinates. (get_embedding_fields is wrong here: for a
        # dataset with no ranked field at all it falls back to listing coord-less fields,
        # which made this step skip for inline-ingested vectors — a blank scatter.)
        try:
            probe = self.client.query_embeddings(self._id, field=field_name, sample_pct=1)
            has_coords = bool(probe.get("points"))
        except Exception:
            has_coords = False
        print("[3/5] UMAP coordinates: " + ("computing" if did_embed or not has_coords else "present, skipping"))
        if did_embed or not has_coords:
            self.compute_visualization(field_name=field_name)

        hashes_done = bool(cov.get("hashes")) and any(h.get("missing", 0) == 0 for h in cov["hashes"])
        print("[4/5] perceptual hashes: " + ("complete, skipping" if hashes_done else "computing"))
        if not hashes_done:
            self.compute_hashes(image_loader=image_loader)

        print("[5/5] quality metrics (incremental)")
        self.compute_metrics(image_loader=image_loader, skip_existing=True)

        print(f"✅ compute_all done — {total:,} samples ready to explore.")
        return self.coverage()

    def coverage(self):
        """Derived-artifact coverage for this dataset: per-field present/missing counts
        for embeddings and hashes, plus location, vs the sample total. Shows what an
        uploader still needs to fill (and powers an "N of M" signal)."""
        return self.client.get_coverage(self._id)

    def missing(self, kind, field=None, limit=1000, offset=0, after_id=None):
        """Samples still lacking a derived artifact, for resumable backfill.

        kind='embedding'|'hash' (needs field=) or 'location'. Returns
        {items:[{id, filepath}], total}. Page, fill each batch (which drops those rows
        from the result), repeat until empty. Pass after_id=<last id seen> to walk
        forward by id instead, skipping samples that could not be filled.
        """
        return self.client.get_missing(self._id, kind, field=field, limit=limit, offset=offset, after_id=after_id)

    def set_values_per_sample(self, field: str, values_by_id: dict, batch_size: int = 5000, *, wait=True, timeout=1800):
        """Set values in bounded requests; completed batches survive a later failure."""
        return self._set_values_batches(
            ((sid, {field: value}) for sid, value in values_by_id.items()),
            batch_size,
            wait,
            timeout,
        )

    def set_values_per_sample_multi(self, updates_by_id: dict, batch_size: int = 5000, *, wait=True, timeout=1800):
        """Merge patches in requests of at most 5,000 samples, returning the total count.

        With wait=False, return a Job for one batch or a list of Jobs for multiple
        batches. Each batch is independently resumable; there is no cross-batch rollback.
        """
        return self._set_values_batches(iter(updates_by_id.items()), batch_size, wait, timeout)

    def _set_values_batches(self, items, batch_size, wait, timeout):
        # numbers.Integral also admits NumPy integers; bool is not a batch size.
        if not isinstance(batch_size, numbers.Integral) or isinstance(batch_size, bool) or batch_size < 1:
            raise ValueError('batch_size must be a positive integer')
        size = min(int(batch_size), 5000)
        total, jobs = 0, []
        while batch := list(islice(items, size)):
            updates = [{'sample_id': sid, 'metadata': patch} for sid, patch in batch]
            result = self.client.bulk_set_metadata(self._id, updates=updates, wait=wait, timeout=timeout)
            self._dirty = True
            if wait:
                total += result['updated_count']
            else:
                jobs.append(result)
        return total if wait else jobs[0] if len(jobs) == 1 else jobs

    def build_ann_index(self, field_name="clip", *, wait=True, timeout=3700):
        """Build the per-field HNSW index server-side (idempotent, no write lock).

        One-time per embedding field; required by ``compute_uniqueness`` /
        ``find_duplicates`` and what makes similarity search an index scan.
        Those methods call this automatically when the index is missing.
        The build is a server job; ``wait=False`` returns its Job. One index
        builds at a time on the server, so it can wait for another build first;
        ``timeout`` ends this wait, not the job (see ``Client.build_ann_index``).
        """
        return self.client.build_ann_index(self._id, field_name, wait=wait, timeout=timeout)

    def _drive_ann(self, step, field_name, label=None):
        """``_drive``, but when the ANN endpoint 409s for a missing HNSW index,
        build it server-side (one-time) and retry — instead of dead-ending SDK
        users at an operator-run script they may not be able to execute."""
        import requests

        try:
            return self._drive(step, label=label)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status != 409 or "No HNSW index" not in str(e):
                raise
            print(f"  No HNSW index for '{field_name}' yet — building it server-side (one-time; can take minutes)…")
            self.build_ann_index(field_name)
            return self._drive(step, label=label)

    @staticmethod
    def _drive(step, label=None):
        """Drive a keyset-chunked quality endpoint to completion. ``step(after_id)``
        returns {processed, last_id, done}. Returns total processed."""
        total, after_id = 0, 0
        while True:
            res = step(after_id)
            total += res.get("processed", 0)
            after_id = res.get("last_id", after_id)
            if label:
                print(f"  {label}: {total:,} processed", end="\r", flush=True)
            if res.get("done") or res.get("processed", 0) == 0:
                break
        if label:
            print()
        return total

    def _fetch_all_vectors(self, field_name: str, max_samples=None):
        """Fetch up to ``max_samples`` (sample_ids, vectors) into a preallocated
        array (only used by ``find_unique``, which is inherently in-memory). Pass
        ``max_samples=None`` for ALL (O(n^2) memory — large datasets should bound it)."""
        if _patch_tile_fields(field_name):
            # find_unique is per-sample; a patch-scale virtual name exact-matches zero rows and
            # would return an empty coreset as if it were the answer. Fail loudly instead.
            raise ValueError(
                f"'{field_name}' is a patch-scale field (data lives in per-tile fields like "
                f"{field_name}_r0c0); find_unique operates per sample. Use a single tile field, or "
                f"compute_visualization(field_name='{field_name}') to reduce all tiles jointly.",
            )
        import numpy as np

        page_size = 10000
        total = self.client.get_vectors(self._id, field_name=field_name, limit=1, offset=0).get("total", 0)
        if total == 0:
            return [], np.zeros((0, 0), dtype=np.float32)
        target = total if not max_samples else min(total, max_samples)
        if max_samples is None and total > 200000:
            print(f"  find_unique: loading ALL {total:,} vectors — O(n^2) in memory. Pass sample_size= to bound it.")
        ids: list = []
        arr, after = None, 0
        while len(ids) < target:
            items = self.client.get_vectors(self._id, field_name=field_name, limit=page_size, after_id=after).get(
                "items",
                [],
            )
            if not items:
                break
            for it in items:
                if len(ids) >= target:
                    break
                v = it["vector"]
                if arr is None:
                    arr = np.empty((target, len(v)), dtype=np.float32)
                arr[len(ids)] = v
                ids.append(it["sample_id"])
            after = items[-1]["sample_id"]  # keyset cursor
            if len(items) < page_size:
                break
        return ids, (arr[: len(ids)] if arr is not None else np.zeros((0, 0), dtype=np.float32))

    def _normalize_field(self, metadata_field):
        """Min-max normalize a metadata field to [0,1] in place (chunked, server-side)."""
        rng = self.client.quality_range(self._id, metadata_field)
        lo, hi = rng.get("min"), rng.get("max")
        if lo is None or hi is None:
            return
        span = hi - lo
        self._drive(
            lambda aid: self.client.quality_normalize(self._id, metadata_field, lo, span, aid, 50000),
            label="normalize",
        )

    def compute_uniqueness(
        self,
        field_name="clip",
        k=3,
        metadata_field="uniqueness",
        max_samples=None,
        ef_search=64,
        chunk=5000,
    ):
        """Score how unique each sample is vs its nearest neighbors, and store it.

        Higher = more unique/isolated, lower = more redundant. Computed SERVER-SIDE
        via the per-field HNSW index (mean cosine distance to the k nearest),
        min-max normalized to [0, 1], written to ``metadata[metadata_field]``. The
        work is chunked (bounded memory) and resumable; requires the field's HNSW
        index (build with scripts/build_ann_indexes.py).
        """
        if max_samples is not None:
            print("  Note: max_samples is ignored — uniqueness now scores ALL samples server-side.")
        c = self.client
        n = self._drive_ann(
            lambda aid: c.quality_uniqueness_compute(self._id, field_name, k, ef_search, aid, chunk, metadata_field),
            field_name,
            label="uniqueness",
        )
        self._normalize_field(metadata_field)
        self.refresh_stats()
        print(f"Uniqueness computed for {n} samples → metadata['{metadata_field}']")
        return {"count": n, "field": metadata_field}

    def compute_representativeness(
        self,
        field_name="clip",
        metadata_field="representativeness",
        max_samples=None,
        chunk=20000,
    ):
        """Score how representative each sample is (cosine similarity to the dataset centroid).

        Higher = closer to the 'center' of the data (typical), lower = atypical.
        Computed SERVER-SIDE (centroid = mean of unit vectors), min-max normalized
        to [0, 1], written to ``metadata[metadata_field]``. Chunked + bounded memory.
        """
        if max_samples is not None:
            print("  Note: max_samples is ignored — representativeness now scores ALL samples server-side.")
        c = self.client
        centroid = c.quality_representativeness_centroid(self._id, field_name)["centroid"]
        n = self._drive(
            lambda aid: c.quality_representativeness_compute(
                self._id,
                field_name,
                centroid,
                aid,
                chunk,
                metadata_field,
            ),
            label="representativeness",
        )
        self._normalize_field(metadata_field)
        self.refresh_stats()
        print(f"Representativeness computed for {n} samples → metadata['{metadata_field}']")
        return {"count": n, "field": metadata_field}

    def compute_hardness(self, logits_field, metadata_field="hardness"):
        """Score prediction difficulty from a per-sample logits/probabilities field.

        Reads ``metadata[logits_field]`` (a list of class logits or probabilities)
        and writes a hardness score in [0, 1] = normalized softmax entropy
        (1 = maximally uncertain). Samples missing the field are skipped. Requires
        you to have stored model outputs per sample — Freedom Ridge does not run
        inference itself.
        """
        import math

        import numpy as np

        values = {}
        for sample in self.iter_samples(progress=True):
            logits = sample.metadata.get(logits_field)
            if not isinstance(logits, (list, tuple)) or len(logits) < 2:
                continue
            a = np.asarray(logits, dtype=np.float64)
            # If already a probability distribution, use it directly; otherwise
            # treat as logits and softmax. (Avoids double-softmaxing probs.)
            if a.min() >= 0 and abs(float(a.sum()) - 1.0) < 1e-3:
                p = np.clip(a, 1e-12, 1.0)
            else:
                e = np.exp(a - a.max())
                p = np.clip(e / e.sum(), 1e-12, 1.0)
            ent = float(-np.sum(p * np.log(p)))
            values[sample.id] = ent / math.log(len(p))

        if values:
            self.set_values_per_sample(metadata_field, values)
            self.refresh_stats()
        print(f"Hardness computed for {len(values)} samples → metadata['{metadata_field}']")
        return {"count": len(values), "field": metadata_field}

    def find_unique(self, count, field_name="clip", sample_size=200000, max_samples=None):
        """Select ``count`` maximally-distinct samples (a coreset) via farthest-point sampling.

        Returns the chosen sample IDs — a diverse subset, useful for choosing what
        to label first. APPROXIMATE-BY-SAMPLE: farthest-point sampling can't use the
        ANN index, so it runs client-side over up to ``sample_size`` vectors (default
        200k, mirroring compute_visualization's fit). Pass ``sample_size=-1`` for ALL
        (O(n^2) time/memory — slow on large datasets). Deterministic.
        """
        import numpy as np

        if max_samples is not None:  # back-compat alias
            sample_size = max_samples
        limit = None if sample_size in (-1, 0) else sample_size
        ids, X = self._fetch_all_vectors(field_name, limit)
        n = len(ids)
        if count >= n:
            if count > n:
                print(f"  find_unique: requested {count} but only {n} samples available; returning all.")
            return list(ids)

        Xn = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-12)
        chosen = [0]
        min_d = 1.0 - Xn @ Xn[0]  # cosine distance to the first pick
        min_d[0] = -1.0
        for _ in range(count - 1):
            nxt = int(np.argmax(min_d))
            chosen.append(nxt)
            min_d = np.minimum(min_d, 1.0 - Xn @ Xn[nxt])
            min_d[nxt] = -1.0
        return [ids[i] for i in chosen]

    def find_duplicates(
        self,
        field_name="clip",
        thresh=0.04,
        max_samples=None,
        k=20,
        ef_search=64,
        chunk=5000,
        group_field="emb_dup_group",
    ):
        """Find near-duplicate samples by embedding cosine distance.

        Groups samples whose cosine distance is <= ``thresh`` (connected components).
        Computed SERVER-SIDE via the per-field HNSW index (top-k radius pairs +
        union-find), writing the group id to ``metadata[group_field]``. Returns a
        list of groups, each a sorted list of sample IDs (size >= 2). Chunked +
        bounded memory; requires the field's HNSW index. Use ``duplicates_view``
        to browse. (``k`` bounds neighbours per sample; raise for very dense dups.)
        """
        import secrets

        if max_samples is not None:
            print("  Note: max_samples is ignored — duplicates are computed over ALL samples server-side.")
        c = self.client
        token = secrets.token_hex(16)
        self._drive_ann(
            lambda aid: c.quality_duplicates_compute(self._id, field_name, thresh, k, ef_search, aid, chunk, token),
            field_name,
            label="scanning",
        )
        fin = c.quality_duplicates_finalize(self._id, token, group_field)
        groups: list = []
        offset, limit = 0, 200
        while True:
            page = c.quality_duplicates_groups(self._id, group_field, limit, offset)
            batch = page.get("groups", [])
            groups.extend(sorted(g["sample_ids"]) for g in batch)
            if len(batch) < limit:
                break
            offset += limit
        print(
            f"Found {fin.get('total_groups', len(groups))} duplicate groups "
            f"({fin.get('total_duplicate_samples', 0)} samples) → metadata['{group_field}']",
        )
        return groups

    def compute_content_hashes(self, field_name="md5", image_loader=None, batch_size=100):
        """Compute an exact content hash (MD5 of decoded RGB pixels) per sample.

        Stored as a hash field so ``find_exact_duplicates()`` (and the hash
        duplicate tools) can find pixel-identical images. Being pixel-based, it
        ignores file-format / re-compression differences.
        """
        import hashlib

        return self._compute_hashes(
            image_loader,
            {field_name: lambda img: hashlib.md5(img.tobytes()).hexdigest()},
            batch_size,
            False,
        )

    def find_duplicate_hashes(self, field_name, limit=50, offset=0, filters=None):
        """Find groups of exact-duplicate images by a stored hash field."""
        return self.client.find_hash_duplicates(self._id, field_name, limit=limit, offset=offset, filters=filters)

    def find_exact_duplicates(self, field_name="md5", limit=50, offset=0):
        """Find pixel-identical duplicate groups (run ``compute_content_hashes`` first)."""
        return self.client.find_hash_duplicates(self._id, field_name, limit=limit, offset=offset)

    def sample_duplicates(self, sample_id, field_name="_any"):
        """Exact duplicates of one sample (samples sharing an identical hash).

        ``field_name``: a specific hash field, ``"_any"`` (match on >=1 of the
        sample's hash fields), or ``"_all"`` (match on every hash field it has).
        Returns ``{"sample_ids": [...], "field_name": ...}``; the sample itself
        is included.
        """
        return self.client.sample_duplicates(self._id, sample_id, field_name=field_name)

    def duplicates_view(self, groups, keep_first=True):
        """Build a view over the duplicate samples from ``find_duplicates`` groups.

        Args:
            groups: list of sample-ID groups (from ``find_duplicates``).
            keep_first: if True, exclude the first member of each group (the
                'representative'), so the view holds only the redundant copies.

        Returns a DatasetView you can iterate, tag, or delete from.
        """
        ids = []
        for g in groups:
            ids.extend(g[1:] if keep_first else g)
        view = DatasetView(self)
        view._filters = {"field": "id", "operator": "in", "value": ids}
        return view

    # =========================================================================
    # EMBEDDING CONCEPTS (declutter: exclude / rank by "images like this")
    # =========================================================================

    def create_concept(
        self,
        name,
        seed_ids=None,
        field="clip",
        kind="seed",
        neg_ids=None,
        prompt=None,
        weight=None,
        bias=0.0,
        threshold=None,
        *,
        wait=True,
        timeout=1800,
    ):
        """Create an embedding concept — a linear direction w → a calibrated [0,1] score per
        sample. ``kind='seed'`` averages ``seed_ids``; ``kind='probe'`` fits a logistic boundary
        on ``seed_ids`` (positives) vs ``neg_ids`` or a random background; ``prompt=`` makes a
        text concept from a natural-language description (kind is set automatically). Advanced:
        pass a raw ``weight``. Apply it with the ``concept_exclude`` filter operator.
        ``threshold=None`` lets the server derive the default from the score range.
        Scoring is a server job; ``wait=False`` returns its Job."""
        if prompt is not None and kind == "seed" and seed_ids is None:
            kind = "text"
        return self.client.create_concept(
            self._id,
            name,
            seed_ids=seed_ids,
            embedding_field=field,
            kind=kind,
            neg_ids=neg_ids,
            prompt=prompt,
            weight=weight,
            bias=bias,
            threshold=threshold,
            wait=wait,
            timeout=timeout,
        )

    def concepts(self):
        """List the concepts saved on this dataset."""
        return self.client.list_concepts(self._id)

    def concept_preview(self, concept_id, op=">", threshold=0.5):
        """How many samples pass ``score <op> threshold`` for a concept (slider tuning)."""
        return self.client.concept_preview(self._id, concept_id, op=op, threshold=threshold)

    def rescore_concept(self, concept_id, full=True, *, wait=True, timeout=1800):
        """Rescore a concept (full rebuild, or incremental for new/replaced/removed vectors)."""
        return self.client.rescore_concept(self._id, concept_id, full=full, wait=wait, timeout=timeout)

    def refine_concept(
        self,
        concept_id,
        keep_ids=None,
        exclude_ids=None,
        threshold=None,
        self_train=False,
        *,
        wait=True,
        timeout=1800,
    ):
        """Active-learning refine from boundary corrections: ``keep_ids`` become negatives
        ("don't exclude"), ``exclude_ids`` become positives ("exclude / more like this"). The
        concept becomes a weighted probe and is rescored. Pass the current ``threshold`` to
        preserve the cut level; ``self_train=True`` also weakly-labels the current split."""
        return self.client.refine_concept(
            self._id,
            concept_id,
            keep_ids=keep_ids,
            exclude_ids=exclude_ids,
            threshold=threshold,
            self_train=self_train,
            wait=wait,
            timeout=timeout,
        )

    def rebuild_concept(self, concept_id, seed_ids=None, weight=None, threshold=None, *, wait=True, timeout=1800):
        """Overwrite-in-place: regenerate w from new seeds/weight (full rescore), or retune
        the saved threshold only."""
        return self.client.rebuild_concept(
            self._id,
            concept_id,
            seed_ids=seed_ids,
            weight=weight,
            threshold=threshold,
            wait=wait,
            timeout=timeout,
        )

    def delete_concept(self, concept_id):
        """Delete a concept (its materialized scores cascade-delete)."""
        return self.client.delete_concept(self._id, concept_id)

    # =========================================================================
    # IMPORT / EXPORT (standard CV formats)
    # =========================================================================

    def import_coco(self, images_dir, annotations_json, label_field="ground_truth", on_duplicate="skip"):
        """Import COCO-format detections into this dataset (typed Detections)."""
        from .io import import_coco

        return import_coco(self, images_dir, annotations_json, label_field=label_field, on_duplicate=on_duplicate)

    def import_yolo(self, images_dir, labels_dir, classes, label_field="ground_truth", on_duplicate="skip"):
        """Import YOLO-format detections (``classes`` is the ordered class-name list)."""
        from .io import import_yolo

        return import_yolo(self, images_dir, labels_dir, classes, label_field=label_field, on_duplicate=on_duplicate)

    def import_voc(self, images_dir, annotations_dir, label_field="ground_truth", on_duplicate="skip"):
        """Import Pascal VOC detections (per-image XML)."""
        from .io import import_voc

        return import_voc(self, images_dir, annotations_dir, label_field=label_field, on_duplicate=on_duplicate)

    def import_classification_dir(self, root, label_field="ground_truth", on_duplicate="skip"):
        """Import an ImageNet-style ``root/<class>/*.jpg`` tree as Classifications."""
        from .io import import_classification_dir

        return import_classification_dir(self, root, label_field=label_field, on_duplicate=on_duplicate)

    def export(self, export_dir, format="coco", label_field="ground_truth"):
        """Export this dataset's detections to ``format`` ('coco' or 'yolo').

        Works on a filtered view too — call ``view.export(...)`` to export a subset.
        """
        from .io import export

        return export(self, export_dir, format=format, label_field=label_field)

    # =========================================================================
    # EVALUATION
    # =========================================================================

    def evaluate_classifications(self, pred_field, gt_field, eval_key="eval", classes=None):
        """Evaluate single-label classifications (pred vs ground-truth fields).

        Stores ``metadata[eval_key]`` = "correct"/"incorrect" per sample; returns
        a report with accuracy and a confusion matrix (rows=GT, cols=pred).
        """
        from .evaluation import evaluate_classifications

        return evaluate_classifications(self, pred_field, gt_field, eval_key=eval_key, classes=classes)

    def evaluate_detections(self, pred_field, gt_field, eval_key="eval", iou=0.5, classes=None):
        """Evaluate object detections at a given IoU threshold (greedy matching).

        Stores per-sample ``metadata[eval_key + "_tp"/"_fp"/"_fn"]`` counts;
        returns precision/recall, per-class AP, and mAP.
        """
        from .evaluation import evaluate_detections

        return evaluate_detections(self, pred_field, gt_field, eval_key=eval_key, iou=iou, classes=classes)

    def evaluate_segmentations(self, pred_field, gt_field, eval_key="eval", image_loader=None):
        """Evaluate semantic-segmentation index masks (pixel value = class id).

        Stores per-sample pixel accuracy + mIoU; returns dataset-wide means.
        """
        from .evaluation import evaluate_segmentations

        return evaluate_segmentations(self, pred_field, gt_field, eval_key=eval_key, image_loader=image_loader)

    # =========================================================================
    # PATCHES & LABEL ANALYSIS
    # =========================================================================

    def to_patches(self, label_field, dest_name, patches_dir, image_loader=None, on_duplicate="skip"):
        """Explode each detection in ``label_field`` into its own cropped-image sample.

        Crops every detection's bbox, writes crop PNGs under ``patches_dir``, and
        creates (or loads) a new dataset ``dest_name`` whose samples are the crops,
        each carrying ``{parent_id, parent_filepath, label, confidence, bbox}`` in
        metadata (and the class as a tag). Returns the new Dataset — browsable in
        the grid like any other.

        For the crops to be servable, put ``patches_dir`` under FRIDGE_DATA_ROOT
        (local serving), or upload them and copy the new dataset into another with the
        uploaded paths: ``other.add_samples_from(patches, path_prefixes={patches_dir: "s3://bucket/patches"})``
        (a sample's own path can't be changed).
        """
        import os

        from .evaluation import _as_list

        if image_loader is None:
            image_loader = _default_s3_image_loader()
        os.makedirs(patches_dir, exist_ok=True)

        patch_samples = []
        made = 0
        for sample in self.iter_samples(progress=True):
            dets = _as_list(sample.metadata.get(label_field))
            if not dets:
                continue
            try:
                img = image_loader(sample.filepath)
            except Exception:
                continue
            W, H = img.size
            for i, det in enumerate(dets):
                bbox = det.get("bbox")
                if not bbox or len(bbox) != 4:
                    continue
                x, y, w, h = bbox
                # Match the frontend/labels convention: values <= 2 are normalized.
                if max(x, y, w, h) <= 2.0:  # normalized → pixels
                    x, y, w, h = x * W, y * H, w * W, h * H
                crop = img.crop((int(x), int(y), int(x + w), int(y + h)))
                if crop.width < 1 or crop.height < 1:
                    continue
                path = os.path.join(patches_dir, f"{sample.id}_{i}.png")
                crop.save(path)
                label = det.get("label")
                patch_samples.append(
                    Sample(
                        filepath=path,
                        metadata={
                            "parent_id": sample.id,
                            "parent_filepath": sample.filepath,
                            "label": label,
                            "confidence": det.get("confidence"),
                            "bbox": list(bbox),
                        },
                        tags=[label] if label else [],
                        location=sample.location,  # inherit the parent's geolocation
                    ),
                )
                made += 1

        # A new crop dataset is as visible as its source, at its everyone level; an existing one keeps its own settings.
        info = self._info or {}
        dest = Dataset(dest_name, is_global=bool(info.get("is_global")), everyone_level=info.get("everyone_level"))
        if patch_samples:
            dest.add_samples(patch_samples, on_duplicate=on_duplicate)
        print(f"to_patches: cropped {made} detections into dataset '{dest_name}'")
        return dest

    def compute_mistakenness(self, pred_field, gt_field, metadata_field="mistakenness"):
        """Estimate likely label errors by comparing confident predictions to ground truth.

        For each sample, if the top prediction's label disagrees with the
        ground-truth label, mistakenness = the prediction's confidence (a
        confident disagreement suggests the ground truth may be wrong); agreement
        scores 0. Stored per-sample in ``metadata[metadata_field]`` — sort
        descending to surface the most likely annotation errors to review.
        """
        from .evaluation import _as_list, _top_label

        values = {}
        for sample in self.iter_samples(progress=True):
            preds = _as_list(sample.metadata.get(pred_field))
            gt = _top_label(sample.metadata.get(gt_field))
            if not preds or gt is None:
                continue
            best = max(preds, key=lambda d: d.get("confidence", 0.0))
            conf = float(best.get("confidence", 0.0))
            values[sample.id] = conf if best.get("label") != gt else 0.0

        if values:
            self.set_values_per_sample(metadata_field, values)
            self.refresh_stats()
        print(f"Mistakenness computed for {len(values)} samples → metadata['{metadata_field}']")
        return {"count": len(values), "field": metadata_field}

    def compute_leaky_splits(self, split_field, field_name="clip", thresh=0.04, max_samples=None):
        """Find likely train/test leaks: near-duplicate samples in DIFFERENT splits.

        Uses embedding near-duplicate groups (``find_duplicates``) and flags any
        group whose members span more than one distinct ``split_field`` value.
        Returns ``{"groups": [...], "leaked_ids": [...]}`` where each group is
        ``{"sample_ids": [...], "splits": {id: split_value}}``.
        """
        groups = self.find_duplicates(field_name=field_name, thresh=thresh, max_samples=max_samples)
        ids = [sid for g in groups for sid in g]
        if not ids:
            return {"groups": [], "leaked_ids": []}

        # One query to fetch the split value for every grouped sample.
        resp = self.client.query_samples(
            self._id,
            limit=len(ids),
            filters={"field": "id", "operator": "in", "value": ids},
        )
        split_by_id = {item["id"]: (item.get("metadata") or {}).get(split_field) for item in resp.get("items", [])}

        leaky_groups, leaked_ids = [], []
        for g in groups:
            splits = {sid: split_by_id.get(sid) for sid in g}
            if len({v for v in splits.values() if v is not None}) > 1:
                leaky_groups.append({"sample_ids": g, "splits": splits})
                leaked_ids.extend(g)

        print(f"Leaky splits: {len(leaky_groups)} cross-split duplicate groups ({len(leaked_ids)} samples)")
        return {"groups": leaky_groups, "leaked_ids": leaked_ids}
