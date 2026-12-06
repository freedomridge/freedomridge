"""Typed label classes for Freedom Ridge samples.

These are thin, ergonomic wrappers over the metadata conventions the Freedom Ridge
frontend already renders and the backend already discovers/filters. Crucially,
each label **is** a plain JSON type (a ``dict`` or ``list`` subclass), so it is
natively JSON-serializable, uploads with ``add_samples`` exactly like a hand-built
dict, and renders in the grid/modal with zero conversion — while giving you
attribute access, stable ids, and conversions.

Conventions (what the frontend's ``detectLabelType`` recognizes):

- Detections:    a LIST of ``{"label", "bbox", "confidence"?, "attributes"?}``
- Classification: a dict ``{"label", "confidence"?, "attributes"?}``
- Classifications: a LIST of those dicts
- Polylines:     a LIST of ``{"label", "points"|"paths", "closed", ...}``
- Keypoints:     a LIST of ``{"label"?, "points": [[x,y], ...], "confidence"?}``
- Segmentation:  a dict ``{"maskPath", "labels"?}``
- InstanceMasks: a LIST of ``{"maskPath", "label", "id", "pixel_value"?, ...}``
- Heatmap:       a dict ``{"type": "heatmap", "map_path", "range", "colormap"?}``

Example:
    from fridge import Sample, Detection, Detections

    sample = Sample("/img.jpg")
    sample.predictions = Detections([
        Detection("car", bbox=[0.1, 0.2, 0.3, 0.4], confidence=0.92),
        Detection("person", bbox=[0.5, 0.1, 0.1, 0.3], confidence=0.71),
    ])
    dataset.add_samples([sample])   # uploads + renders, no conversion needed

Note: these are construction/serialization helpers. When you read samples back
(iter_samples, views, eval, export), labels come back as plain dicts/lists — the
typed wrappers (and ``.area`` etc.) are not reconstructed; access values by key.
"""

from __future__ import annotations

import numbers
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _new_id() -> str:
    """Short unique id for a label object (selection / evaluation bookkeeping).

    Generated per construction (uuid4), so re-running an ingest produces new ids;
    pass ``id=`` explicitly if you need reproducible ids.
    """
    return uuid.uuid4().hex[:24]


class _LabelDict(dict):
    """A dict that also supports attribute access (``det.label``)."""

    _is_fridge_label = True

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __delattr__(self, name: str) -> None:
        try:
            del self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def to_dict(self) -> dict:
        return dict(self)


class _LabelList(list):
    """A list of label dicts (e.g. a Detections field)."""

    _is_fridge_label = True

    def to_list(self) -> list:
        return list(self)


# =============================================================================
# Cuboids
# =============================================================================


class Cuboid(_LabelDict):
    """A 3D box with geometric centre and [length, width, height] in metres.

    Camera axes are x right, y down, z forward (yaw about y); LiDAR axes are
    x forward, y left, z up (yaw about z). Zero yaw heads along +x.
    """

    def __init__(
        self,
        label,
        center,
        size,
        yaw,
        frame='camera',
        confidence=None,
        truncated=None,
        occluded=None,
        alpha=None,
        id=None,
        **attributes,
    ):
        from .geometry3d import finite_vector

        center = finite_vector(center, 3, 'center')
        size = finite_vector(size, 3, 'size')
        yaw = finite_vector([yaw], 1, 'yaw')[0]
        if any(v <= 0 for v in size):
            raise ValueError('size must be positive')
        if frame not in ('camera', 'lidar'):
            raise ValueError('frame must be camera or lidar')
        super().__init__(
            _type='cuboid',
            id=id or _new_id(),
            label=label,
            center=center,
            size=size,
            yaw=yaw,
            frame=frame,
        )
        for key, value in dict(confidence=confidence, truncated=truncated, occluded=occluded, alpha=alpha).items():
            if value is not None:
                self[key] = value
        if attributes:
            self['attributes'] = attributes

    @classmethod
    def from_kitti(cls, line, image_size):
        """Convert one KITTI label line (bottom centre) to a camera-frame cuboid.

        Retains the normalized annotated 2D box and benchmark difficulty as
        attributes. DontCare regions have no valid cuboid and must stay 2D.
        """
        from .geometry3d import finite_vector

        fields = line.split()
        if len(fields) not in (15, 16) or fields[0] == 'DontCare':
            raise ValueError('Expected a non-DontCare KITTI 3D label line (15 or 16 fields)')
        truncated, occluded, alpha, x1, y1, x2, y2, h, w, length, x, y, z, yaw = finite_vector(
            fields[1:15],
            14,
            'KITTI label',
        )
        iw, ih = finite_vector(image_size, 2, 'image_size')
        if iw <= 0 or ih <= 0:
            raise ValueError('image_size must be positive')
        difficulty = 'unrated'
        for name, min_height, max_occluded, max_truncated in (
            ('easy', 40, 0, 0.15),
            ('moderate', 25, 1, 0.3),
            ('hard', 25, 2, 0.5),
        ):
            if y2 - y1 > min_height and occluded <= max_occluded and truncated <= max_truncated:
                difficulty = name
                break
        return cls(
            fields[0],
            [x, y - h / 2, z],
            [length, w, h],
            yaw,
            confidence=float(fields[15]) if len(fields) == 16 else None,
            truncated=truncated,
            occluded=int(occluded),
            alpha=alpha,
            bbox_2d=[x1 / iw, y1 / ih, (x2 - x1) / iw, (y2 - y1) / ih],
            difficulty=difficulty,
        )

    def corners(self):
        """Return the eight corners in this cuboid's frame."""
        from .geometry3d import cuboid_corners

        return cuboid_corners(self)


