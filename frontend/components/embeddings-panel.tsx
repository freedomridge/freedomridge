'use client';

import { useEffect, useRef, useState, useMemo, useCallback } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { getEmbeddings, getEmbeddingFields, reduceEmbeddings, selectEmbeddingRegion, lookupEmbeddingCoordinates, lookupPatchCoordinates, type Dataset, type SchemaField, type ComplexFilter, type EmbeddingsResponse } from '@/lib/api';
import { crashedBefore, currentPageLoad, loadMarker } from '@/lib/load-marker';
import { useUser } from '@/contexts/UserContext';
import { refusal, type AccessLevel } from '@/lib/access-level';
import { withGrain } from '@/contexts/FilterContext';
import { createScatterGl, scatterLayers, LAYER_BACKGROUND, LAYER_HIGHLIGHT, LAYER_PATCH, LAYER_SELECTED, type ScatterGl } from '@/lib/scatter-gl';
import {
    NO_POINTS, NO_COLOUR_STATS, PLAIN_COLOUR, appendPoints, colourStats, framedPlaces3, hasId, pointColourBytes, pointsFromRows, sortedIds, valueAt,
    valueColours, valuesFor, isPatchScale, withTilePositions,
    type ScatterRow,
} from '@/lib/scatter-points';
import {
    cameraForSize, cameraMatrix, depthUnder, flatCamera, insideCuts, mixedCamera, moved, placeAt, regionCut, sceneFrame, seenFrom,
    turnedAround, wholeCamera, zoomedToward,
    type RegionCut, type ScatterCamera,
} from '@/lib/scatter-camera';
import { goesAround, insideOutline } from '@/lib/lasso-outline';
import {
    ALLOW_3D_BUTTON, ALLOW_3D_BY_MANAGER, ALLOW_3D_SENTENCE, FITTING_3D, MAP_DIMS_CHANGING, NOT_MADE_3D, WITH_THE_SDK,
    fitCell, flatViewLabel, has2dLassoOn, missing3Title, openingView, secondFitFailed, type State,
} from '@/lib/map-layouts';
import { useChangeMapDims } from '@/hooks/useChangeMapDims';

interface Props {
    datasetId: number;
    schema: SchemaField[];
    // ids = visible points for immediate highlight; region = the FULL lasso as a
    // server-side filter (object to set, null to clear, omitted = highlight only), with the layout of the map it was
    // drawn on (layoutId: the scatter's layout_id) and, until 2.12, its model (lib/stale-lasso.ts lassoFilter).
    // A lasso drawn on the 3D view sends `cuts` (every lasso of the selection so far, each with its view) and
    // `layout3Id`, the 3D layout they were drawn on, in place of a polygon (lib/stale-lasso.ts lassoFilter).
    onSelection: (ids: number[], region?: {
        field: string; polygon: number[][]; token: string; total: number; layoutId?: string | null; modelId?: string | null;
        cuts?: RegionCut[]; layout3Id?: string | null;
    } | null) => void;
    selectedIds: number[];
    filters?: ComplexFilter;
    hasObjects?: boolean;  // dataset has object rows -> cross-grain link applies to the scatter
    highlightedIds?: number[];
    patchHighlightKeys?: (field: string) => Set<string> | undefined;  // the tiles to mark on the patch map of `field`, as its "sampleId_fieldName" keys
    // `followsUp`: the rest of a lasso's tiles, come from the server after its own were handed over
    onPatchSelection?: (patches: Map<number, Array<{ row: number; col: number; scale: string }>>, followsUp?: boolean) => void;
    onPatchSelectionEnd?: () => void;  // the selection the patches above belong to has ended
    level?: AccessLevel | null;  // the user's level in the dataset: running the reduction takes edit
    dataset?: Dataset;  // its layouts setting and whether it is a mirror: nothing about fitting is offered before it
}

const NO_PATCH_KEYS: ReadonlySet<string> = new Set();
const NO_CUTS: RegionCut[] = [];
const NO_BYTES = new Uint8Array(0);
// PLAIN_COLOUR (#3b82f6) as bytes: every point when the map is not coloured by a field.
const PLAIN_BYTES = [59, 130, 246] as const;
// How long the points take between the flat map and the 3D layout, in ms.
const FLIGHT_MS = 700;
const NO_EXTRA: { rows: ScatterRow[]; on: string } = { rows: [], on: '' };
const ease = (t: number) => t * t * (3 - 2 * t);

/** Tiles as `sampleId_fieldName` keys, as the page takes them: for each sample its tiles' rows, columns and scale. */
function tilesBySample(keys: Iterable<string>) {
    const tiles = new Map<number, Array<{ row: number; col: number; scale: string }>>();
    for (const key of keys) {
        const sepIdx = key.indexOf('_');
        const sampleId = parseInt(key.substring(0, sepIdx));
        const m = /_patch_(\d+x\d+)_r(\d+)c(\d+)$/.exec(key.substring(sepIdx + 1));
        if (!m) continue;
        const arr = tiles.get(sampleId) || [];
        arr.push({ row: parseInt(m[2]), col: parseInt(m[3]), scale: m[1] });
        tiles.set(sampleId, arr);
    }
    return tiles;
}

