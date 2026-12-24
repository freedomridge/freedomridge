"""A lasso (an `embedding_polygon` filter) records the layout of the map it was drawn on (`layout_id`, from the
scatter). Once the map is laid out again (embedding_layouts), the same polygon may select other samples. The app warns
on the lasso's chip; on the server, a bulk delete by such a filter is refused, other bulk edits go ahead and say so
(`stale_lassos`), and so does a samples query, for the SDK (docs/architecture/JOBS.md).

A region of a map's 3D layout (`embedding_region_3d`, lassos drawn on the 3D view) is the same with the map's other
layout: it records `layout3_id`, and is stale once the 3D layout was made again. The two layouts are made apart, so
a new 2D layout leaves a 3D region as it was drawn, and a new 3D layout a lasso.

The rule is the app's (frontend/lib/stale-lasso.ts), in one place here: a lasso is stale when its map has a layout id
and the lasso's differs, a lasso without one counting as different. A map without an id is still in the layout every
lasso without one was drawn on; a lasso with an id on a map without one can't be told apart (a mirror that hasn't taken
its primary's id yet), so it isn't stale. On a mirror the map's id is the mirror's own (embedding_layouts)."""

from typing import Any, Optional

LASSO_OPERATORS = ('embedding_polygon', 'embedding_polygon_exclude')
REGION_3D_OPERATORS = ('embedding_region_3d',)
# Bulk operations that remove data: refused on a filter holding a stale lasso, when submitted and in every unit.
DESTRUCTIVE = ('delete', 'delete_embeddings')


class StaleLassoRefused(Exception):
    """A destructive bulk job's lasso went stale after it was submitted: the unit is rolled back and the job fails."""


def lasso_is_stale(recorded: Optional[str], current: Optional[str]) -> bool:
    return current is not None and recorded != current


def _recorded(node: Any, operators: tuple, key: str) -> list[tuple[str, Optional[str]]]:
    if not isinstance(node, dict):
        return []
    found = []
    if node.get('operator') in operators and isinstance(node.get('field'), str):
        recorded = node.get(key)
        found.append((node['field'], recorded if isinstance(recorded, str) else None))
    for child in node.get('filters') or []:
        found.extend(_recorded(child, operators, key))
    if isinstance(node.get('value'), dict):
        found.extend(_recorded(node['value'], operators, key))
    return found


def lassos(node: Any) -> list[tuple[str, Optional[str]]]:
    """(map, recorded layout id) of every lasso in a filter tree: nested groups, and the filters a cross-grain
    wrapper holds as its value."""
    return _recorded(node, LASSO_OPERATORS, 'layout_id')


def regions_3d(node: Any) -> list[tuple[str, Optional[str]]]:
    """(map, recorded 3D layout id) of every region of a 3D layout in a filter tree, found as lassos are."""
    return _recorded(node, REGION_3D_OPERATORS, 'layout3_id')


async def stale_maps(source, dataset_id: int, node: Any) -> list[str]:
    """The maps of the filter's lassos drawn on an earlier layout of them, and of its 3D regions drawn on an earlier
    3D layout, sorted. No query when it holds neither."""
    found = [(field, recorded, 'layout_id') for field, recorded in lassos(node)]
    found += [(field, recorded, 'layout3_id') for field, recorded in regions_3d(node)]
    if not found:
        return []
    rows = await source.fetch(
        'SELECT field_name, layout_id::text AS layout_id, layout3_id::text AS layout3_id FROM embedding_layouts '
        'WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
        dataset_id,
        sorted({field for field, _, _ in found}),
    )
    current = {row['field_name']: row for row in rows}
    return sorted(
        {
            field
            for field, recorded, column in found
            if lasso_is_stale(recorded, current[field][column] if field in current else None)
        },
    )


def describe(maps: list[str]) -> str:
    """'the clip map', 'the clip and dino maps'."""
    if len(maps) == 1:
        return f'the {maps[0]} map'
    return f"the {', '.join(maps[:-1])} and {maps[-1]} maps"


def refusal(maps: list[str]) -> str:
    return (
        f'The filter holds a lasso drawn on an earlier layout of {describe(maps)}: it may select different samples '
        'now, so nothing is deleted. Redraw the lasso on the map as it is now, or remove it, then delete again.'
    )


def stopped(maps: list[str]) -> str:
    return (
        f'T{describe(maps)[1:]} {"was" if len(maps) == 1 else "were"} laid out again after this delete was '
        'submitted: its lasso may select different samples now, so the job stopped here and deleted nothing more. '
        'Redraw the lasso on the map as it is now, or remove it, then delete again.'
    )
