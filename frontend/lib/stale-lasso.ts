// A lasso is a polygon in one map's coordinates, and records the layout of the map it was drawn on (`layout_id`, from
// the scatter). Once the map is laid out again (a reduce, a re-fit, an upload that moved its points), the same
// polygon may select other samples: the lasso keeps filtering, and its chip warns (docs/architecture/JOBS.md).
//
// A region of a map's 3D layout (lassos drawn on the 3D view, operator `embedding_region_3d`) is the same with the
// map's other layout: it records `layout3_id`, and warns once the 3D layout was made again. The two layouts are made
// apart, so a new 2D layout leaves a region as it was drawn, and a new 3D layout a lasso.
import type { ComplexFilter } from './api';
import type { RegionCut } from './scatter-camera';

export const STALE_LASSO_WARNING =
    'This map was laid out again after this selection was drawn. It may select different samples now. Redraw it or remove it.';
// When the filters came from a saved view the viewer may update (lib/source-view.ts).
export const STALE_LASSO_WARNING_IN_VIEW = `${STALE_LASSO_WARNING.slice(0, -1)}, then use Update this view to save it.`;

const LASSO_OPERATORS: ReadonlySet<string> = new Set(['embedding_polygon', 'embedding_polygon_exclude']);
export const REGION_3D_OPERATOR = 'embedding_region_3d';

/** Whether a lasso drawn on layout `recorded` is stale on a map whose layout is now `current`. No recorded id: drawn
 * before 2.11, or on a map not laid out again since then. No current id: the map is still in the layout it had at the
 * upgrade, the one every lasso without an id was drawn on. A lasso with an id on a map with none can't be told
 * apart (a mirror that hasn't taken its primary's id yet), so it doesn't warn. */
export function lassoIsStale(recorded: string | null | undefined, current: string | null | undefined): boolean {
    return current != null && (recorded ?? null) !== current;
}

/** The first lasso in `filter` (nested ones included) drawn on an earlier layout of its map, or the first region of a
 * 3D layout drawn on an earlier 3D layout, or null. `mapLayouts` and `mapLayouts3` are the dataset's `map_layouts`
 * and `map_layouts3` (GET /datasets/{id}); not loaded yet, they tell nothing, and neither does a server that names no
 * 3D layouts. */
export function staleLasso(
    filter: ComplexFilter | undefined,
    mapLayouts: Record<string, string> | null | undefined,
    mapLayouts3?: Record<string, string> | null,
): ComplexFilter | null {
    if (!filter || !mapLayouts) return null;
    if (filter.operator && LASSO_OPERATORS.has(filter.operator) && typeof filter.field === 'string'
        && lassoIsStale(filter.layout_id, mapLayouts[filter.field])) {
        return filter;
    }
    if (filter.operator === REGION_3D_OPERATOR && typeof filter.field === 'string' && mapLayouts3
        && lassoIsStale(filter.layout3_id, mapLayouts3[filter.field])) {
        return filter;
    }
    for (const child of filter.filters ?? []) {
        const found = staleLasso(child, mapLayouts, mapLayouts3);
        if (found) return found;
    }
    const value = filter.value as unknown;
    return typeof value === 'object' && value !== null && !Array.isArray(value)
        ? staleLasso(value as ComplexFilter, mapLayouts, mapLayouts3)
        : null;
}

/** The filter a lasso makes: its polygon on `field`'s map, with the layout of the map it was drawn on. `model_id` (the
 * re-fitted map's model, from the scatter's map_state) goes beside it until 2.12: a follower on 2.10 or earlier
 * refuses a relayed search holding a whole-image lasso without it, on a map its primary re-fitted. 2.11 ignores it;
 * 2.12 stops writing it.
 *
 * With `cuts` (lassos drawn on the 3D view, each with its view: lib/scatter-camera.ts regionCut) the filter is the
 * region of the map's 3D layout they cut out, with the 3D layout they were drawn on. */
export function lassoFilter(region: {
    field: string;
    polygon: number[][];
    layoutId?: string | null;
    modelId?: string | null;
    cuts?: RegionCut[];
    layout3Id?: string | null;
}): ComplexFilter {
    if (region.cuts && region.cuts.length > 0) {
        return { field: region.field, operator: REGION_3D_OPERATOR, value: region.cuts, layout3_id: region.layout3Id ?? null };
    }
    return {
        field: region.field,
        operator: 'embedding_polygon',
        value: region.polygon,
        layout_id: region.layoutId ?? null,
        model_id: region.modelId ?? null,
    };
}

/** One lasso, whichever chip shows it (applied, draft, or opened again from a view or a link), so it is announced
 * once. Include and exclude are one lasso. */
export function lassoKey(datasetId: number | null | undefined, lasso: ComplexFilter): string {
    return JSON.stringify([datasetId ?? null, lasso.field ?? null, lasso.layout_id ?? null, lasso.layout3_id ?? null, lasso.value ?? null]);
}

/** How many lassos a lasso filter is made of: one, or for a region of the 3D layout as many as narrowed it. */
export function lassoCount(lasso: ComplexFilter): number {
    return lasso.operator === REGION_3D_OPERATOR && Array.isArray(lasso.value) ? lasso.value.length : 1;
}
