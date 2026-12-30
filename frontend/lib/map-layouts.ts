// A dataset's layouts setting (map_dims): which layouts the maps of its embedding fields have. Every word the app says
// about it is here: the settings group's, and the embeddings panel's about fitting under each value and for a flat map
// (a map of a '3d' dataset: only its 3D layout is fitted, and its 2D view is that layout seen from one side).

export type MapDims = '2d' | '3d' | 'both';
/** `flat`: the map's 2D places are a view of its 3D layout. `outside`: a patch map or a mirror's map, which the
 * setting does not apply to. */
export interface State { mapDims: MapDims; flat: boolean; outside: boolean }

export const MAP_DIMS_GROUP = 'Embeddings map layouts';
export const MAP_DIMS_NAMES: Record<MapDims, string> = { '2d': '2D only', '3d': '3D only', both: '2D and 3D' };
export const MAP_DIMS_MIRROR = "This dataset is a mirror: the setting is the primary's.";
/** The group stands above the dialog's Cancel and Save Changes, which do not touch it. */
export const MAP_DIMS_SAVED_AT_ONCE = 'Saved at once.';
export const MAP_DIMS_CHANGING = 'The setting is being changed…';
export const MAP_DIMS_UNREAD = 'Could not read the dataset again:';
export const WITH_THE_SDK = 'With the SDK:';
export const ALLOW_3D_BUTTON = `Allow 3D layouts (${MAP_DIMS_NAMES.both})`;
export const ALLOW_3D_SENTENCE = `"${ALLOW_3D_BUTTON}" is for all embeddings maps of the dataset: a fit then makes both layouts and takes about twice as long.`;
export const ALLOW_3D_BY_MANAGER = 'A manager of this dataset can change that in Dataset Settings.';
export const FITTING_3D = 'Fitting the 3D layout… (can take minutes)';
/** The first row's word for a second fit that failed, while the 2D map is shown; its title is the failure. */
export const NOT_MADE_3D = '3D layout not made';

export function choiceSentence(mapDims: MapDims): string {
    if (mapDims === '2d') return "At a map's next fit: stores the 2D layout and removes a 3D layout the map has.";
    if (mapDims === '3d') {
        return "At a map's next fit: stores a 3D layout. The 2D view then shows that layout from its widest side, "
            + "and a 2D layout of the map's own is replaced by it.";
    }
    return "At a map's next fit: stores both layouts, in two fits, and takes about twice as long.";
}

/** What the dataset's `will_remove` says in words; null when no next fit removes a layout. */
export function willRemoveWords(willRemove: { '2d': string[]; '3d': string[] } | null | undefined): { maps: string[]; note: string } | null {
    const maps = (['2d', '3d'] as const).flatMap(layout => (willRemove?.[layout] ?? []).map(
        field => `The next fit of the map of '${field}' removes its ${layout.toUpperCase()} layout.`));
    return maps.length ? { maps, note: 'Nothing has been removed yet.' } : null;
}

/** The label of the 2D view of a flat map; null for a map that is not flat. */
export function flatViewLabel(mapDims: MapDims, flat: boolean): { text: string; title: string } | null {
    if (!flat) return null;
    const title = "The points' places are those of the 3D layout seen from its widest side, and a lasso drawn here "
        + 'selects by those places.';
    return {
        text: '2D view of the 3D layout',
        title: mapDims === '3d' ? title : `${title} The map's next fit gives it a 2D layout of its own.`,
    };
}

/** Whether the filter holds a 2D lasso drawn on the map of `field`, anywhere in it. */
export function has2dLassoOn(filters: LassoFilter | null | undefined, field: string): boolean {
    if (!filters) return false;
    if (filters.field === field && (filters.operator === 'embedding_polygon' || filters.operator === 'embedding_polygon_exclude')) return true;
    return (filters.filters ?? []).some(inner => has2dLassoOn(inner, field));
}
interface LassoFilter { field?: string; operator?: string; filters?: LassoFilter[] }

/** The view a map is shown in while nobody has chosen one: a flat map in 3D, its 2D view being that layout seen from
 * one side; in 2D where the filter holds a 2D lasso on it, whose outline is seen there; every other map in 2D. */
export function openingView(flat: boolean, lasso2d: boolean): '2d' | '3d' {
    return flat && !lasso2d ? '3d' : '2d';
}

