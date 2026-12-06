from .core.client import FieldTypeError, IncompatibleServerError, StaleLassoWarning, connect, get_client
from .core.dataset import COMPUTED_FIELD_DESCRIPTIONS, Dataset, compute_image_metrics
from .core.geometry3d import Calibration
from .core.job import Job, JobCancelled, JobError, JobFailed, JobTimeout
from .core.labels import (
    Classification,
    Classifications,
    ClassProbabilities,
    Cuboid,
    Cuboids,
    Detection,
    Detections,
    Heatmap,
    InstanceMask,
    InstanceMasks,
    Keypoint,
    Keypoints,
    Polygon,
    Polyline,
    Polylines,
    Segmentation,
    argmax_rule,
    threshold_rule,
)
from .core.objects import objects_from_cuboids
from .core.patches import (
    PATCH_CROP_VERSION,
    PATCH_MODEL_ID,
    PATCH_MODEL_REVISION,
    compute_image_patch_vectors,
    load_patch_model,
)
from .core.sample import Sample
from .core.version_view import VersionReadOnlyError, VersionView
from .core.view import (
    Condition,
    DatasetView,
    F,
    FieldExpression,
    SampleQuery,
    geo_near,
    geo_within,
    match_elements,
)

__all__ = [
    # Connection
    'connect',
    'get_client',
    'IncompatibleServerError',
    'StaleLassoWarning',
    'FieldTypeError',
    # Core classes
    'Dataset',
    'Sample',
    'DatasetView',
    'VersionView',
    'VersionReadOnlyError',
    'Job',
    'JobError',
    'JobFailed',
    'JobCancelled',
    'JobTimeout',
    # Image metrics
    'compute_image_metrics',
    'COMPUTED_FIELD_DESCRIPTIONS',
    'compute_image_patch_vectors',
    'load_patch_model',
    'PATCH_MODEL_ID',
    'PATCH_MODEL_REVISION',
    'PATCH_CROP_VERSION',
    # Query building
    'SampleQuery',
    'Condition',
    'FieldExpression',
    'F',
    'match_elements',
    'geo_near',
    'geo_within',
    # Label types
    'Cuboid',
    'Cuboids',
    'Calibration',
    'objects_from_cuboids',
    'Detection',
    'Detections',
    'Classification',
    'Classifications',
    'Polyline',
    'Polylines',
    'Polygon',
    'Keypoint',
    'Keypoints',
    'Segmentation',
    'InstanceMask',
    'InstanceMasks',
    'Heatmap',
    'ClassProbabilities',
    'argmax_rule',
    'threshold_rule',
]
