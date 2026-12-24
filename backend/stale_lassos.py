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
its primary's id yet), so it isn't stale. On a mirror the map's id is the mirror's own (embedding_layouts).

A 3D region on a map that has no 3D layout is another case, and not one that can't be told: no point of the map has a
3D place, so the region selects no samples whatever it records, and neither does everything outside it. That is a map
a mirror has from its primary (a mirror does not carry the primary's 3D layout), and a map whose field was deleted
as a whole. Its maps are named apart (`maps_without_3d_layout`), in words of their own: there is nothing to redraw
the region on. A bulk delete by it is refused as one by a stale lasso is."""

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
    # The operator in any case, as the compiler reads it.
    if str(node.get('operator', '')).lower() in operators and isinstance(node.get('field'), str):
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


async def maps_without_3d_layout(source, dataset_id: int, node: Any) -> list[str]:
    """The maps the filter's 3D regions are on that have no 3D layout, sorted: each such region selects no samples. No
    query when the filter holds no 3D region."""
    fields = sorted({field for field, _ in regions_3d(node)})
    if not fields:
        return []
    rows = await source.fetch(
        'SELECT field_name FROM embedding_layouts '
        'WHERE dataset_id = $1 AND field_name = ANY($2::text[]) AND layout3_id IS NOT NULL',
        dataset_id,
        fields,
    )
    have = {row['field_name'] for row in rows}
    return [field for field in fields if field not in have]


def named(stale: list[str], without_3d: list[str]) -> dict[str, list[str]]:
    """What an answer says of its filter's lassos: each list under its name, and only when it holds a map."""
    return {
        **({'stale_lassos': stale} if stale else {}),
        **({'maps_without_3d_layout': without_3d} if without_3d else {}),
    }


def describe(maps: list[str]) -> str:
    """'the clip map', 'the clip and dino maps'."""
    if len(maps) == 1:
        return f'the {maps[0]} map'
    return f"the {', '.join(maps[:-1])} and {maps[-1]} maps"


def _has(maps: list[str]) -> str:
    return f'{describe(maps)} {"has" if len(maps) == 1 else "have"} no 3D layout here'


def refusal(maps: list[str], without_3d: list[str]) -> str:
    """Why a delete is not started: lassos drawn on an earlier layout of `maps`, 3D regions on `without_3d`."""
    said = []
    if maps:
        said.append(
            f'The filter holds a lasso drawn on an earlier layout of {describe(maps)}: it may select different samples '
            'now, so nothing is deleted. Redraw the lasso on the map as it is now, or remove it, then delete again.',
        )
    if without_3d:
        said.append(
            f'The filter holds a region of a 3D layout, and {_has(without_3d)}: the region selects no samples, so '
            'nothing is deleted. Remove it from the filter, or draw it again once the map has a 3D layout, then delete '
            'again.',
        )
    return ' '.join(said)


def stopped(maps: list[str], without_3d: list[str]) -> str:
    """Why a delete stopped part way: what happened to its filter's maps after it was submitted."""
    said = []
    if maps:
        said.append(
            f'T{describe(maps)[1:]} {"was" if len(maps) == 1 else "were"} laid out again after this delete was '
            'submitted: its lasso may select different samples now, so the job stopped here and deleted nothing more. '
            'Redraw the lasso on the map as it is now, or remove it, then delete again.',
        )
    if without_3d:
        lost = "'s 3D layout was" if len(without_3d) == 1 else "' 3D layouts were"
        said.append(
            f'T{describe(without_3d)[1:]}{lost} removed after this delete was submitted: a region of one selects no '
            'samples now, so the job stopped here and deleted nothing more. Remove the region from the filter, or draw '
            'it again once the map has a 3D layout, then delete again.',
        )
    return ' '.join(said)