export interface FitCell {
    /** The fit button's words; null where there is no fit button. */
    button: string | null;
    /** The `dims` of the requests a click sends, in order; null: a request with no `dims`. */
    requests: Array<2 | 3 | null>;
    /** The "Allow 3D layouts" button (or, below manage, who can) stands here. */
    allow3d: boolean;
    sentence: string;
    sdk: string[];
}

const sdkFit = (datasetId: number, field: string, dims3 = false) =>
    `Dataset.from_id(${datasetId}).compute_visualization(field_name="${field}"${dims3 ? ', dims=3' : ''})`;

/** What the panel says and offers about fitting: for a field with no map, for the 3D view of a map with no 3D layout,
 * and for one whose 3D layout has a place for none of the points shown. */
export function fitCell(where: 'no-map' | 'no-layout' | 'none-placed', state: State, datasetId: number, field: string): FitCell {
    // A map outside the setting says and offers what it does under 'both', not flat; only its no-map fit differs.
    const mapDims = state.outside ? 'both' : state.mapDims;
    if (where === 'no-map') {
        const cell = { allow3d: false, sentence: '', sdk: [sdkFit(datasetId, field)] };
        if (!state.outside && mapDims === 'both') return { ...cell, button: 'Run UMAP reduction (2D, then 3D)', requests: [2, 3] };
        if (!state.outside && mapDims === '3d') return { ...cell, button: 'Run UMAP reduction in 3D', requests: [null] };
        return { ...cell, button: 'Run UMAP reduction', requests: [null] };
    }
    const none = where === 'none-placed';
    const lost = "They reached the map after its 3D layout was made, or the layout's places were lost.";
    const what = "A 3D layout is a second layout of the map's points, fitted in three dimensions.";
    if (mapDims === '2d') {
        return {
            button: null,
            requests: [],
            allow3d: true,
            sentence: none
                ? "This dataset's embeddings maps are 2D only, and this map's 3D layout is removed at its next fit."
                : "This dataset's embeddings maps are 2D only.",
            sdk: [`client.update_dataset(${datasetId}, map_dims="both")`, sdkFit(datasetId, field, true)],
        };
    }
    if (mapDims === '3d') {
        return {
            button: 'Fit this map in 3D',
            requests: [null],
            allow3d: false,
            sentence: none
                ? `${lost} Fitting this map in 3D places every point of the map. The 2D view then shows the new layout from its widest side.`
                : "This dataset's maps are 3D only: fitting this map stores a 3D layout, and the map's 2D layout is then replaced by the view of its 3D layout.",
            sdk: [sdkFit(datasetId, field)],
        };
    }
    const flat = state.flat && !state.outside;
    return {
        button: none ? 'Make the 3D layout again' : 'Make 3D layout',
        requests: [3],
        allow3d: false,
        sentence: none
            ? `${lost} Fitting the 3D layout again places every point of the map, and replaces the places the others have. `
                + (flat ? "This map's 2D view is its 3D layout seen from one side and follows it." : 'The 2D map stays as it is.')
            : `${what} Making it leaves the 2D map as it is.`,
        sdk: [sdkFit(datasetId, field, true)],
    };
}

/** The title of the count "N not in the 3D layout". */
export function missing3Title(state: State, datasetId: number, field: string): string {
    const reached = 'These points reached the map after its 3D layout was made and have no place in it, so they are not drawn in 3D.';
    const mapDims = state.outside ? 'both' : state.mapDims;
    if (mapDims === '2d') return `${reached} They are on the 2D map. The 3D layout is removed at the map's next fit.`;
    if (mapDims === '3d') return `${reached} Fitting the map again places them: ${sdkFit(datasetId, field)}`;
    if (state.flat && !state.outside) return `${reached} They are placed at the map's next fit: ${sdkFit(datasetId, field, true)}`;
    return `${reached} They are on the 2D map. Fitting the 3D layout again places them: ${sdkFit(datasetId, field, true)}`;
}

/** The second fit of a field with no map under 'both' failed, after the first stored the 2D map. */
export function secondFitFailed(message: string): string {
    return `${message}\nThe 2D map is stored, the 3D layout is not: "Make 3D layout" makes it.`;
}