export function EmbeddingsPanel({ datasetId, schema, onSelection, selectedIds, filters, hasObjects = false, highlightedIds = [], patchHighlightKeys, onPatchSelection, onPatchSelectionEnd, level = null, dataset }: Props) {
    const canvasRef = useRef<HTMLCanvasElement>(null);
    // The lasso outline lives on its own canvas above the points, so drawing it never repaints them.
    const overlayRef = useRef<HTMLCanvasElement>(null);
    const containerRef = useRef<HTMLDivElement>(null);
    // The points are drawn with WebGL2 (lib/scatter-gl.ts), or with Canvas 2D where the browser gives no WebGL2
    // context or loses it. A canvas keeps the kind of context it first gave, so each drawing has its own canvas.
    const [drawing, setDrawing] = useState<'webgl' | 'canvas2d'>('webgl');
    const scatterGl = useRef<ScatterGl | null>(null);
    const { user } = useUser();

    const [colorField, setColorField] = useState<string>('');
    const [embeddingField, setEmbeddingField] = useState<string>('clip');

    // The scatter's grain IS its embedding field: clip_obj is object-grain, clip_img / clip_patch_*
    // are image-grain. When a filter is active, grain-wrap it so a cross-grain filter populates
    // this scatter from its partners — e.g. a find-similar-OBJECTS filter (object ids) still shows
    // the PARENT images in the clip_img scatter, instead of an empty plot. No active filter -> pass
    // the raw (empty) filter so the fast unfiltered embeddings path is kept.
    const scatterFilters = useMemo(() => {
        if (!filters || !(filters.filters && filters.filters.length > 0)) return filters;
        const grain = embeddingField === 'clip_obj' ? 'object' : 'image';
        return withGrain(filters, grain, null, hasObjects);
    }, [filters, embeddingField, hasObjects]);

    // Sample percentage persisted only after a successful render. A separate "attempt"
    // sentinel is written BEFORE each load and cleared on success (and on normal unmount);
    // if a fresh mount still sees it, the previous load crashed the tab (likely OOM) — so
    // recover with a small sample instead of re-loading the same amount and crashing again.
    const storageKey = `fridge:samplePct:${user?.id ?? 'anon'}:${datasetId}`;
    const attemptKey = `fridge:samplePctAttempt:${user?.id ?? 'anon'}:${datasetId}`;
    // Only a marker from another page load is a crash (lib/load-marker.ts): this mount's init runs before the
    // previous instance's cleanup, so a remount mid-load (a Find similar search) still sees that instance's marker.
    // Without storage (blocked site data) nothing is remembered: no crash is seen and the sample starts at 30%.
    const [crashedWarning, setCrashedWarning] = useState<boolean>(() => {
        if (typeof window === 'undefined') return false;
        try { return crashedBefore(sessionStorage.getItem(attemptKey), currentPageLoad()); } catch { return false; }
    });
    const [samplePct, setSamplePct] = useState<number>(() => {
        if (typeof window === 'undefined') return 30;
        try {
            if (crashedBefore(sessionStorage.getItem(attemptKey), currentPageLoad())) {
                sessionStorage.removeItem(attemptKey);  // last load didn't finish -> recover small
                return 5;
            }
            const stored = localStorage.getItem(storageKey);
            return stored ? Number(stored) : 30;
        } catch {
            return 30;
        }
    });

    // The colour legend folded down to its heading: the person's choice, kept for every dataset, field and view.
    // Without storage it starts open and is not kept; it still folds.
    const legendKey = `fridge:embeddingsLegendFolded:${user?.id ?? 'anon'}`;
    const [legendFolded, setLegendFolded] = useState<boolean>(() => {
        if (typeof window === 'undefined') return false;
        try { return localStorage.getItem(legendKey) === '1'; } catch { return false; }
    });
    const foldLegend = (folded: boolean) => {
        setLegendFolded(folded);
        try { localStorage.setItem(legendKey, folded ? '1' : '0'); } catch { /* ignore */ }
    };

    const [samplePickerOpen, setSamplePickerOpen] = useState(false);
    const samplePickerRef = useRef<HTMLDivElement>(null);

    // Transform state
    const [transform, setTransform] = useState({ k: 1, x: 0, y: 0 });
    const [isDragging, setIsDragging] = useState(false);
    const [lastPos, setLastPos] = useState({ x: 0, y: 0 });

    // The 3D view: the map's second layout, the same points in three dimensions, drawn through a camera
    // (lib/scatter-camera.ts). `view` is the one chosen. From the first time 3D is chosen the points are asked with
    // their 3D places (a map nobody looks at in 3D is not asked for them). `space` is set while the camera draws: on
    // the points' way between the two views (blend between 0 and 1) and in 3D (blend 1). spaceRef is the same value
    // for what must read it without being run again by it (the flight, the wheel).
    const [view, setView] = useState<'2d' | '3d' | null>(null);  // null: nobody has chosen a view yet
    const [with3d, setWith3d] = useState(false);
    const [space, setSpace] = useState<{ camera: ScatterCamera; blend: number } | null>(null);
    const spaceRef = useRef<{ camera: ScatterCamera; blend: number } | null>(null);
    const putSpace = useCallback((next: { camera: ScatterCamera; blend: number } | null) => {
        spaceRef.current = next;
        setSpace(next);
    }, []);
    // Where the 3D view was left: going back to it flies there. And how far the points are on their way between the
    // views, 0 to 1 in time (what is drawn is eased): a flight turned round goes on from here.
    const lastCamera3 = useRef<ScatterCamera | null>(null);
    const flightAt = useRef(0);
    // The canvas size the cameras above are for. The scene is measured in the canvas's pixels, so they are converted
    // when the panel changes size (cameraForSize): left as they were, they would look past the layout.
    const cameraSize = useRef({ w: 0, h: 0 });
    // A turn or a move of the 3D camera under way, and where the wheel is zooming toward.
    const drag3 = useRef<{ x: number; y: number; turn?: { pivot: [number, number, number]; seen: [number, number, number] } } | null>(null);
    const zoomAnchor = useRef<{ x: number; y: number; at: number; place: [number, number, number] } | null>(null);
    // Whether the lasso being drawn was begun on the 3D view: it ends as a lasso of that view or as nothing.
    const lassoOn3d = useRef(false);
    const [pivotAt, setPivotAt] = useState<{ x: number; y: number } | null>(null);
    // The lassos drawn on the 3D view that make the selection so far, each with the view it was drawn through, and
    // the selection they made. A lasso goes through the whole depth of the cloud, so in 3D each further one narrows
    // the selection to what is inside all of them: drawn from another side, it cuts the depth the first went through.
    // They count only while the page's selection is still the one they made (cuts3, below): cleared, or replaced by
    // anything else on the page, the next lasso starts anew.
    const [selection3, setSelection3] = useState<{ cuts: RegionCut[]; ids: number[]; field: string; layout3: string | null } | null>(null);

    // Selection state
    const [isSelecting, setIsSelecting] = useState(false);
    const [selectionPolygon, setSelectionPolygon] = useState<{ x: number, y: number }[]>([]);

    // Convert prop to Set for O(1) lookup
    const selectedIdSet = useMemo(() => new Set(selectedIds), [selectedIds]);
    const highlightedIdSet = useMemo(() => new Set(highlightedIds), [highlightedIds]);

    // For patch embeddings: track which specific patches are selected (not just sample_ids). They count only while the
    // page's selection is still the list of samples handed to it with them, on the same field.
    const [picked, setPicked] = useState<{ keys: ReadonlySet<string>; ids: number[]; field: string } | null>(null);
    const selectedPatchKeys = picked && picked.ids === selectedIds && picked.field === embeddingField ? picked.keys : NO_PATCH_KEYS;
    const isPatchField = isPatchScale(embeddingField);
    // The view while nobody has chosen one: a flat map opens in 3D, unless the filter holds a 2D lasso on it. Known
    // from the dataset's answer, before the map is asked for, so its points are asked with their 3D places at once.
    // A choice then holds for as long as the panel is open, also when another field is chosen.
    const flatHere = !!dataset && !dataset.mirror && !isPatchField && !!dataset.flat_maps?.includes(embeddingField);
    const wantedView = view ?? openingView(flatHere, has2dLassoOn(filters, embeddingField));
    const handTiles = useCallback((keys: ReadonlySet<string>, ids: number[], followsUp = false) => {
        setPicked({ keys, ids, field: embeddingField });
        onPatchSelection?.(tilesBySample(keys), followsUp);
    }, [embeddingField, onPatchSelection]);
    // What ends the selection (cleared or replaced on the page, another field) ends its tiles on the page too.
    useEffect(() => {
        if (!picked || (picked.ids === selectedIds && picked.field === embeddingField)) return;
        // eslint-disable-next-line react-hooks/set-state-in-effect -- synchronize existing per-view UI state after a prop or client-mount change
        setPicked(null);
        onPatchSelectionEnd?.();
    }, [picked, selectedIds, embeddingField, onPatchSelectionEnd]);
    // The tiles the page wants marked, named with this map's field: those of its scale.
    const tileHighlightKeys = useMemo(
        () => (isPatchField ? patchHighlightKeys?.(embeddingField) : undefined),
        [isPatchField, embeddingField, patchHighlightKeys],
    );

    const { data: availableFields } = useQuery({
        queryKey: ['embedding-fields', datasetId],
        queryFn: () => getEmbeddingFields(datasetId),
        enabled: !!datasetId,
        staleTime: 15_000,
        refetchOnWindowFocus: false,
    });

    // "Run UMAP reduction" nudge (vectors exist but no coords yet — see the empty states).
    const queryClient = useQueryClient();
    const [reducing, setReducing] = useState(false);
    const [reduceError, setReduceError] = useState<string | null>(null);
    // "Make 3D layout": the server's fit of a map's 3D layout. The server refuses a map too large for it and names the
    // SDK call that does it: shown as it says it.
    // Both are kept with the field they are about: another field chosen meanwhile shows neither as its own.
    const [making3d, setMaking3d] = useState<string | null>(null);
    const [make3dError, setMake3dError] = useState<{ field: string; message: string } | null>(null);
    // The field whose 3D layout is being fitted after its 2D map, both from the one click under 'both'.
    const [secondFit, setSecondFit] = useState<string | null>(null);
    // The field whose second fit failed: said in the first row while its 2D map is shown, where the 3D view's button
    // and the failure under it are not on screen; until the field's next fit, or until the 3D view was opened.
    const [notMade3d, setNotMade3d] = useState<string | null>(null);
    // What a stored fit says it left undone, until the next fit.
    const [fitWarning, setFitWarning] = useState<{ field: string; message: string } | null>(null);
    // One request of the server's fit. After it the map and the dataset (what a next fit removes) are asked anew:
    // `drawn` settles when the map has come.
    const fit = useCallback(async (field: string, dims: 2 | 3 | null) => {
        setFitWarning(null);
        setNotMade3d(was => (was === field ? null : was));
        const { warning } = await reduceEmbeddings(datasetId, field, dims ?? undefined);
        if (warning) setFitWarning({ field, message: warning });
        void queryClient.invalidateQueries({ queryKey: ['dataset', datasetId] });
        return { drawn: queryClient.invalidateQueries({ queryKey: ['embeddings', datasetId] }) };
    }, [datasetId, queryClient]);
    // A fit asked for from the 3D view, or the second one of a field with no map.
    const make3dLayout = useCallback(async (field: string, dims: 2 | 3 | null, failed = (message: string) => message) => {
        setMaking3d(field);
        setMake3dError(null);
        try {
            await (await fit(field, dims)).drawn;
            return true;
        } catch (e) {
            setMake3dError({ field, message: failed(e instanceof Error ? e.message : String(e)) });
            return false;
        } finally {
            setMaking3d(null);
        }
    }, [fit]);
    // The fit of a field with no map: one request, or under 'both' the 2D layout's and then the 3D layout's.
    const runReduction = useCallback(async ([first, second]: Array<2 | 3 | null>) => {
        const field = embeddingField;
        setReducing(true);
        setReduceError(null);
        try {
            const { drawn } = await fit(field, first);
            if (second) {
                setSecondFit(field);
                const made = await make3dLayout(field, second, secondFitFailed);
                setSecondFit(null);
                if (!made) setNotMade3d(field);
            }
            await drawn;
        } catch (e) {
            // The 413 detail names the SDK fallback (compute_visualization) — show it verbatim.
            setReduceError(e instanceof Error ? e.message : String(e));
        } finally {
            setReducing(false);
        }
    }, [embeddingField, fit, make3dLayout]);
    // "Allow 3D layouts": the settings group's change of the setting.
    const allow3d = useChangeMapDims(datasetId);

    // Auto-select first field if current selection is invalid
    useEffect(() => {
        if (availableFields && availableFields.length > 0 && !availableFields.includes(embeddingField)) {
            // eslint-disable-next-line react-hooks/set-state-in-effect -- synchronize existing per-view UI state after a prop or client-mount change
            setEmbeddingField(availableFields[0]);
        }
    }, [availableFields, embeddingField]);


    // A number field's values are asked for as numbers: the answer then holds one number a point, where it would list
    // every different value as text (a measurement differs in nearly every point).
    const colorFieldType = schema.find(f => f.name === colorField)?.type;
    const colorIsNumber = colorFieldType === 'number';
    // patch_position is a synthetic field added by the backend for patch queries — it is not requested as an include field.
    const wantsValues = !!colorField && colorField !== 'patch_position';
    // Gate on the field actually being one of availableFields: the default
    // embeddingField ('clip') may not exist for this dataset, and firing a query for
    // an invalid field wastes a request + flashes the empty state before the
    // auto-select effect switches to a real field.
    const mapEnabled = !!datasetId && !!availableFields && availableFields.includes(embeddingField);
    // The points with their places in the map's 3D layout: once the 3D view was chosen, or where the map opens in it
    // (not where the browser gives no WebGL2: the map is then shown in 2D).
    const ask3d = with3d || (wantedView === '3d' && drawing === 'webgl');
    const askMap = (includeFields: string[] | undefined, asNumbers: boolean) => {
        // Mark this load in-progress; cleared on successful render / normal unmount. A
        // leftover marker on the next mount means the tab crashed mid-load (see init).
        try { sessionStorage.setItem(attemptKey, loadMarker(samplePct, currentPageLoad())); } catch { /* ignore */ }
        return getEmbeddings(datasetId, embeddingField, scatterFilters, includeFields, samplePct, asNumbers, ask3d, isPatchField);
    };
    // The map itself: its points, with no field's values. It is on screen as soon as it has come, and it stays there
    // while a colour field's values are on their way: reading a value from every sample takes the server several
    // times as long as reading the points.
    const plainMap = useQuery({
        queryKey: ['embeddings', datasetId, embeddingField, scatterFilters, '', samplePct, false, ask3d],
        queryFn: () => askMap(undefined, false),
        enabled: mapEnabled,
        staleTime: 60_000,
        refetchOnWindowFocus: false,
        placeholderData: (previousData: EmbeddingsResponse | undefined) => previousData,
    });
    // The same points with the colour field's values. It has no placeholder: until its own answer has come there are
    // no values, and the plain map is what is shown.
    const colouredKey = ['embeddings', datasetId, embeddingField, scatterFilters, colorField, samplePct, colorIsNumber, 'values', ask3d];
    const colouredMap = useQuery({
        queryKey: colouredKey,
        queryFn: () => askMap([colorField], colorIsNumber),
        enabled: mapEnabled && wantsValues,
        staleTime: 60_000,
        refetchOnWindowFocus: false,
        // The first look at the 3D view asks the same points again, now with their 3D places: the values they came
        // with before are theirs still, and stay on screen meanwhile. Only then: any other change of what is asked
        // (another field, filter or sample) starts with no values, as above.
        placeholderData: (previous: EmbeddingsResponse | undefined, before: { queryKey: readonly unknown[] } | undefined) => {
            const was = before?.queryKey;
            const same = !!was && was.length === colouredKey.length && colouredKey.slice(0, -1).every((part, i) => part === was[i]);
            return same ? previous : undefined;
        },
    });
    const coloured = wantsValues ? colouredMap.data : undefined;
    const embeddingsData = coloured ?? plainMap.data;
    const coloursLoading = wantsValues && !coloured && colouredMap.fetchStatus === 'fetching';
    const coloursFailed = wantsValues && !coloured && colouredMap.status === 'error' && colouredMap.fetchStatus !== 'fetching';
    // The field the points are coloured by now: none while its values are on their way (or could not be read), when the
    // map is drawn in its plain colour with a note beside it and no legend.
    const shownColorField = wantsValues && !coloured ? '' : colorField;
    const isLoading = plainMap.isLoading;
    // Lays "Loading embeddings..." over the map: only while there is no map to show for this field, these filters and
    // this sample.
    const isFetching = (plainMap.isFetching && !coloured) || (wantsValues && colouredMap.isPlaceholderData);
    const isPlaceholderData = !coloured && plainMap.isPlaceholderData;
    const status = plainMap.status;
    const refetch = () => { void plainMap.refetch(); if (wantsValues) void colouredMap.refetch(); };
    // Nothing of the map is on its way any more.
    const settled = !plainMap.isFetching && !(wantsValues && colouredMap.isFetching);

    // The points as columns (lib/scatter-points.ts): one typed array for each thing a point has, not one object a point.
    // A JSON answer's rows (an older server) become columns here. The values that came with the points
    // are used only while they are those of the field now coloured by: points kept on screen while another field's
    // are on their way are not coloured by the earlier field.
    const colourKeys = useMemo(() => (colorField ? [colorField, colorField.replace('.', '_')] : undefined), [colorField]);
    const basePoints = useMemo(() => {
        if (!embeddingsData) return NO_POINTS;
        const read = valuesFor(embeddingsData.points ?? pointsFromRows(embeddingsData.rows ?? [], colourKeys), colourKeys);
        return colorField === 'patch_position' ? withTilePositions(read) : read;
    }, [embeddingsData, colourKeys, colorField]);
    // Whether a sample is among them, by a sorted copy of their ids made when first asked (a map nothing is selected
    // on never needs one). A set of every id, made each time the grid's selection changed, was a few hundred MB on a
    // map of millions.
    const baseHas = useMemo(() => {
        let sorted: Int32Array | null = null;
        return (id: number) => hasId(sorted ??= sortedIds(basePoints), id);
    }, [basePoints]);
    const totalPoints = embeddingsData?.total || 0;
    const isSampled = embeddingsData?.sampled || false;
    const rankStale = embeddingsData?.rank_stale === true;
    const refittedAt = embeddingsData?.map_state?.refitted_at;
    const mapModel = embeddingsData?.map_state?.model_id;
    const mapLayout = embeddingsData?.layout_id ?? null;
    // The map's 3D layout, when it has one: every answer names it, asked with the 3D places or not.
    const mapLayout3 = embeddingsData?.layout3_id ?? null;
    // The lassos of the 3D selection, while it is the page's selection and of this map's 3D layout as it is now. On a
    // patch map also only while its tiles still count: once another field was chosen, all tiles of the samples are
    // marked, and a lasso narrowed by cuts nobody sees any more would take fewer tiles than its outline holds.
    const cuts3 = selection3 && selection3.ids === selectedIds && selection3.field === embeddingField && selection3.layout3 === mapLayout3
        && (!isPatchField || picked?.ids === selectedIds)
        ? selection3.cuts
        : NO_CUTS;

    // A lasso on a sampled patch map: the region is the selection at once, and the server is asked for every tile
    // inside it, the ones not drawn too. The answer counts only while the page's selection is the one it was asked for
    // and the map is read as it was then (another field, filter or layout drops it).
    const readAs = useMemo(() => JSON.stringify([embeddingField, scatterFilters, mapLayout, mapLayout3]), [embeddingField, scatterFilters, mapLayout, mapLayout3]);
    const [asking, setAsking] = useState<{ area: Parameters<typeof selectEmbeddingRegion>[2]; ids: number[]; of: string } | null>(null);
    const [regionFailed, setRegionFailed] = useState<{ message: string; ids: number[] } | null>(null);
    useEffect(() => {
        if (!asking) return;
        if (asking.ids !== selectedIds || asking.of !== readAs) {
            // eslint-disable-next-line react-hooks/set-state-in-effect -- synchronize existing per-view UI state after a prop or client-mount change
            setAsking(null);
            return;
        }
        let cancelled = false;
        // Asked once: answered or failed, it is asked for no longer, so nothing that renders the panel again (a
        // callback the page makes anew) can send the request a second time.
        selectEmbeddingRegion(datasetId, embeddingField, asking.area, scatterFilters, { stillWanted: () => !cancelled })
            .then(result => {
                if (cancelled) return;
                setAsking(null);
                // Tiles only: a new list of samples would end the narrowing of a 3D selection.
                if (result.patches) handTiles(new Set(result.patches.map(p => `${p.sample_id}_${p.field_name}`)), asking.ids, true);
            })
            .catch(e => {
                if (cancelled) return;
                setAsking(null);
                setRegionFailed({ message: e instanceof Error ? e.message : String(e), ids: asking.ids });
            });
        return () => { cancelled = true; };
    }, [asking, selectedIds, readAs, datasetId, embeddingField, scatterFilters, handTiles]);

    // Extra points fetched for IDs not in the base sample (e.g., grid selections), with what they were read on: the
    // field, the map's layouts (a re-fit, a reduce or an upload moves its points, and so does a new 3D layout) and
    // whether with 3D places (those looked up before the 3D view came without). On anything else they are none at
    // once, in the same render: the look-ups below then find none and ask again. (Emptied by an effect, they were
    // still there for the look-up of that commit, which took them for present and never asked again.) A lasso drawn
    // on an earlier layout is kept: its chip warns (lib/stale-lasso.ts).
    const readOn = JSON.stringify([embeddingField, mapModel ?? null, mapLayout, mapLayout3, ask3d]);
    const [extra, setExtra] = useState<{ rows: ScatterRow[]; on: string }>(NO_EXTRA);
    const extraPoints = extra.on === readOn ? extra.rows : NO_EXTRA.rows;
    // More of them, read on `on`: beside those read on the same, in place of any read on something else.
    const addExtraPoints = useCallback((on: string, more: (before: ScatterRow[]) => ScatterRow[]) => setExtra(prev => {
        const before = prev.on === on ? prev.rows : NO_EXTRA.rows;
        const rows = more(before);
        return rows === before ? prev : { rows, on };
    }), []);

    // Fetch coordinates for highlighted/selected IDs missing from base points
    useEffect(() => {
        // A patch map's points are looked up by tile (below): a scale's name matches nothing here.
        if (!datasetId || !embeddingField || isPatchField) return;
        let cancelled = false;

        const missingIds = [
            ...highlightedIds.filter(id => !baseHas(id)),
            ...selectedIds.filter(id => !baseHas(id)),
        ];
        const uniqueMissing = [...new Set(missingIds)];

        if (uniqueMissing.length === 0) return;

        const lookupFields = colorField && colorField !== 'patch_position' ? [colorField] : undefined;
        // Asked again after a network error while these points are still wanted (readAgain, lib/api.ts).
        lookupEmbeddingCoordinates(datasetId, embeddingField, uniqueMissing, lookupFields, { stillWanted: () => !cancelled }, ask3d)
            .then(data => {
                if (cancelled) return;
                if (data.points.length > 0) {
                    addExtraPoints(readOn, prev => {
                        const existingIds = new Set(prev.map(p => p.sample_id));
                        const newPoints = data.points.filter(p => !existingIds.has(p.sample_id));
                        return newPoints.length > 0 ? [...prev, ...newPoints] : prev;
                    });
                }
            })
            .catch(() => {});

        return () => { cancelled = true; };
    }, [highlightedIds, selectedIds, baseHas, datasetId, embeddingField, isPatchField, colorField, ask3d, readOn, addExtraPoints]);

    // The scatter reads the map's layout with its points. When it isn't the one the dataset's answer gave
    // (map_layouts), that answer is asked again, so the chips of lassos drawn on an earlier layout warn. Once per
    // layout seen: a newer answer than the scatter's doesn't ask again.
    // The same for the map's 3D layout (map_layouts3): a region's chip warns when the dataset names another 3D layout
    // for its map, or none, so after "Make 3D layout" the answer must name the new one before a region is drawn.
    const askedForLayout = useRef<string | null>(null);
    useEffect(() => {
        if (!embeddingsData || isPlaceholderData) return;  // placeholder data may belong to another field
        const known = queryClient.getQueryData<Dataset>(['dataset', datasetId]);
        const shown = JSON.stringify([datasetId, embeddingField, mapLayout, mapLayout3]);
        if (!known?.map_layouts || askedForLayout.current === shown) return;
        // A server that names no 3D layouts (no map_layouts3) has none to compare.
        const same = (known.map_layouts[embeddingField] ?? null) === mapLayout
            && (!known.map_layouts3 || (known.map_layouts3[embeddingField] ?? null) === mapLayout3);
        if (same) return;
        askedForLayout.current = shown;
        queryClient.invalidateQueries({ queryKey: ['dataset', datasetId] });
    }, [embeddingsData, isPlaceholderData, embeddingField, mapLayout, mapLayout3, datasetId, queryClient]);

    // Fetch coordinates for selected/highlighted patches not in the base sample. In pieces, as one request for many
    // thousands of tiles is more than the server's proxy takes (1 MB), and one request at a time, this run's after any
    // earlier run's last.
    const lookups = useRef<Promise<void>>(Promise.resolve());
    const [lookupFailed, setLookupFailed] = useState<string | null>(null);
    useEffect(() => {
        // eslint-disable-next-line react-hooks/set-state-in-effect -- synchronize existing per-view UI state after a prop or client-mount change
        setLookupFailed(null);
        if (!isPatchField || !datasetId) return;
        const allKeys = new Set<string>();
        if (tileHighlightKeys) for (const k of tileHighlightKeys) allKeys.add(k);
        for (const k of selectedPatchKeys) allKeys.add(k);
        if (allKeys.size === 0) return;

        // Find keys not in base points
        const baseKeySet = new Set<string>();
        if (basePoints.fieldNames) for (let i = 0; i < basePoints.count; i++) baseKeySet.add(`${basePoints.ids[i]}_${basePoints.fieldNames[i]}`);
        const extraKeySet = new Set(extraPoints.map(p => p.field_name ? `${p.sample_id}_${p.field_name}` : ''));
        const missing: Array<{ sample_id: number; field_name: string }> = [];
        for (const key of allKeys) {
            if (baseKeySet.has(key) || extraKeySet.has(key)) continue;
            const sepIdx = key.indexOf('_');
            missing.push({ sample_id: parseInt(key.substring(0, sepIdx)), field_name: key.substring(sepIdx + 1) });
        }
        if (missing.length === 0) return;

        let cancelled = false;
        // A tile is its field's name and some 40 bytes more in the request.
        const piece = Math.floor(600_000 / (embeddingField.length + 50));
        lookups.current = lookups.current.then(async () => {
            // Each hand-over makes the page work out all its points again (their keys, columns, 3D frame and layers):
            // piece by piece, 25 pieces for half of a map of 665,920 points shown at 30% kept it busy for 12 s. So
            // the pieces are kept and handed over when what has come has doubled, and at the end: 6 hand-overs for
            // those 25. What has come is handed over before a failure is said, too.
            let kept: ScatterRow[] = [], handed = 0;
            const hand = () => {
                if (cancelled || kept.length === 0) return;
                const rows = kept;
                kept = [];
                handed += rows.length;
                addExtraPoints(readOn, prev => {
                    const existingKeys = new Set(prev.map(p => p.field_name ? `${p.sample_id}_${p.field_name}` : ''));
                    const newPts = rows.filter(p => !existingKeys.has(`${p.sample_id}_${p.field_name}`));
                    return newPts.length > 0 ? [...prev, ...newPts] : prev;
                });
            };
            try {
                for (let at = 0; at < missing.length && !cancelled; at += piece) {
                    // Asked again after a network error while these patches are still wanted (readAgain, lib/api.ts).
                    const data = await lookupPatchCoordinates(datasetId, missing.slice(at, at + piece), { stillWanted: () => !cancelled }, ask3d);
                    kept = kept.concat(data.points);
                    if (kept.length >= handed) hand();
                }
            } finally {
                hand();
            }
        }).catch(e => {
            if (!cancelled) setLookupFailed(e instanceof Error ? e.message : String(e));
        });
        return () => { cancelled = true; };
        // eslint-disable-next-line react-hooks/exhaustive-deps -- extraPoints is read only to skip already-fetched keys; the effect is triggered by the requested keys/field/dataset, and re-running on extraPoints (which this effect itself sets) would issue redundant lookups
    }, [isPatchField, datasetId, embeddingField, tileHighlightKeys, selectedPatchKeys, basePoints, ask3d, readOn, addExtraPoints]);

    // Close sample picker on outside click
    useEffect(() => {
        if (!samplePickerOpen) return;
        const handler = (e: MouseEvent) => {
            if (samplePickerRef.current && !samplePickerRef.current.contains(e.target as Node)) {
                setSamplePickerOpen(false);
            }
        };
        document.addEventListener('mousedown', handler);
        return () => document.removeEventListener('mousedown', handler);
    }, [samplePickerOpen]);

    // The base points with the looked-up ones after them
    const points = useMemo(() => {
        if (extraPoints.length === 0) return basePoints;
        // For patches, dedup by (sample_id, field_name); for whole-image, by sample_id
        let fresh: ScatterRow[];
        if (isPatchField) {
            const baseKeySet = new Set<string>();
            for (let i = 0; i < basePoints.count; i++) {
                const fieldName = basePoints.fieldNames?.[i];
                baseKeySet.add(fieldName ? `${basePoints.ids[i]}_${fieldName}` : `${basePoints.ids[i]}`);
            }
            fresh = extraPoints.filter(p => !baseKeySet.has(p.field_name ? `${p.sample_id}_${p.field_name}` : `${p.sample_id}`));
        } else {
            fresh = extraPoints.filter(p => !baseHas(p.sample_id));
        }
        return appendPoints(basePoints, valuesFor(pointsFromRows(fresh, colourKeys), colourKeys));
    }, [basePoints, baseHas, extraPoints, isPatchField, colourKeys]);

    // Compute extent from base points only (stable across extra point additions)
    const extent = useMemo(() => {
        if (basePoints.count === 0) return null;
        const { xs, ys } = basePoints;
        let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
        for (let i = 0; i < basePoints.count; i++) {
            if (xs[i] < minX) minX = xs[i];
            if (xs[i] > maxX) maxX = xs[i];
            if (ys[i] < minY) minY = ys[i];
            if (ys[i] > maxY) maxY = ys[i];
        }
        return { minX, maxX, minY, maxY };
    }, [basePoints]);

    // Normalize all points using the base extent, into two more columns beside the points' own:
    // read coords as norm.nx[i]/norm.ny[i].
    const norm = useMemo(() => {
        if (!extent || points.count === 0) return { nx: new Float32Array(0), ny: new Float32Array(0) };
        const rangeX = extent.maxX - extent.minX || 1;
        const rangeY = extent.maxY - extent.minY || 1;
        const n = points.count;
        const nx = new Float32Array(n);
        const ny = new Float32Array(n);
        for (let i = 0; i < n; i++) {
            nx[i] = (points.xs[i] - extent.minX) / rangeX;
            ny[i] = (points.ys[i] - extent.minY) / rangeY;
        }
        return { nx, ny };
    }, [points, extent]);

    // The points' places in the 3D layout, set into one frame for drawing (null: they came without). Its `missing`
    // counts the points that have no place in it: they are not drawn in 3D, and the panel says how many.
    const framed3 = useMemo(() => framedPlaces3(points, basePoints), [points, basePoints]);
    // The 3D view needs the WebGL drawing. `shownView` is the chosen view where it can be shown.
    const no3dReason = drawing !== 'webgl'
        ? 'The 3D view needs WebGL2, which this browser does not give this page'
        : undefined;
    const shownView = wantedView === '3d' && !no3dReason ? '3d' : '2d';
    // The loaded points came with their 3D places, and none of them has one: the map has no 3D layout to show, though
    // it may still carry the id of one (every place was lost when the field's vectors were replaced).
    const noPlaces3 = !!basePoints.places3 && !!framed3 && framed3.missing >= points.count;
    // The points are in 3D, or on their way there: the map has a 3D layout, the loaded points' places have come
    // (a point looked up with its place may arrive before they do) and some point has one.
    const in3d = shownView === '3d' && !!mapLayout3 && !!basePoints.places3 && !!framed3 && !noPlaces3;

    // The legend's data and each value's colour (lib/scatter-points.ts). Keyed on the coloured field's type
    // (colorFieldType, above), not the whole schema: the schema gets a new identity each time a sidebar field's stats
    // arrive, and new stats repaint every point (also with no colour field chosen, and in the middle of a lasso drag).
    const colorStats = useMemo(
        () => (shownColorField ? colourStats(points, colorFieldType === 'number') : NO_COLOUR_STATS),
        [points, shownColorField, colorFieldType],
    );
    // A value's colour, for the points and the legend alike. A different value's colour is worked out once, not once
    // for each of its points.
    const colours = useMemo(() => valueColours(colorStats), [colorStats]);
    const getColorForValue = colours.css;

    // Canvas backing-store size tracked in state so BOTH the layer precompute and the
    // draw can use it (a canvas doesn't reflow like the DOM grid — it needs an explicit
    // resize + redraw). ResizeObserver is rAF-coalesced and skips no-op size changes.
    const [canvasSize, setCanvasSize] = useState({ w: 0, h: 0 });
    useEffect(() => {
        const el = containerRef.current;
        if (!el) return;
        const rect = el.getBoundingClientRect();
        setCanvasSize({ w: rect.width, h: rect.height });
        let raf = 0;
        const ro = new ResizeObserver(() => {
            cancelAnimationFrame(raf);
            raf = requestAnimationFrame(() => {
                const r = el.getBoundingClientRect();
                setCanvasSize(prev => (prev.w === r.width && prev.h === r.height ? prev : { w: r.width, h: r.height }));
            });
        });
        ro.observe(el);
        return () => { cancelAnimationFrame(raf); ro.disconnect(); };
    }, []);

    // Which layers each point is drawn in (lib/scatter-gl.ts). Both drawings read these, so they cannot disagree.
    const pointLayers = useMemo(() => scatterLayers(points.ids, points.fieldNames, {
        selectedIds: selectedIdSet,
        selectedPatchKeys,
        highlightedIds: highlightedIdSet,
        patchHighlightKeys: tileHighlightKeys,
    }), [points, selectedIdSet, highlightedIdSet, tileHighlightKeys, selectedPatchKeys]);

    // WebGL: each point's colour as three bytes. Built when the points or their colouring change, not on a selection.
    const pointColors = useMemo(() => {
        if (drawing !== 'webgl') return NO_BYTES;
        if (!shownColorField) {
            const plain = new Uint8Array(points.count * 3);
            for (let at = 0; at < plain.length; at += 3) plain.set(PLAIN_BYTES, at);
            return plain;
        }
        return pointColourBytes(points, colours.bytes);
    }, [points, colours, shownColorField, drawing]);

    // Canvas 2D only (WebGL keeps the points on the GPU and needs none of this).
    // Precompute draw layers in PIXEL space (offset by +20, scaled by the canvas size),
    // keyed off everything EXCEPT the transform. Pan/zoom only change `transform`, which
    // is applied with ctx.translate/scale at draw time — so the per-point work (color
    // resolution, selection tests, bucketing) is
    // done ONCE here per data/color/selection/size change instead of on every frame.
    const renderLayers = useMemo(() => {
        const drawW = canvasSize.w - 40;
        const drawH = canvasSize.h - 40;
        const empty = {
            bg: [] as Array<{ color: string; coords: Float32Array }>,
            highlight: new Float32Array(0),
            patch: new Float32Array(0),
            selected: [] as Array<{ color: string; coords: Float32Array }>,
        };
        if (drawing !== 'canvas2d' || drawW <= 0 || drawH <= 0 || points.count === 0 || norm.nx.length !== points.count) return empty;
        const colourAt = (i: number) => (shownColorField ? colours.css(valueAt(points, i)) : PLAIN_COLOUR);

        const { nx, ny } = norm;
        const bgMap = new Map<string, number[]>();
        const selMap = new Map<string, number[]>();
        const highlight: number[] = [];
        const patch: number[] = [];

        for (let i = 0; i < points.count; i++) {
            const px = nx[i] * drawW + 20;
            const py = ny[i] * drawH + 20;
            const layers = pointLayers[i];

            // 1. Background — everything not selected and not (checkbox-)highlighted
            if (layers & LAYER_BACKGROUND) {
                const color = colourAt(i);
                let b = bgMap.get(color);
                if (!b) { b = []; bgMap.set(color, b); }
                b.push(px, py);
            }
            // 2. Highlighted checkboxes — highlighted and not sample-selected
            if (layers & LAYER_HIGHLIGHT) highlight.push(px, py);
            // 2b. Patch search results
            if (layers & LAYER_PATCH) patch.push(px, py);
            // 3. Selected (brushed)
            if (layers & LAYER_SELECTED) {
                const color = colourAt(i);
                let b = selMap.get(color);
                if (!b) { b = []; selMap.set(color, b); }
                b.push(px, py);
            }
        }

        const toLayers = (m: Map<string, number[]>) =>
            Array.from(m, ([color, arr]) => ({ color, coords: Float32Array.from(arr) }));
        return {
            bg: toLayers(bgMap),
            highlight: Float32Array.from(highlight),
            patch: Float32Array.from(patch),
            selected: toLayers(selMap),
        };
    }, [norm, points, colours, shownColorField, pointLayers, canvasSize, drawing]);

    // WebGL: the drawer of this canvas, for as long as the canvas is the WebGL one. A browser that gives no WebGL2
    // context, or loses it later, gets the Canvas 2D drawing below instead.
    useEffect(() => {
        const canvas = canvasRef.current;
        if (drawing !== 'webgl' || !canvas) return;
        const gl = createScatterGl(canvas, () => setDrawing('canvas2d'));
        if (!gl) {
            setDrawing('canvas2d');
            return;
        }
        scatterGl.current = gl;
        return () => { gl.destroy(); scatterGl.current = null; };
    }, [drawing]);
    // WebGL: the points go to the GPU when they change, each part by itself: a selection uploads one byte a point.
    // These run before the draw below, and again after the drawer is made anew.
    useEffect(() => { scatterGl.current?.setPositions(norm.nx, norm.ny); }, [norm, drawing]);
    useEffect(() => { scatterGl.current?.setColors(pointColors); }, [pointColors, drawing]);
    useEffect(() => { scatterGl.current?.setLayers(pointLayers); }, [pointLayers, drawing]);
    useEffect(() => { scatterGl.current?.setPlaces3(framed3); }, [framed3, drawing]);

    // The 3D view's cameras follow the panel's size: the one on screen, and the one the 3D view was left with.
    useEffect(() => {
        const { w, h } = canvasSize;
        const was = cameraSize.current;
        // A panel squeezed so small that it has no room for the layout (sceneFrame) is not a size the cameras are for:
        // taken as one, there would be nothing to convert from when the panel opens again.
        if (sceneFrame(w, h).size <= 0 || (was.w === w && was.h === h)) return;
        cameraSize.current = { w, h };
        if (was.w <= 0 || was.h <= 0) return;
        if (lastCamera3.current) lastCamera3.current = cameraForSize(lastCamera3.current, was.w, was.h, w, h);
        const shown = spaceRef.current;
        // On the way between the views the flight below makes the camera anew for the size now, frame by frame.
        if (shown && shown.blend === 1) putSpace({ camera: cameraForSize(shown.camera, was.w, was.h, w, h), blend: 1 });
    }, [canvasSize, putSpace]);

    // The flight between the two views: the points go from the flat map to their 3D places (or back) while the camera
    // goes from where the 2D view has it (flatCamera: the map does not jump) to where the 3D view was left, or to a
    // first look at the whole layout. Run when the view to show changes; a flight under way turns round where it is.
    useEffect(() => {
        const { w, h } = canvasSize;
        if (drawing !== 'webgl') {
            // The Canvas 2D drawing has no camera: a context lost in the 3D view leaves the 2D map, as the 2D view has it.
            flightAt.current = 0;
            if (spaceRef.current) putSpace(null);
            return;
        }
        if (w <= 0 || h <= 0) return;
        const goal = in3d ? 1 : 0;
        const from = flightAt.current;
        if (from === goal) return;
        const reach = framed3?.reach ?? 0;
        const began = performance.now();
        const lasts = FLIGHT_MS * Math.abs(goal - from);
        let raf = 0;
        const step = (now: number) => {
            const done = Math.min(1, (now - began) / lasts);
            const blend = from + (goal - from) * done;
            flightAt.current = blend;
            const eased = ease(blend);
            // Both ends for the canvas as it is in this frame: the panel may change size during the flight.
            const size = cameraSize.current.w > 0 ? cameraSize.current : { w, h };
            const flat = flatCamera(transform, size.w, size.h);
            const deep = lastCamera3.current ?? wholeCamera(size.w, size.h, reach);
            putSpace(blend <= 0 ? null : { camera: mixedCamera(flat, deep, eased), blend: eased });
            if (done < 1) raf = requestAnimationFrame(step);
        };
        raf = requestAnimationFrame(step);
        return () => cancelAnimationFrame(raf);
        // eslint-disable-next-line react-hooks/exhaustive-deps -- a flight starts when the view to show changes; the canvas size and the 2D view are read where it starts and must not start it again
    }, [in3d, drawing, canvasSize.w > 0 && canvasSize.h > 0, putSpace]);

    // Draw loop — replays the precomputed layers under the current transform. rAF-coalesced
    // so a burst of pan/zoom events (wheel, mousemove) collapses to one redraw per frame.
    useEffect(() => {
        const { w, h } = canvasSize;
        if (w <= 0 || h <= 0) return;
        if (drawing === 'webgl') {
            // The points are on the GPU already: a frame is the view and one draw per layer in use.
            const raf = requestAnimationFrame(() => scatterGl.current?.draw({
                width: w, height: h, zoom: transform.k, panX: transform.x, panY: transform.y, dimmed: selectedIdSet.size > 0,
                space: space
                    ? { matrix: cameraMatrix(space.camera, w, h), distance: space.camera.distance, blend: space.blend, frame: sceneFrame(w, h) }
                    : undefined,
            }));
            return () => cancelAnimationFrame(raf);
        }
        const canvas = canvasRef.current;
        const ctx = canvas?.getContext('2d');
        if (!canvas || !ctx) return;

        const raf = requestAnimationFrame(() => {
            // Reassigning canvas.width/height resets all context state each frame (incl.
            // line dash) and clears the backing store.
            canvas.width = w;
            canvas.height = h;

            ctx.fillStyle = '#18181b'; // zinc-950
            ctx.fillRect(0, 0, w, h);

            ctx.save();
            ctx.translate(transform.x, transform.y);
            ctx.scale(transform.k, transform.k);

            const hasSelection = selectedIdSet.size > 0;
            const pointSize = Math.max(1, 2 / transform.k);
            const half = pointSize / 2;

            // 1. Background — one OPAQUE fillRect per point, grouped by color.
            //
            // NOT one big path of rect()s + a single fill(): filling a path made of N subpaths
            // is superlinear in N, and this redraws on EVERY pan/zoom frame (transform is a dep
            // of this effect). Individual fillRect calls avoid building that combined path.
            for (const { color, coords } of renderLayers.bg) {
                ctx.fillStyle = color;
                for (let i = 0; i < coords.length; i += 2) {
                    ctx.fillRect(coords[i] - half, coords[i + 1] - half, pointSize, pointSize);
                }
            }

            // 1b. Dim the background when there's a selection — as ONE scrim over the layer
            // just drawn, NOT via globalAlpha on each point. Per-point alpha composites once
            // per OVERLAPPING point (1-0.85^n), so dense clusters saturate back to full
            // brightness and the dim silently stops working; the old single-path fill got this
            // right for free because it filled the union once. The scrim is exact and O(1):
            // over the #18181b backdrop, painting C opaque then 85% backdrop on top yields
            // 0.15*C + 0.85*backdrop — pixel-identical to drawing C at globalAlpha 0.15, for
            // overlapping and non-overlapping points alike. Screen space, so it covers the
            // canvas regardless of pan/zoom, and it lands BEFORE the highlight/selected layers
            // so those stay at full opacity.
            if (hasSelection) {
                ctx.save();
                ctx.setTransform(1, 0, 0, 1, 0, 0);
                ctx.fillStyle = 'rgba(24, 24, 27, 0.85)'; // #18181b (zinc-950) at 1 - 0.15
                ctx.fillRect(0, 0, w, h);
                ctx.restore();
            }

            // 2. Highlighted checkboxes — cyan dots
            const hl = renderLayers.highlight;
            if (hl.length > 0) {
                ctx.fillStyle = '#00ffff';
                ctx.strokeStyle = '#ffffff';
                ctx.lineWidth = 2 / transform.k;
                const r = 8 / transform.k;
                for (let i = 0; i < hl.length; i += 2) {
                    ctx.beginPath();
                    ctx.arc(hl[i], hl[i + 1], r, 0, Math.PI * 2);
                    ctx.fill();
                    ctx.stroke();
                }
            }

            // 2b. Patch search results — amber dots
            const pa = renderLayers.patch;
            if (pa.length > 0) {
                ctx.fillStyle = '#f59e0b';
                ctx.strokeStyle = '#ffffff';
                ctx.lineWidth = 1.5 / transform.k;
                const r = 6 / transform.k;
                for (let i = 0; i < pa.length; i += 2) {
                    ctx.beginPath();
                    ctx.arc(pa[i], pa[i + 1], r, 0, Math.PI * 2);
                    ctx.fill();
                    ctx.stroke();
                }
            }

            // 3. Selected (brushed) — full opacity, point color, white stroke.
            //
            // Square markers (fillRect + strokeRect), NOT circles: a lasso over the dense
            // centre selects hundreds of thousands of points, and beginPath+arc+fill+stroke
            // per point cost 877ms/frame at 252k selected vs 269ms for this — on every pan
            // frame. Keeps the white outline that makes a small selection easy to spot.
            if (hasSelection) {
                ctx.strokeStyle = '#ffffff';
                ctx.lineWidth = 1 / transform.k;
                const r = 5 / transform.k;
                const d = r * 2;
                for (const { color, coords } of renderLayers.selected) {
                    ctx.fillStyle = color;
                    for (let i = 0; i < coords.length; i += 2) {
                        ctx.fillRect(coords[i] - r, coords[i + 1] - r, d, d);
                        ctx.strokeRect(coords[i] - r, coords[i + 1] - r, d, d);
                    }
                }
            }

            ctx.restore();
        });
        return () => cancelAnimationFrame(raf);
    }, [renderLayers, transform, selectedIdSet, canvasSize, drawing, norm, pointColors, pointLayers, space, framed3]);

    // Lasso outline (screen space) on the overlay canvas. Each mouse move during a shift-drag adds a
    // vertex; drawing it on the points canvas would repaint every point per move.
    // This redraws only the outline.
    useEffect(() => {
        const overlay = overlayRef.current;
        const ctx = overlay?.getContext('2d');
        if (!overlay || !ctx) return;
        const { w, h } = canvasSize;
        if (w <= 0 || h <= 0) return;

        const raf = requestAnimationFrame(() => {
            if (overlay.width !== w || overlay.height !== h) {
                overlay.width = w;
                overlay.height = h;
            }
            ctx.clearRect(0, 0, w, h);
            if (selectionPolygon.length === 0) return;
            ctx.beginPath();
            ctx.moveTo(selectionPolygon[0].x, selectionPolygon[0].y);
            for (let i = 1; i < selectionPolygon.length; i++) {
                ctx.lineTo(selectionPolygon[i].x, selectionPolygon[i].y);
            }
            if (!isSelecting) ctx.closePath();

            ctx.strokeStyle = 'white';
            ctx.lineWidth = 1;
            ctx.setLineDash([5, 5]);
            ctx.stroke();

            ctx.fillStyle = 'rgba(255, 255, 255, 0.1)';
            ctx.fill();
        });
        return () => cancelAnimationFrame(raf);
    }, [selectionPolygon, isSelecting, canvasSize]);

    // Persist the sample % as the last working value ONLY once the CURRENT sample's data
    // has settled (nothing on its way, so not stale placeholder data mid-refetch) and rendered,
    // and clear the crash sentinel. The draw effect above runs first, so a render crash
    // leaves the sentinel set -> small-sample recovery on reload.
    useEffect(() => {
        if (settled && norm.nx.length > 0) {
            try { localStorage.setItem(storageKey, String(samplePct)); } catch { /* ignore */ }
            try { sessionStorage.removeItem(attemptKey); } catch { /* ignore */ }
        }
    }, [samplePct, storageKey, attemptKey, norm.nx.length, settled]);

    // Normal teardown clears the attempt sentinel; a crash (tab killed) skips this cleanup,
    // so the leftover sentinel triggers small-sample recovery on the next mount. A reload or
    // navigation mid-load skips React's cleanup too, but fires pagehide, which a crash doesn't.
    useEffect(() => {
        const clear = () => { try { sessionStorage.removeItem(attemptKey); } catch { /* ignore */ } };
        window.addEventListener('pagehide', clear);
        return () => { window.removeEventListener('pagehide', clear); clear(); };
    }, [attemptKey]);

    // The 3D view's camera, moved by the pointer.
    const putCamera = (camera: ScatterCamera) => {
        lastCamera3.current = camera;
        putSpace({ camera, blend: 1 });
    };
    // The place of the scene under the pointer: at the depth of the nearest point drawn there, or over empty space at
    // the depth of what the camera looks at. Turning and zooming go around it, so one can go into a part of the cloud.
    const placeUnder = (camera: ScatterCamera, sx: number, sy: number) => {
        const { w, h } = canvasSize;
        const depth = (framed3 ? depthUnder(cameraMatrix(camera, w, h), framed3, sceneFrame(w, h), sx, sy, w, h) : null) ?? camera.distance;
        return placeAt(camera, sx, sy, depth, w, h);
    };

    // Interaction Handlers
    const handleMouseDown = (e: React.MouseEvent) => {
        // The camera as it is now (spaceRef), not as it was at the last render: several pointer events may come
        // between two renders, and each must go on from where the one before left the camera.
        const now3 = spaceRef.current;
        if (now3 && !(e.shiftKey && now3.blend === 1)) {
            // On the way between the views nothing is moved. (Shift in the 3D view is the lasso's, below, as in 2D.)
            if (now3.blend < 1) return;
            const sx = e.nativeEvent.offsetX, sy = e.nativeEvent.offsetY;
            if (e.button === 2) {
                drag3.current = { x: e.clientX, y: e.clientY };
            } else {
                const pivot = placeUnder(now3.camera, sx, sy);
                drag3.current = { x: e.clientX, y: e.clientY, turn: { pivot, seen: seenFrom(now3.camera, pivot) } };
                setPivotAt({ x: sx, y: sy });
            }
            return;
        }
        if (e.shiftKey) {
            lassoOn3d.current = !!now3;
            setIsSelecting(true);
            setSelectionPolygon([{ x: e.nativeEvent.offsetX, y: e.nativeEvent.offsetY }]);
        } else {
            setIsDragging(true);
            setLastPos({ x: e.clientX, y: e.clientY });
        }
    };

    const handleMouseMove = (e: React.MouseEvent) => {
        const held = drag3.current, now3 = spaceRef.current;
        if (held && now3) {
            const dx = e.clientX - held.x, dy = e.clientY - held.y;
            drag3.current = { ...held, x: e.clientX, y: e.clientY };
            putCamera(held.turn
                ? turnedAround(now3.camera, held.turn.pivot, held.turn.seen, dx, dy)
                : moved(now3.camera, dx, dy, canvasSize.h));
            return;
        }
        if (isDragging) {
            const dx = e.clientX - lastPos.x;
            const dy = e.clientY - lastPos.y;
            setTransform(t => ({ ...t, x: t.x + dx, y: t.y + dy }));
            setLastPos({ x: e.clientX, y: e.clientY });
        } else if (isSelecting) {
            const nx = e.nativeEvent.offsetX, ny = e.nativeEvent.offsetY;
            setSelectionPolygon(prev => {
                if (prev.length > 0) {
                    const last = prev[prev.length - 1];
                    if (Math.abs(nx - last.x) + Math.abs(ny - last.y) < 3) return prev;
                }
                return [...prev, { x: nx, y: ny }];
            });
        }
    };

    const handleMouseUp = () => {
        if (drag3.current) {
            drag3.current = null;
            setPivotAt(null);
        }
        const now3 = spaceRef.current;
        if (isSelecting && lassoOn3d.current) {
            // A lasso begun on the 3D view is a lasso of that view or nothing: it is never read as one on the 2D map,
            // whatever the view has become while it was drawn (then it is dropped, and the selection stays).
            lassoOn3d.current = false;
            const { w, h } = canvasSize;
            const on3d = now3 && now3.blend === 1 && framed3 && points.places3 ? { camera: now3.camera, places: points.places3, framed: framed3 } : null;
            // No cut: the outline goes around nothing, which is a Shift+Click (also one that slipped by a pixel).
            const cut = on3d && regionCut(on3d.camera, w, h, sceneFrame(w, h), on3d.framed, selectionPolygon);
            // The selection ends, and its lassos with it (cuts3: the page's selection is no longer the one they made).
            const endSelection = () => {
                onSelection([], null);
                if (isPatchField) {
                    setPicked(null);
                    onPatchSelection?.(new Map());
                }
            };
            if (on3d && cut) {
                // Every point the view draws inside the outline, whatever its depth, and of those only the ones the
                // lassos before it took too. The same test the server applies to every point of the map
                // (lib/scatter-camera.ts), here on the points the page holds, so the selection shows at once.
                const cuts = [...cuts3, cut];
                const { xs, ys, zs } = on3d.places;
                const inside: number[] = [];
                const patchKeys = new Set<string>();
                for (let i = 0; i < points.count; i++) {
                    if (!insideCuts(cuts, xs[i], ys[i], zs[i])) continue;
                    inside.push(points.ids[i]);
                    if (isPatchField && points.fieldNames) patchKeys.add(`${points.ids[i]}_${points.fieldNames[i]}`);
                }
                // On a patch map a sample is in once, however many of its tiles are.
                const taken = isPatchField ? [...new Set(inside)] : inside;
                if (taken.length === 0 && !isSampled) {
                    // Every point of the map is drawn and none is inside this lasso and the ones before it: the
                    // selection ends as on a Shift+Click, and the next lasso begins anew. Kept, these lassos would
                    // cut every later one down to nothing as well, and with nothing selected no chip would say that
                    // they are in force. (On a sampled map the region stays: it may hold points the page was not
                    // given, and the page's chip for the region says that it is there.)
                    endSelection();
                } else {
                    setSelection3({ cuts, ids: taken, field: embeddingField, layout3: mapLayout3 });
                    onSelection(taken);
                    if (isPatchField) handTiles(patchKeys, taken);
                    // A sampled scatter shows some of the map's points: the region itself is the selection then,
                    // applied by the server to all of them, with the 3D layout it was drawn on.
                    if (isSampled) {
                        onSelection(taken, { field: embeddingField, polygon: [], token: '', total: 0, cuts, layout3Id: mapLayout3 });
                        if (isPatchField) setAsking({ area: { cuts }, ids: taken, of: readAs });
                    }
                }
            } else if (on3d) {
                endSelection();  // Shift+Click clears the selection and its lassos, as on the 2D map
            }
            setSelectionPolygon([]);
            setIsDragging(false);
            setIsSelecting(false);
            return;
        }
        // A lasso on the 2D map: an outline that goes around something (lib/lasso-outline.ts). Anything less is a click.
        if (isSelecting && goesAround(selectionPolygon) && containerRef.current) {
            const { width, height } = containerRef.current.getBoundingClientRect();
            const drawW = width - 40;
            const drawH = height - 40;

            // First, find visible sample IDs inside polygon (instant feedback)
            const visibleSelectedIds: number[] = [];
            const patchKeys = new Set<string>();
            const { nx, ny } = norm;
            for (let i = 0; i < points.count; i++) {
                const px = (nx[i] * drawW + 20) * transform.k + transform.x;
                const py = (ny[i] * drawH + 20) * transform.k + transform.y;
                if (insideOutline(px, py, selectionPolygon)) {
                    visibleSelectedIds.push(points.ids[i]);
                    const fieldName = points.fieldNames?.[i];
                    if (fieldName) patchKeys.add(`${points.ids[i]}_${fieldName}`);
                }
            }

            // Show visible selection immediately (deduplicate sample_ids)
            const dedupVisibleIds = [...new Set(visibleSelectedIds)];
            onSelection(dedupVisibleIds);
            // For patch embeddings, the specific patches too
            if (isPatchField) handTiles(patchKeys, dedupVisibleIds);

            // If sampled, the scatter shows only a subset, so the lasso must select the FULL
            // area (not just the visible points). Convert the screen polygon to UMAP coords.
            if (isSampled && extent) {
                const rangeX = extent.maxX - extent.minX || 1;
                const rangeY = extent.maxY - extent.minY || 1;
                const umapPolygon: [number, number][] = selectionPolygon.map(sp => {
                    const nx = ((sp.x - transform.x) / transform.k - 20) / drawW;
                    const ny = ((sp.y - transform.y) / transform.k - 20) / drawH;
                    return [extent.minX + nx * rangeX, extent.minY + ny * rangeY];
                });

                // The live `embedding_polygon` filter does all the work at query time, so there's NO server
                // round-trip for it: the lasso completes instantly. (token/total unused; the polygon is the filter.)
                // Patch fields still need the server to enumerate the matched patches: asked beside it.
                onSelection(dedupVisibleIds, { field: embeddingField, polygon: umapPolygon, token: '', total: 0, layoutId: mapLayout, modelId: mapModel ?? null });
                if (isPatchField) setAsking({ area: { polygon: umapPolygon }, ids: dedupVisibleIds, of: readAs });
            }

            setSelectionPolygon([]);
        } else if (isSelecting) {
            setSelectionPolygon([]);
            if (!goesAround(selectionPolygon)) {
                onSelection([], null);  // cancelled lasso → clear the region filter too
                setPicked(null);
                onPatchSelection?.(new Map<number, Array<{ row: number; col: number; scale: string }>>());
            }
        }

        setIsDragging(false);
        setIsSelecting(false);
    };

    // Handle wheel with non-passive listener to allow preventDefault
    useEffect(() => {
        const canvas = canvasRef.current;
        if (!canvas) return;

        const onWheel = (e: WheelEvent) => {
            e.preventDefault();

            const now3 = spaceRef.current;
            if (now3) {
                if (now3.blend < 1) return;  // on the way between the views
                // Toward the place under the pointer, kept while the wheel keeps turning at one spot: looked for anew
                // on every notch, it would be a farther point each time the nearer ones passed the camera.
                const at = performance.now();
                let anchor = zoomAnchor.current;
                if (!anchor || at - anchor.at > 300 || anchor.x !== e.offsetX || anchor.y !== e.offsetY) {
                    anchor = { x: e.offsetX, y: e.offsetY, at, place: placeUnder(now3.camera, e.offsetX, e.offsetY) };
                }
                anchor.at = at;
                zoomAnchor.current = anchor;
                putCamera(zoomedToward(now3.camera, anchor.place, Math.exp(e.deltaY * 0.0012), canvasSize.h));
                return;
            }

            // Reduced sensitivity for smoother zooming
            const scaleAmount = -e.deltaY * 0.0005;

            setTransform(prevTransform => {
                const newScale = Math.max(0.1, Math.min(50, prevTransform.k * (1 + scaleAmount)));

                // Mouse position relative to canvas
                const mx = e.offsetX;
                const my = e.offsetY;

                // Calculate new position to keep mouse point stationary
                const newX = mx - ((mx - prevTransform.x) / prevTransform.k) * newScale;
                const newY = my - ((my - prevTransform.y) / prevTransform.k) * newScale;

                return { k: newScale, x: newX, y: newY };
            });
        };

        canvas.addEventListener('wheel', onWheel, { passive: false });
        return () => canvas.removeEventListener('wheel', onWheel);
        // eslint-disable-next-line react-hooks/exhaustive-deps -- placeUnder and putCamera are made anew each render from the two values named here
    }, [drawing, framed3, canvasSize]); // Each drawing has its own canvas element: the listener moves with it

    const handleResetZoom = () => {
        if (space) {
            if (space.blend === 1) putCamera(wholeCamera(canvasSize.w, canvasSize.h, framed3?.reach ?? 0));
            return;
        }
        setTransform({ k: 1, x: 0, y: 0 });
    };
    const chooseView = (chosen: '2d' | '3d') => {
        if (chosen === '3d') {
            setWith3d(true);
            setNotMade3d(null);  // the 3D view says it in full, under its button
        }
        setView(chosen);
    };
    // How many of the points on screen the 3D view leaves out: those with no place in the 3D layout.
    const missing3 = in3d ? framed3.missing : 0;
    // What the layouts setting, and whether the map is flat, make of fitting it (lib/map-layouts.ts).
    const state: State | null = dataset
        ? { mapDims: dataset.map_dims, flat: embeddingsData?.flat === true, outside: isPatchField || !!dataset.mirror }
        : null;
    const flatLabel = state && !state.outside && shownView === '2d' && !isPlaceholderData && points.count > 0
        ? flatViewLabel(state.mapDims, state.flat)
        : null;
    const noMapCell = state && fitCell('no-map', state, datasetId, embeddingField);
    const cell3 = state && fitCell(mapLayout3 ? 'none-placed' : 'no-layout', state, datasetId, embeddingField);
    // The empty state of a field with vectors and no map, where the reduction is offered.
    const unreduced = !isLoading && !isFetching && status === 'success' && !!embeddingField && !!availableFields
        && availableFields.length > 0 && points.count === 0 && !(scatterFilters?.filters && scatterFilters.filters.length > 0);
    // Under the reduction's button while that is on screen, and over the controls once the map has replaced it.
    const warningLine = fitWarning?.field === embeddingField && (
        <div data-testid="embeddings-fit-warning" className="text-xs text-amber-300 whitespace-pre-wrap">{fitWarning.message}</div>
    );

    return (
        <div className="h-full flex flex-col bg-zinc-900">
            <div className="px-3 py-2 border-b border-zinc-800 shrink-0 space-y-1.5">
                {crashedWarning && (
                    <div className="flex items-center justify-between gap-2 px-2 py-1 bg-amber-900/40 border border-amber-700/50 rounded text-[11px] text-amber-200">
                        <span>Reduced to a small sample — the previous load may have run out of memory. Increase it when ready.</span>
                        <button onClick={() => setCrashedWarning(false)} className="text-amber-300 hover:text-amber-100 shrink-0" title="Dismiss">✕</button>
                    </div>
                )}
                {/* Row 1: Dropdowns + controls + hint */}
                <div className="flex items-center justify-between gap-2">
                    {/* Wraps, and its lists shrink: a long field name must not push a control out of a narrow panel */}
                    <div className="flex flex-1 flex-wrap items-center gap-2 min-w-0">
                        <h2 className="text-sm font-bold text-white shrink-0">Embeddings</h2>
                        <select
                            value={embeddingField}
                            onChange={(e) => setEmbeddingField(e.target.value)}
                            className="min-w-0 max-w-full bg-zinc-800 border border-zinc-700 text-xs text-white rounded px-2 py-1"
                        >
                            {availableFields && availableFields.length > 0 ? (
                                availableFields.map((f: string) => (
                                    <option key={f} value={f}>{f}</option>
                                ))
                            ) : (
                                <option value="clip">clip (default)</option>
                            )}
                        </select>
                        <select
                            value={colorField}
                            onChange={(e) => setColorField(e.target.value)}
                            className="min-w-0 max-w-max flex-[1_1_8rem] bg-zinc-800 border border-zinc-700 text-xs text-white rounded px-2 py-1"
                        >
                            <option value="">Color by...</option>
                            {isPatchField && (
                                <option value="patch_position">Patch Position</option>
                            )}
                            {schema
                                .filter(f => {
                                    if (f.name === 'tags') return true;
                                    return f.type === 'string' || f.type === 'enum' || f.type === 'number';
                                })
                                .map(f => (
                                    <option key={f.name} value={f.name}>{f.name}</option>
                                ))
                            }
                        </select>
                        <div className="relative" ref={samplePickerRef}>
                            {samplePickerOpen ? (
                                <select
                                    autoFocus
                                    value={samplePct}
                                    onChange={(e) => { setSamplePct(Number(e.target.value)); setSamplePickerOpen(false); }}
                                    onBlur={() => setSamplePickerOpen(false)}
                                    className="bg-zinc-800 border border-zinc-700 text-xs text-white rounded px-2 py-1"
                                >
                                    {[5, 10, 20, 30, 50, 75, 100].map(pct => (
                                        <option key={pct} value={pct}>{pct >= 100 ? 'All' : `${pct}%`}</option>
                                    ))}
                                </select>
                            ) : (
                                <button
                                    onClick={() => setSamplePickerOpen(true)}
                                    className="text-xs px-2 py-1 rounded border bg-zinc-800 border-zinc-700 text-zinc-400 hover:text-white hover:border-zinc-600 transition-colors"
                                >
                                    {!isSampled && points.count > 0
                                        ? 'Sample: All'
                                        : `Sample: ${samplePct >= 100 ? 'All' : `${samplePct}%`}`
                                    }
                                </button>
                            )}
                            {rankStale && (
                                <span
                                    className="text-[10px] text-amber-400"
                                    title="Coordinates were re-projected after the coverage ranks were built. Every point is drawn at its current position; the even-coverage sampling is approximate until the next re-rank."
                                >
                                    coverage stale
                                </span>
                            )}
                            {refittedAt && (
                                <span
                                    data-testid="map-refitted-at"
                                    className="text-[10px] text-zinc-500"
                                    title="This map was re-fitted from all of the field's embeddings (Jobs → Schedules). New samples are placed on it as they arrive."
                                >
                                    Map re-fitted on {new Date(refittedAt).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })}
                                </span>
                            )}
                        </div>
                        {secondFit === embeddingField && (
                            <span data-testid="embeddings-fitting-3d" className="text-[10px] text-cyan-300">{FITTING_3D}</span>
                        )}
                        {notMade3d === embeddingField && shownView === '2d' && make3dError?.field === embeddingField && (
                            <span data-testid="embeddings-3d-not-made" title={make3dError.message} className="text-[10px] text-amber-300">{NOT_MADE_3D}</span>
                        )}
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                        <button
                            onClick={handleResetZoom}
                            className="p-1.5 hover:bg-zinc-800 rounded text-zinc-400 hover:text-white transition-colors"
                            title="Reset Zoom"
                        >
                            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 15 15" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
                                <rect x="2" y="2" width="11" height="11" rx="1" />
                                <path d="M7.5 5v5M5 7.5h5" />
                            </svg>
                        </button>
                    </div>
                </div>
                {/* Row 2: the view, selection + point count + hint. The first row has no room left in a panel a third of
                    the page wide; this one wraps where a narrow panel cannot hold it on one line. */}
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    {/* The map, or its 3D layout: the same points in three dimensions */}
                    <div className="flex shrink-0 rounded border border-zinc-700 overflow-hidden" role="group" aria-label="View">
                        {(['2d', '3d'] as const).map(mode => (
                            <button
                                key={mode}
                                onClick={() => chooseView(mode)}
                                disabled={mode === '3d' && !!no3dReason}
                                aria-pressed={shownView === mode}
                                title={mode === '2d' ? 'The map' : no3dReason ?? "The map's 3D layout: the same points, laid out in three dimensions"}
                                data-testid={`embeddings-view-${mode}`}
                                className={`text-xs px-2 py-0.5 transition-colors disabled:opacity-40 disabled:cursor-not-allowed ${shownView === mode ? 'bg-cyan-600 text-white' : 'bg-zinc-800 text-zinc-400 hover:text-white'}`}
                            >
                                {mode.toUpperCase()}
                            </button>
                        ))}
                    </div>
                    {flatLabel && (
                        <span data-testid="embeddings-flat-label" title={flatLabel.title} className="text-[10px] text-cyan-300 whitespace-nowrap">
                            {flatLabel.text}
                        </span>
                    )}
                    {selectedIds.length > 0 && (
                        <button
                            onClick={() => onSelection([], null)}
                            data-testid="embeddings-selected-count"
                            className="bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-400 hover:text-cyan-300 border border-cyan-500/50 text-xs px-2 py-0.5 rounded flex items-center gap-1 transition-colors"
                            title="Click to clear selection"
                        >
                            <span data-testid="embeddings-selected-text">
                                {selectedIds.length.toLocaleString()} selected{cuts3.length > 1 ? ` · ${cuts3.length} lassos` : ''}
                            </span>
                            <span>✕</span>
                        </button>
                    )}
                    {points.count > 0 && (
                        <span data-testid="embeddings-point-count" className="text-xs text-zinc-500 whitespace-nowrap">
                            {isSampled
                                ? `${(points.count - missing3).toLocaleString()} / ${totalPoints.toLocaleString()} points`
                                : `${(points.count - missing3).toLocaleString()} points`
                            }
                        </span>
                    )}
                    {/* Points with no place in the 3D layout are not drawn in 3D: said, with how many */}
                    {missing3 > 0 && state && (
                        <span
                            data-testid="embeddings-3d-missing"
                            className="text-[10px] text-amber-400 whitespace-nowrap"
                            title={missing3Title(state, datasetId, embeddingField)}
                        >
                            {missing3.toLocaleString()} not in the 3D layout
                        </span>
                    )}
                    {isPatchField && lookupFailed && (
                        <span data-testid="embeddings-lookup-failed" className="text-[10px] text-red-300" title={lookupFailed}>
                            Some selected tiles are not drawn: looking them up failed
                        </span>
                    )}
                    {isPatchField && regionFailed?.ids === selectedIds && (
                        <span data-testid="embeddings-region-failed" className="text-[10px] text-red-300" title={regionFailed.message}>
                            Only the drawn tiles are selected: getting the rest failed
                        </span>
                    )}
                    <span className="flex-1" />
                    <span data-testid="embeddings-hint" className="text-[10px] text-zinc-600">
                        {in3d
                            ? 'Shift+Drag to lasso, again to narrow • Shift+Click to clear • Scroll to zoom • Drag to turn • Right-drag to move'
                            : 'Shift+Drag to lasso • Scroll to zoom • Drag to pan'}
                    </span>
                </div>
                {!unreduced && warningLine}
            </div>
            <div
                ref={containerRef}
                className="flex-1 relative overflow-hidden cursor-crosshair"
            >
                <canvas
                    key={drawing}
                    ref={canvasRef}
                    data-testid="embeddings-canvas"
                    data-drawing={drawing}
                    data-view={space ? (space.blend === 1 ? '3d' : 'between') : '2d'}
                    onMouseDown={handleMouseDown}
                    onContextMenu={(e) => { if (space) e.preventDefault(); }}
                    onMouseMove={handleMouseMove}
                    onMouseUp={handleMouseUp}
                    onMouseLeave={handleMouseUp}
                    // onWheel handled by useEffect for non-passive listener
                    className="absolute inset-0"
                />
                <canvas
                    ref={overlayRef}
                    data-testid="embeddings-lasso-overlay"
                    className="absolute inset-0 pointer-events-none"
                />
                {/* The 3D view turns around this place while the pointer is held */}
                {pivotAt && (
                    <div
                        className="absolute w-3 h-3 -ml-1.5 -mt-1.5 rounded-full border border-white/70 pointer-events-none"
                        style={{ left: pivotAt.x, top: pivotAt.y }}
                    />
                )}

                {/* Loading State */}
                {(isLoading || isFetching) && (
                    <div className="absolute inset-0 flex items-center justify-center bg-zinc-900/80 backdrop-blur-sm">
                        <div className="text-center">
                            <svg className="w-8 h-8 text-cyan-400 animate-spin mx-auto mb-2" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                            </svg>
                            <div className="text-sm text-zinc-400">Loading embeddings...</div>
                        </div>
                    </div>
                )}

                {/* A colour field's values on their way, or not read: the map is on screen in its plain colour meanwhile,
                    and this is where the legend will be. A failure is said, with a way to ask again. */}
                {coloursLoading && !isFetching && (
                    <div data-testid="embeddings-colours-loading" className="absolute top-4 right-4 flex items-center gap-2 bg-zinc-900/90 backdrop-blur-sm border border-zinc-700 rounded-lg px-3 py-2 text-xs text-zinc-300">
                        <svg className="w-3.5 h-3.5 text-cyan-400 animate-spin" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4"></circle>
                            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                        </svg>
                        Loading colours for {colorField}...
                    </div>
                )}
                {coloursFailed && !isFetching && (
                    <div data-testid="embeddings-colours-failed" className="absolute top-4 right-4 flex items-center gap-2 bg-zinc-900/90 backdrop-blur-sm border border-zinc-700 rounded-lg px-3 py-2 text-xs text-red-300">
                        Could not load the values of {colorField}
                        <button onClick={() => { void colouredMap.refetch(); }} className="px-2 py-0.5 rounded bg-cyan-600 hover:bg-cyan-500 text-white font-medium">
                            Retry
                        </button>
                    </div>
                )}

                {/* Error State — distinct from the empty state so a failed load isn't read as
                    "this dataset has no embeddings" (and isn't a silently blank canvas). */}
                {status === 'error' && !isFetching && (
                    <div className="absolute inset-0 flex items-center justify-center bg-zinc-900/80 backdrop-blur-sm">
                        <div className="text-center">
                            <div className="text-sm text-red-300 mb-3">Failed to load embeddings</div>
                            <button
                                onClick={() => refetch()}
                                className="px-3 py-1.5 rounded bg-cyan-600 hover:bg-cyan-500 text-white text-sm font-medium"
                            >
                                Retry
                            </button>
                        </div>
                    </div>
                )}

                {/* Empty State: dataset has NO embedding fields at all (the bare-add_samples
                    case). Without this branch the points query never runs (it's gated on
                    availableFields) and the canvas is a silently blank rectangle. */}
                {availableFields && availableFields.length === 0 && (
                    <div className="absolute inset-0 flex items-center justify-center" data-testid="embeddings-empty-no-fields">
                        <div className="text-center text-zinc-500 max-w-md px-4">
                            <div className="text-sm mb-2 text-zinc-400">No embedding fields on this dataset yet</div>
                            <div className="text-xs mb-3">Compute and upload them with the Python SDK:</div>
                            <pre className="text-left text-xs bg-zinc-900 border border-zinc-700 rounded p-3 text-zinc-300 overflow-x-auto">{`from fridge import Dataset
ds = Dataset.from_id(${datasetId})
ds.compute_embeddings()      # local CLIP — pip install "freedomridge[embeddings]"
ds.compute_visualization()   # UMAP → this scatter`}</pre>
                            <div className="text-xs mt-3">
                                …or ship your own model&apos;s vectors inline at ingest:{' '}
                                <code className="text-zinc-400">add_samples(embeddings=&#123;&quot;myfield&quot;: vec&#125;)</code>
                            </div>
                        </div>
                    </div>
                )}

                {/* Empty State (fields exist, loading completed, zero points). Two causes with
                    different fixes: active filters excluding everything, vs vectors uploaded but
                    never UMAP-reduced (x/y still NULL) — offer the reduction inline for the latter. */}
                {!isLoading && !isFetching && status === 'success' && embeddingField && availableFields && availableFields.length > 0 && points.count === 0 && (
                    <div className="absolute inset-0 flex items-center justify-center">
                        <div className="text-center text-zinc-500 max-w-md px-4" data-testid="embeddings-empty-no-points">
                            {scatterFilters && scatterFilters.filters && scatterFilters.filters.length > 0 ? (
                                <>
                                    <div className="text-sm mb-2">No points match the current filters</div>
                                    <div className="text-xs">Clear or loosen the filters to see this field&apos;s points</div>
                                </>
                            ) : (
                                <>
                                    <div className="text-sm mb-2 text-zinc-400">
                                        <span className="font-mono">{embeddingField}</span> has vectors but no 2-D coordinates yet
                                    </div>
                                    {/* The reduce endpoint needs edit in the dataset: below it the button is disabled and says why */}
                                    {noMapCell && (<>
                                        <button
                                            onClick={() => runReduction(noMapCell.requests)}
                                            disabled={reducing || !!refusal(level, 'edit')}
                                            title={refusal(level, 'edit')}
                                            data-testid="embeddings-run-reduction"
                                            className="px-3 py-1.5 rounded bg-cyan-600 hover:bg-cyan-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium"
                                        >
                                            {reducing ? 'Reducing… (can take minutes)' : noMapCell.button}
                                        </button>
                                        {reduceError && (
                                            <div className="text-xs text-red-300 mt-3 whitespace-pre-wrap" data-testid="embeddings-run-reduction-error">{reduceError}</div>
                                        )}
                                        {unreduced && warningLine}
                                        <div className="text-xs mt-3">
                                            Large field? Run it client-side instead:{' '}
                                            {noMapCell.sdk.map(call => <code key={call} className="text-zinc-400 break-all">{call}</code>)}
                                        </div>
                                    </>)}
                                </>
                            )}
                        </div>
                    </div>
                )}

                {/* The 3D view of a map that has no 3D layout: said, with how to make one. The 2D map stays beneath. */}
                {shownView === '3d' && (!mapLayout3 || noPlaces3) && status === 'success' && !isFetching && points.count > 0 && (
                    <div className="absolute inset-0 flex items-center justify-center bg-zinc-900/80 backdrop-blur-sm" data-testid="embeddings-3d-none">
                        <div className="text-center text-zinc-500 max-w-md px-4">
                            {/* What is known. No layout named: the map has none. One named and no point shown has a place
                                in it: only that, as the points shown may be some of the map's (a filter), and the map's
                                other points may have theirs. Fitting it again then replaces it for every point. */}
                            <div className="text-sm mb-2 text-zinc-400">
                                {mapLayout3
                                    ? <>None of the points shown has a place in the 3D layout of <span className="font-mono">{embeddingField}</span></>
                                    : <><span className="font-mono">{embeddingField}</span> has no 3D layout yet</>}
                            </div>
                            {cell3 && (<>
                                <div className="text-xs mb-3">{cell3.sentence}</div>
                                {cell3.allow3d && (refusal(level, 'manage')
                                    ? <div className="text-xs mb-3">{ALLOW_3D_BY_MANAGER}</div>
                                    : <>
                                        <div className="text-xs mb-3">{ALLOW_3D_SENTENCE}</div>
                                        <button
                                            onClick={() => allow3d.mutate('both')}
                                            disabled={allow3d.isPending}
                                            data-testid="embeddings-allow-3d"
                                            className="px-3 py-1.5 rounded bg-cyan-600 hover:bg-cyan-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium"
                                        >
                                            {ALLOW_3D_BUTTON}
                                        </button>
                                    </>)}
                                {allow3d.isPending && <div className="text-xs mt-3">{MAP_DIMS_CHANGING}</div>}
                                {allow3d.error && <div role="alert" className="text-xs text-red-300 mt-3">{allow3d.error.message}</div>}
                                {/* The server does not fit a patch scale's 3D layout: the SDK does */}
                                {cell3.button && !isPatchField && (
                                    /* The reduce endpoint needs edit in the dataset: below it the button is disabled and says why */
                                    <button
                                        onClick={() => make3dLayout(embeddingField, cell3.requests[0])}
                                        disabled={making3d !== null || !!refusal(level, 'edit')}
                                        title={refusal(level, 'edit')}
                                        data-testid="embeddings-make-3d"
                                        className="px-3 py-1.5 rounded bg-cyan-600 hover:bg-cyan-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium"
                                    >
                                        {making3d === embeddingField ? FITTING_3D : cell3.button}
                                    </button>
                                )}
                                {/* The second fit of a field with no map, where this view offers no button to carry its words */}
                                {!cell3.button && making3d === embeddingField && <div className="text-xs mt-3">{FITTING_3D}</div>}
                                {make3dError?.field === embeddingField && (
                                    <div className="text-xs text-red-300 mt-3 whitespace-pre-wrap" data-testid="embeddings-make-3d-error">{make3dError.message}</div>
                                )}
                                <div className="text-xs mt-3">
                                    {isPatchField ? 'Fit it with the SDK:' : cell3.allow3d ? WITH_THE_SDK : 'Large map? Fit it with the SDK instead:'}{' '}
                                    {cell3.sdk.map(call => <code key={call} className="block text-zinc-400 break-all">{call}</code>)}
                                </div>
                            </>)}
                        </div>
                    </div>
                )}

                {/* Legend */}
                {shownColorField && colorStats && (
                    <div data-testid="embeddings-legend" className="absolute top-4 right-4 bg-zinc-900/90 backdrop-blur-sm border border-zinc-700 rounded-lg p-3 text-xs max-h-64 overflow-y-auto">
                        {/* The heading folds the legend down to itself, off the corner of the map it lies over. The
                            points keep their colours, and the heading still names the field they are coloured by. */}
                        <button
                            type="button"
                            data-testid="embeddings-legend-toggle"
                            aria-expanded={!legendFolded}
                            onClick={() => foldLegend(!legendFolded)}
                            title={legendFolded ? 'Show the legend' : 'Hide the legend (the points stay coloured)'}
                            className={`flex items-center gap-1 font-semibold text-white hover:text-cyan-300 ${legendFolded ? '' : 'mb-2'}`}
                        >
                            <span aria-hidden="true" className="text-zinc-400">{legendFolded ? '▸' : '▾'}</span>
                            {colorField}
                        </button>
                        {legendFolded ? null : colorStats.type === 'number' ? colorStats.hasRange ? (
                            <div className="space-y-1">
                                <div className="flex items-center gap-2">
                                    <div className="w-4 h-4 rounded" style={{ backgroundColor: getColorForValue(colorStats.max) }} />
                                    <span className="text-zinc-300">{colorStats.max.toFixed(2)}</span>
                                </div>
                                <div className="w-4 h-16 rounded" style={{
                                    background: `linear-gradient(to bottom, ${getColorForValue(colorStats.max)}, ${getColorForValue((colorStats.max + colorStats.min) / 2)}, ${getColorForValue(colorStats.min)})`
                                }} />
                                <div className="flex items-center gap-2">
                                    <div className="w-4 h-4 rounded" style={{ backgroundColor: getColorForValue(colorStats.min) }} />
                                    <span className="text-zinc-300">{colorStats.min.toFixed(2)}</span>
                                </div>
                            </div>
                        ) : <div className="text-zinc-500">No compatible numeric values</div> : (
                            <div className="space-y-1 max-w-[200px]">
                                {colorStats.uniqueValues.slice(0, 20).map((value: string) => (
                                    <div key={value} className="flex items-center gap-2">
                                        <div className="w-3 h-3 rounded-full flex-shrink-0" style={{ backgroundColor: getColorForValue(value) }} />
                                        <span className="text-zinc-300 truncate" title={value}>{value}</span>
                                    </div>
                                ))}
                                {colorStats.uniqueValues.length > 20 && (
                                    <div className="text-zinc-500 italic">+{colorStats.uniqueValues.length - 20} more</div>
                                )}
                            </div>
                        )}
                    </div>
                )}

            </div>
        </div>
    );
}