class Cuboids(_LabelList):
    """A list of :class:`Cuboid` labels for one sample field."""

    def __init__(self, cuboids: Optional[Sequence[dict]] = None):
        super().__init__(cuboids or [])


# =============================================================================
# Detections
# =============================================================================


class Detection(_LabelDict):
    """A single object detection.

    Args:
        label: class label.
        bbox: ``[x, y, width, height]`` (top-left + size). Normalized to [0, 1]
            or pixel coordinates — the frontend auto-detects (values > 2 ⇒ pixels).
        confidence: optional model confidence.
        index: optional integer instance index (for tracking).
        id: optional stable id (auto-generated if omitted).
        mask_path: optional path of this box's mask, a picture of the whole image (stored as ``maskPath``): the app
            draws it with its box (docs/SDK.md, "Masks").
        **attributes: any extra per-object attributes (stored under "attributes").
    """

    def __init__(
        self,
        label: str,
        bbox,
        confidence: Optional[float] = None,
        index: Optional[int] = None,
        id: Optional[str] = None,
        mask_path: Optional[str] = None,
        **attributes: Any,
    ):
        if isinstance(bbox, dict):  # accept {x, y, width, height}
            bbox = [bbox["x"], bbox["y"], bbox["width"], bbox["height"]]
        bbox = list(bbox)
        if len(bbox) != 4:
            raise ValueError("bbox must be [x, y, width, height] (4 values)")
        d: Dict[str, Any] = {"label": label, "bbox": bbox, "id": id or _new_id()}
        if confidence is not None:
            d["confidence"] = confidence
        if index is not None:
            d["index"] = index
        if mask_path is not None:
            d["maskPath"] = mask_path
        if attributes:
            d["attributes"] = attributes
        super().__init__(d)

    @property
    def area(self) -> float:
        """Bounding-box area in the bbox's own units (normalized or pixels)."""
        _, _, w, h = self["bbox"]
        return float(w) * float(h)


class Detections(_LabelList):
    """A list of :class:`Detection` for one sample field."""

    def __init__(self, detections: Optional[Sequence[dict]] = None):
        super().__init__(detections or [])


# =============================================================================
# Classifications
# =============================================================================


class Classification(_LabelDict):
    """A single classification label."""

    def __init__(self, label: str, confidence: Optional[float] = None, id: Optional[str] = None, **attributes: Any):
        d: Dict[str, Any] = {"label": label, "id": id or _new_id()}
        if confidence is not None:
            d["confidence"] = confidence
        if attributes:
            d["attributes"] = attributes
        super().__init__(d)


class Classifications(_LabelList):
    """A list of :class:`Classification` (multi-label classification)."""

    def __init__(self, classifications: Optional[Sequence[dict]] = None):
        super().__init__(classifications or [])


# =============================================================================
# Polylines / Polygons
# =============================================================================


class Polyline(_LabelDict):
    """A polyline or polygon.

    Provide EITHER ``points`` (a single ring: ``[[x, y], ...]``) OR ``paths``
    (multiple rings for holes: ``[[[x, y], ...], ...]``). Coordinates are
    normalized [0, 1] or pixel.

    Args:
        label: class label.
        points: single ring of ``[x, y]`` vertices.
        paths: multiple rings (exterior + holes).
        closed: whether the shape is closed (True = polygon, False = open line).
        filled: whether to fill the shape (polygon) vs draw a line only.
        id: optional stable id.
        **attributes: extra per-object attributes.
    """

    def __init__(
        self,
        label: str,
        points: Optional[Sequence[Sequence[float]]] = None,
        paths: Optional[Sequence[Sequence[Sequence[float]]]] = None,
        closed: bool = False,
        filled: bool = False,
        id: Optional[str] = None,
        **attributes: Any,
    ):
        if points is None and paths is None:
            raise ValueError("Polyline requires either `points` or `paths`")
        d: Dict[str, Any] = {"label": label, "closed": closed, "filled": filled, "id": id or _new_id()}
        if points is not None:
            d["points"] = [list(p) for p in points]
        if paths is not None:
            d["paths"] = [[list(p) for p in ring] for ring in paths]
        if attributes:
            d["attributes"] = attributes
        super().__init__(d)


