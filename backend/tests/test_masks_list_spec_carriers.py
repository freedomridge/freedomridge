"""What carries a masks list, and a box field's boxes with masks (contract g13, rules 6.2 and 6.3), tested where a user
meets it: the HTTP API signed in with real API tokens and the SDK driven as a script drives it, its requests served by
the app (the region tests' world: a database of its own per test). Written from the contract, not from the code.

6.3 asks one test each "where a test of the single mask exists today": a version (test_snapshot_postgres.py holds a
single mask in a version) and a copy between datasets with `path_prefixes` (test_paths_do_not_change_spec.py rewrites a
single mask's path in a copy). A mirror's sync is carried in test_masks_list_spec_route.py's mirror test. No test of a
single mask in a backup exists today (test_backup_*), so none is added for a list.

Where the contract leaves a point open, these tests read it this way:
- "Carry these lists as they carry metadata today": the list read back from the version, the copy or the mirror is the
  list written, element for element and key for key (a rewritten path aside).
- 6.2's "objects, export and patches as today whether or not its elements have masks": the SDK's COCO and YOLO export
  and its `to_patches` (the box field made into patch samples) give the same result for a box field and for the same
  boxes each naming a mask file. The server makes no objects from a box field by itself; nothing more is asked.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fridge.core.dataset import Dataset
from fridge.core.sample import Sample
from PIL import Image

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_masks_list_spec import box, mask
from backend.tests.test_paths_do_not_change_spec import sdk, signed_in
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import make, patch

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

OLD, NEW = '/media/old', '/media/new'


def a_list(root: str) -> list[dict[str, Any]]:
    """A masks list with every key of rule 1.1, files under `root`: one file a mask, and packed masks."""
    return [
        mask('m1', 'cake', path=f'{root}/masks/m1.png', confidence=0.9, detection_id='b1', note='kept'),
        mask(2, 'strawberry', path=f'{root}/masks/packed.png', pixel_value=1),
        mask('m3', 'cup', path=f'{root}/masks/packed.png', pixel_value=2),
    ]


def boxes_with_masks(root: str) -> list[dict[str, Any]]:
    return [box('b1', 'car', maskPath=f'{root}/masks/b1.png', confidence=0.8), box('b2', 'truck')]


# --- 6.3: a version ---


def test_a_version_carries_the_list_as_it_was_when_it_was_saved(regions_world):
    """6.3: a version saved with metadata holds the masks list and the box field's masks as they were, after the live
    lists change."""

    async def scenario(r: Regions) -> None:
        masks, boxes = a_list(OLD), boxes_with_masks(OLD)
        dataset_id, ids = await make(r, 'carried-version', {'a.jpg': {'masks': masks, 'boxes': boxes}})
        made = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'v1'})
        assert made.status_code == 200, made.text
        version_id = made.json()['id']
        changed = await patch(r, dataset_id, ids['a.jpg'], {'metadata': {'masks': masks[:1], 'boxes': boxes[1:]}})
        assert changed.status_code == 200, changed.text
        saved = await r.call(
            ADMIN,
            'GET',
            f'/api/datasets/{dataset_id}/versions/{version_id}/samples',
            params={'full': 'true', 'limit': 10, 'offset': 0},
        )
        assert saved.status_code == 200, saved.text
        [item] = saved.json()['items']
        assert item['metadata']['masks'] == masks
        assert item['metadata']['boxes'] == boxes

    regions_world(scenario)


# --- 6.3: a copy between datasets ---


def test_a_copy_carries_the_list_and_path_prefixes_rewrites_each_masks_path(regions_world, monkeypatch):
    """6.3: `add_samples_from` carries a masks list and a box field's masks as they are, and with `path_prefixes`
    rewrites each element's `maskPath` as it rewrites a path anywhere, every other key left as it was."""

    async def scenario(r: Regions) -> None:
        signed_in(r, monkeypatch)
        rows = [Sample(filepath=f'{OLD}/a.jpg', metadata={'masks': a_list(OLD), 'boxes': boxes_with_masks(OLD)})]

        def copy(rule: Any) -> dict[str, Any]:
            source = Dataset('carried-source')
            if source.count() == 0:
                source.add_samples(rows)
            target = Dataset(f'carried-target-{len(rule)}')
            target.add_samples_from(source, **({'path_prefixes': rule} if rule else {}))
            [sample] = list(target.iter_samples())
            return {'filepath': sample.filepath, 'metadata': json.loads(json.dumps(sample.metadata))}

        plain = await sdk(copy, {})
        assert plain['filepath'] == f'{OLD}/a.jpg'
        assert (plain['metadata']['masks'], plain['metadata']['boxes']) == (a_list(OLD), boxes_with_masks(OLD))
        moved = await sdk(copy, {OLD: NEW})
        assert moved['filepath'] == f'{NEW}/a.jpg'
        assert (moved['metadata']['masks'], moved['metadata']['boxes']) == (a_list(NEW), boxes_with_masks(NEW))

    regions_world(scenario)


# --- 6.2: a box field's export and patches, with masks and without ---


def test_a_box_fields_export_and_patches_are_the_same_whether_or_not_its_boxes_have_masks(
    regions_world,
    monkeypatch,
    tmp_path: Path,
):
    """6.2, a pin: the COCO and YOLO exports and `to_patches` of a box field are the same for the field whose boxes
    each name a mask file as for the same boxes without."""

    async def scenario(r: Regions) -> None:
        signed_in(r, monkeypatch)
        boxes = [box('b1', 'car', confidence=0.9), box('b2', 'truck')]
        boxes[1]['bbox'] = [0.5, 0.5, 0.3, 0.2]
        with_masks = [{**b, 'maskPath': f'masks/{b["id"]}.png'} for b in boxes]
        metadata = {'plain': boxes, 'with_masks': with_masks, 'width': 200, 'height': 100}

        def run() -> dict[str, Any]:
            ds = Dataset('carried-boxes')
            ds.add_samples([Sample(filepath='a.jpg', metadata=metadata), Sample(filepath='b.jpg', metadata=metadata)])
            out: dict[str, Any] = {}
            for field in ('plain', 'with_masks'):
                for kind in ('coco', 'yolo'):
                    folder = tmp_path / f'{kind}-{field}'
                    ds.export(str(folder), format=kind, label_field=field)
                    out[f'{kind}-{field}'] = {
                        str(path.relative_to(folder)): path.read_text()
                        for path in sorted(folder.rglob('*'))
                        if path.is_file()
                    }
                patches = ds.to_patches(
                    field,
                    f'carried-patches-{field}',
                    str(tmp_path / f'patches-{field}'),
                    image_loader=lambda path: Image.new('RGB', (200, 100), (90, 90, 90)),
                )
                out[f'patches-{field}'] = sorted(
                    json.dumps({key: s.metadata.get(key) for key in ('label', 'confidence', 'bbox')}, sort_keys=True)
                    for s in patches.iter_samples()
                )
            return out

        out = await sdk(run)
        for kind in ('coco', 'yolo', 'patches'):
            assert out[f'{kind}-plain'] == out[f'{kind}-with_masks'], kind
        assert len(out['patches-plain']) == 4

    regions_world(scenario)