class Polylines(_LabelList):
    """A list of :class:`Polyline`."""

    def __init__(self, polylines: Optional[Sequence[dict]] = None):
        super().__init__(polylines or [])


# Polygon is a shorthand for a closed, filled Polyline.
def Polygon(label: str, points=None, paths=None, id: Optional[str] = None, **attributes: Any) -> Polyline:
    """A closed, filled :class:`Polyline`."""
    return Polyline(label, points=points, paths=paths, closed=True, filled=True, id=id, **attributes)


# =============================================================================
# Keypoints
# =============================================================================


class Keypoint(_LabelDict):
    """A set of keypoints for one object (e.g. a pose skeleton).

    Args:
        points: ``[[x, y], ...]`` keypoint coordinates (normalized or pixel).
        label: optional object label.
        confidence: optional per-object or per-point confidence (scalar or list).
        id: optional stable id.
        **attributes: extra attributes.
    """

    def __init__(
        self,
        points: Sequence[Sequence[float]],
        label: Optional[str] = None,
        confidence: Optional[Any] = None,
        id: Optional[str] = None,
        **attributes: Any,
    ):
        # The "_type" marker lets the frontend disambiguate keypoints from
        # polygons (both carry a "points" array).
        d: Dict[str, Any] = {"_type": "keypoints", "points": [list(p) for p in points], "id": id or _new_id()}
        if label is not None:
            d["label"] = label
        if confidence is not None:
            d["confidence"] = confidence
        if attributes:
            d["attributes"] = attributes
        super().__init__(d)


class Keypoints(_LabelList):
    """A list of :class:`Keypoint`."""

    def __init__(self, keypoints: Optional[Sequence[dict]] = None):
        super().__init__(keypoints or [])


# =============================================================================
# Segmentation / Heatmap (mask & overlay conventions)
# =============================================================================


class Segmentation(_LabelDict):
    """A semantic-segmentation mask stored on disk (s3:// or local path).

    Args:
        mask_path: path to the mask PNG (stored as the ``maskPath`` key the
            frontend expects).
        labels: optional list of class names present in the mask.
        mask_targets: optional ``{pixel_or_hex: class_name}`` mapping.
    """

    def __init__(
        self,
        mask_path: str,
        labels: Optional[List[str]] = None,
        mask_targets: Optional[Dict[Any, str]] = None,
    ):
        d: Dict[str, Any] = {"maskPath": mask_path}
        if labels is not None:
            d["labels"] = list(labels)
        if mask_targets is not None:
            d["mask_targets"] = mask_targets
        super().__init__(d)


def _whole_number(value: Any) -> bool:
    """A number whose value is whole (an int, a NumPy integer, 3.0), never a bool."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return False
    return isinstance(value, numbers.Integral) or float(value).is_integer()


class InstanceMask(_LabelDict):
    """One mask of a list of instance masks (an :class:`InstanceMasks` field), each with its label.

    Args:
        mask_path: path of the mask's picture (``s3://`` through a storage configuration, under ``FRIDGE_DATA_ROOT``,
            or ``http(s)://``), stored as the ``maskPath`` key. The picture covers the whole image at any size: it is
            stretched to the image.
        label: class label.
        id: stable id, text or a whole number, different for every mask of the list (auto-generated if omitted): the
            app asks for the mask's file by it.
        detection_id: optional ``id`` of a box in a box field of the same sample.
        confidence: optional model confidence.
        pixel_value: optional whole number from 1 to 255 when several masks share one 8-bit gray picture (packed):
            this mask is the pixels of that number. Without it, the whole picture is the mask: every pixel that is not
            transparent and not black.
        **attributes: any extra attributes (stored under "attributes").

    Raises:
        ValueError: for an ``id`` that is neither text nor a whole number, or a ``pixel_value`` that is no whole
            number from 1 to 255 (a ``bool`` is neither; ``3.0`` is 3): masks the app would mark as ones it cannot
            draw.
    """

    def __init__(
        self,
        mask_path: str,
        label: str,
        id: Optional[Any] = None,
        detection_id: Optional[Any] = None,
        confidence: Optional[float] = None,
        pixel_value: Optional[int] = None,
        **attributes: Any,
    ):
        if id is not None and not isinstance(id, str) and not _whole_number(id):
            raise ValueError(f"id must be text or a whole number, not {id!r}: the app finds a mask's file by its id")
        if pixel_value is not None and not (_whole_number(pixel_value) and 1 <= pixel_value <= 255):
            raise ValueError(
                f"pixel_value must be a whole number from 1 to 255, not {pixel_value!r}: the number of this mask's "
                "pixels in a picture it shares with other masks",
            )
        d: Dict[str, Any] = {"maskPath": mask_path, "label": label, "id": _new_id() if id is None else id}
        for key, value in dict(detection_id=detection_id, confidence=confidence, pixel_value=pixel_value).items():
            if value is not None:
                d[key] = value
        if attributes:
            d["attributes"] = attributes
        super().__init__(d)


class InstanceMasks(_LabelList):
    """A list of :class:`InstanceMask` for one sample field: the app lists, colours and draws each by its label."""

    def __init__(self, masks: Optional[Sequence[dict]] = None):
        super().__init__(masks or [])


class Heatmap(_LabelDict):
    """A heatmap overlay (single-channel PNG colormapped over the image).

    Mirrors ``Sample.add_heatmap``. ``range`` order is meaningful — ``(100, 0)``
    inverts the colormap.
    """

    def __init__(self, map_path: str, range: Tuple[float, float], colormap: Optional[str] = None):
        if len(range) != 2:
            raise ValueError("range must be (start, end)")
        try:
            start, end = float(range[0]), float(range[1])
        except (TypeError, ValueError):
            raise ValueError("range must be two numbers (start, end)")
        if start == end:
            raise ValueError("range start and end must differ")
        d: Dict[str, Any] = {"type": "heatmap", "map_path": map_path, "range": [start, end]}
        if colormap:
            d["colormap"] = colormap
        super().__init__(d)


class ClassProbabilities(_LabelDict):
    """A segmentation model's class probabilities per pixel, drawn as one class per pixel with a rule.

    The file is one 8-bit grayscale PNG with the classes side by side: ``classes`` planes of w × h, class k in
    columns ``k*w`` to ``(k+1)*w``, each value ``round(probability * 255)``. Its size may differ from the image's; it
    is scaled to fit, as masks are. The app turns each pixel into a class with the field's rule
    (:func:`argmax_rule` unless ``dataset.set_default_rule`` sets another) and draws it in the field's class
    colours (``dataset.set_field_classes``). Class 0 is never drawn, as in index masks.

    Args:
        prob_path: path to the PNG (``s3://`` through a storage configuration, or under ``FRIDGE_DATA_ROOT``).
        classes: the number of classes, N.
    """

    def __init__(self, prob_path: str, classes: int):
        # numbers.Integral: an array's shape element (a NumPy integer) counts too.
        if isinstance(classes, bool) or not isinstance(classes, numbers.Integral) or not 2 <= classes <= 256:
            raise ValueError("classes must be a number of classes from 2 to 256")
        super().__init__({"type": "class_probabilities", "probPath": prob_path, "classes": int(classes)})


def argmax_rule() -> dict:
    """The rule that gives each pixel its most probable class: what a field shows without a default rule."""
    return {"type": "argmax"}


def threshold_rule(thresholds: Sequence[Tuple[int, float]], fallback: Optional[int] = None) -> dict:
    """Per-class thresholds in order of precedence: a pixel takes the first class whose probability is at least its
    threshold, and ``fallback`` when none passes (None draws nothing).

    ``thresholds`` is ``[(class, min), ...]`` with ``min`` from 0 to 1. For a threshold on a group of classes'
    summed probability, give the rule as a dict: ``{"classes": [1, 2], "min": 0.5, "class": 1}`` in ``rules``.
    """
    return {
        "type": "rules",
        "rules": [
            {"classes": [int(index)], "min": float(minimum), "class": int(index)} for index, minimum in thresholds
        ],
        "fallback": fallback,
    }


__all__ = [
    "Cuboid",
    "Cuboids",
    "Detection",
    "Detections",
    "Classification",
    "Classifications",
    "Polyline",
    "Polylines",
    "Polygon",
    "Keypoint",
    "Keypoints",
    "Segmentation",
    "InstanceMask",
    "InstanceMasks",
    "Heatmap",
    "ClassProbabilities",
    "argmax_rule",
    "threshold_rule",
]
