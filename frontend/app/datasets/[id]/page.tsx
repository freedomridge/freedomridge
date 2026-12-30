'use client';

import { toggleOverlayField } from '@/lib/labels';

import { useState, useEffect, useMemo, useRef, useCallback } from 'react';
import type { Feature, Polygon } from 'geojson';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiError, isRescoringRefusal, getSamples, getDatasetSchema, getDataset, getEmbeddingFields, searchSimilar, searchByImage, searchObjectToPatches, setClassRule, sampleDuplicates, notifySamplesMutated, createSelectionToken, getView, getWorkingView, parseFilterQuery, formatFilterQuery, FilterQueryProblem, listConcepts, type Filters, type Sample, type SchemaField, type DatasetSchemaAnswer, type ComplexFilter, type ViewStage } from '@/lib/api';
import { conceptNames, describeFilter, convertSimpleFiltersToComplex, stageOfFilter, workingViewStages } from '@/lib/filter-utils';
import { filterHasConcept, missingConceptsNotice, sealedValuesNotice, withConceptChips, withoutMissingConcepts, withoutSealedValues } from '@/lib/filter-query';
import { copyLink, datasetAddress, datasetLink, decodeStages, joinQueryParts, LinkError, mayBeText, UNKNOWN_WORKING_VIEW_NOTICE, type DatasetLink } from '@/lib/links';
import { useToast } from '@/contexts/ToastContext';
import { lassoFilter, lassoKey, lassoWarning, regionWithoutLayout, staleLasso } from '@/lib/stale-lasso';
import { type SourceView, mayUpdateView, sameStages, sourceOf } from '@/lib/source-view';
import { defaultViewStages } from '@/lib/default-view';
import { regionTests } from '@/lib/regions';
import { usePatchState } from '@/hooks/usePatchState';
import { useSampleCount } from '@/hooks/useSampleCount';
import Link from 'next/link';
import { useParams, useSearchParams } from 'next/navigation';
import { FilterSidebar, isStatsPending } from '@/components/filter-sidebar';
import { SampleModal } from '@/components/sample-modal';
import { DatasetSettingsModal } from '@/components/dataset-settings-modal';
import { DatasetDescription } from '@/components/dataset-description';
import { SELECT_ALL_TOKEN_THRESHOLD, GUEST_SELECT_ALL_MESSAGE } from '@/components/select-all-button';
import { SimilaritySearchModal } from '@/components/similarity-search-modal';
import { FindUnlabeledModal } from '@/components/find-unlabeled-modal';
import { TagManagementModal } from '@/components/TagManagementModal';
import ViewManager from '@/components/ViewManager';
import { GearIcon, CheckIcon, Cross2Icon, Link2Icon } from '@radix-ui/react-icons';
import { PanelLayout } from '@/components/panel-layout';
import { QueryBuilderBar } from '@/components/query-builder-bar';
import { FindSimilar, DEFAULT_SEARCH_LIMIT, searchLimitOf, type ImageSearchInput, type SearchScope } from '@/components/find-similar';
import { Rocket } from 'lucide-react';
import dynamic from 'next/dynamic';
const MapPanel = dynamic(() => import('@/components/map-panel').then(mod => mod.MapPanel), { ssr: false });

// Above this many matches, Select-All switches from an explicit id list to a server-side
// selection token (weightless). Mirrors FilterContext's 50k persistence cap: at or below it
// an id array is cheap in state/history/POST, and id-based ops (concepts/similarity) work.
import { EmbeddingsPanel } from '@/components/embeddings-panel';
import { DuplicatesPanel } from '@/components/duplicates-panel';
import { ConceptsPanel } from '@/components/concepts-panel';
import { HistogramPanel } from '@/components/histogram-panel';
import { GridPanel, readGridSort, rememberGridSort, subscribeGridSort } from '@/components/grid-panel';
import type { GridMore } from '@/components/dataset-grid';
import { SparseSamplePanel } from '@/components/sparse-sample-panel';
import { ExportDialog } from '@/components/export-dialog';
import { PanelType } from '@/components/panel-content';
import { FilterProvider, sidebarView, useFilters, withGrain, type AddressState, type Grain } from '@/contexts/FilterContext';
import { useUser } from '@/contexts/UserContext';
import { can, refusal } from '@/lib/access-level';
import { readMediaFieldPick, rememberMediaFieldPick, shownMediaField } from '@/lib/media-field-pick';
import { useLiveAddress } from '@/lib/runtime-config';
import { datasetAnswered } from '@/lib/dataset-answer';

import { LoadingScreen, ProtectedRoute } from '@/components/ProtectedRoute';
import { Header } from '@/components/header';
import { DatasetJobs } from '@/components/dataset-jobs';
import { DatasetDeletion } from '@/components/dataset-deletion';
import { DatasetJobHistoryDialog } from '@/components/job-history';
import { MirrorBadge } from '@/components/mirror-badge';

// When the machine's network changes (an address coming or going, e.g. a docker container starting), Chromium
// fails every request still waiting for one of its six connections to the server (net::ERR_NETWORK_CHANGED),
// and right after a dataset opens many wait (thumbnails, counts, the sidebar). fetch then rejects with a
// TypeError before any answer. React Query asks a dropped query again; Select All's requests are its own,
// so it asks again too, instead of failing the whole Select All with an alert.
async function retryDropped<T>(request: () => Promise<T>): Promise<T> {
    for (let attempt = 1; ; attempt++) {
        try {
            return await request();
        } catch (error) {
            if (!(error instanceof TypeError) || attempt === 3) throw error;
            await new Promise(resolve => setTimeout(resolve, 500 * attempt));
        }
    }
}

// Stages the app didn't make (a saved view, the default view, an f= link), as it applies them (lib/filter-query.ts): a
// concept test on its own becomes the Concepts panel's chip, as the concept is named now (`saved`, the stages as the
// view holds them, for its source); a stage naming a concept the dataset no longer has is left out (`stages`), and
// `dropped` names it for the notice. They wait for the list: a request the network dropped is asked again
// (retryDropped). Without the list (the server refused it), they stay as they are, and the server refuses a concept that
// isn't the dataset's when they are read.
async function openedStages(datasetId: number, stages: ViewStage[]): Promise<{
    stages: ViewStage[]; saved: ViewStage[]; dropped: string[]; concepts?: ReadonlyMap<number, string>;
}> {
    const concepts = stages.some(stage => filterHasConcept(stage.filter))
        ? await retryDropped(() => listConcepts(datasetId)).catch(() => undefined)
        : undefined;
    if (!concepts) return { stages, saved: stages, dropped: [] };
    const names = conceptNames(concepts);
    const saved = withConceptChips(stages, names);
    return { ...withoutMissingConcepts(saved, names), saved, concepts: names };
}

// Whether this browser was already told `version` under `key`, which it then records. Without storage, it was not.
const toldInPage = new Map<string, string>();
function toldOnce(key: string, version: string): boolean {
    let told = toldInPage.get(key) === version;
    try {
        told ||= localStorage.getItem(key) === version;
        localStorage.setItem(key, version);
    } catch {
        // No storage (a private window, blocked site data): told once in this page.
    }
    toldInPage.set(key, version);
    return told;
}

// The stages a link's filter opens on (its view, else its working view, else its encoded stages, else its query:
// lib/links.ts), or null when it sets no filter, with the view they came from (lib/source-view.ts) and a notice of
// stages left out. A link that can't be opened here throws a LinkError saying why.
async function linkStages(datasetId: number, link: DatasetLink): Promise<{ stages: ViewStage[] | null; source: SourceView | null; notice?: string }> {
    if (link.view !== undefined) {
        const view = await retryDropped(() => getView(link.view!)).catch((error: unknown) => {
            if (error instanceof ApiError && error.status === 404) return null;  // also a view the reader can't open
            throw error;
        });
        if (!view || view.dataset_id !== datasetId) throw new LinkError("This view no longer exists or isn't shared with you.");
        // Its stages, as choosing it in Saved Views applies them. A view saved before views kept their stages holds
        // only its compiled filter: one stage named after the view, as the default view does.
        const filter = view.content.filters;
        if (view.content.viewStages) {
            const opened = await openedStages(datasetId, view.content.viewStages);
            const notice = opened.dropped.length ? missingConceptsNotice(opened.dropped, `the view “${view.name}”`) : undefined;
            return { stages: opened.stages, source: sourceOf(view, opened.saved), notice };
        }
        const stages: ViewStage[] = filter?.filters?.length || filter?.field ? [{ type: 'filter', description: view.name, filter }] : [];
        return { stages, source: sourceOf(view, stages) };
    }
    if (link.w !== undefined) {
        // An assistant's working view, for its user only: anyone else, and a handle unknown or expired, is told the
        // server's words. One of another dataset is told as an unknown handle is. Its stages open as an f= link's do,
        // without a stage on a value still sealed (it can't be read), the ordinary ones named by the app.
        const view = await retryDropped(() => getWorkingView(link.w!)).catch((error: unknown) => {
            if (error instanceof ApiError && error.status === 404) throw new LinkError(error.message);
            throw error;
        });
        if (view.dataset_id !== datasetId || !Array.isArray(view.stages)) throw new LinkError(UNKNOWN_WORKING_VIEW_NOTICE);
        const readable = withoutSealedValues(view.stages);
        // Named by the app before they are opened: a stage left out for a concept that is gone is named in its words.
        const opened = await openedStages(datasetId, workingViewStages(readable.stages));
        const notices = [
            readable.fields.length ? sealedValuesNotice(readable.fields, 'this link') : '',
            opened.dropped.length ? missingConceptsNotice(opened.dropped, 'this link') : '',
        ].filter(Boolean);
        return { stages: workingViewStages(opened.stages, opened.concepts), source: null, notice: notices.join(' ') || undefined };
    }
    if (link.f !== undefined) {
        const opened = await openedStages(datasetId, await decodeStages(link.f));
        return { stages: opened.stages, source: null, notice: opened.dropped.length ? missingConceptsNotice(opened.dropped, 'this link') : undefined };
    }
    return { stages: await encodedStages(datasetId, link), source: null };
}

// The stages of a link that holds its filter as `q=` text, or null when it holds none.
async function encodedStages(datasetId: number, link: DatasetLink): Promise<ViewStage[] | null> {
    if (link.q !== undefined) {
        if (!link.q.trim()) return [];  // "no filters", as Copy link writes it for a dataset with none applied
        try {
            // One chip per top-level AND part, named as Add Filter names it; a concept part is the Concepts panel's chip.
            const { filters } = await retryDropped(() => parseFilterQuery(datasetId, link.q!, []));
            // Outside retryDropped: asked again after a network error (readAgain, lib/api.ts).
            const concepts = filters.some(filterHasConcept) ? conceptNames(await listConcepts(datasetId, {}).catch(() => undefined)) : undefined;
            return filters.map(filter => stageOfFilter(filter, concepts));
        } catch (error) {
            if (!(error instanceof FilterQueryProblem)) throw error;
            const hint = error.suggestions.length ? ` (did you mean ${error.suggestions.map(n => `'${n}'`).join(' or ')}?)` : '';
            throw new LinkError(`This link's filter can't be used here. Line ${error.line}, column ${error.column}: ${error.message}${hint}`);
        }
    }
    return null;
}

// Each applied filter as query text for a link (datasetLink), or null when the link takes them encoded: a chip that
// isn't text, or text that doesn't read back as the same filter on this dataset (the language writes a field name
// it doesn't read, such as the coverage warning's embeddings.<field>, so such a link wouldn't open). The address is
// made at every change, so each filter is asked about once: `known` keeps the answers, by the filter.
async function linkQueryParts(datasetId: number, stages: ViewStage[], known: Map<string, string | null>): Promise<(string | null)[] | null> {
    if (!mayBeText(stages)) return null;
    const keys = stages.map(stage => JSON.stringify(stage.filter));
    const asked = [...new Set(keys.filter(key => !known.has(key)))];
    if (asked.length) {
        const filters: ComplexFilter[] = asked.map(key => JSON.parse(key));
        const { parts } = await formatFilterQuery(datasetId, filters);
        // Whether the parts at `at` read back as their filters, joined as a link joins them.
        const readBack = async (at: number[]) => {
            if (!at.every(i => parts[i])) return false;
            try {
                // Asked again after a network error (readAgain, lib/api.ts).
                const { reuse } = await parseFilterQuery(datasetId, joinQueryParts(at.map(i => parts[i]!)), at.map(i => filters[i]), {});
                return reuse.length === at.length && reuse.every((index, j) => index === j);
            } catch (error) {
                if (error instanceof FilterQueryProblem) return false;
                throw error;
            }
        };
        // Together, in one request; when they don't, one by one, to find the ones that don't.
        const all = asked.map((_, i) => i);
        const fit = await readBack(all) ? all.map(() => true) : await Promise.all(all.map(i => readBack([i])));
        asked.forEach((key, i) => known.set(key, fit[i] ? parts[i] : null));
    }
    return keys.map(key => known.get(key) ?? null);
}

// The ids a grid of the other grain than the selection's is given: one empty array, so its memoized id sets stay put.
const NO_IDS: number[] = [];

// A draft-filter chip with its own clear (✕) button, so each transient selection /
// filter group in the draft bar can be cleared independently (not just "Clear Draft").
function DraftChip({ label, tone, onClear, warning }: {
    label: string;
    tone: 'cyan' | 'indigo' | 'purple' | 'zinc' | 'amber';
    onClear: () => void;
    warning?: string;  // shown on hover, with a ⚠ before the label
}) {
    const tones = {
        cyan: 'bg-cyan-900/40 text-cyan-300 border-cyan-700/50',
        indigo: 'bg-indigo-900/40 text-indigo-300 border-indigo-700/50',
        purple: 'bg-purple-900/40 text-purple-300 border-purple-700/50',
        zinc: 'bg-zinc-800/60 text-zinc-400 border-zinc-700/50',
        amber: 'bg-amber-900/40 text-amber-200 border-amber-600/60',
    } as const;
    return (
        <span
            data-testid="draft-chip"
            data-stale-lasso={warning ? 'true' : undefined}
            title={warning}
            className={`px-2 py-1 rounded border flex items-center gap-1.5 ${tones[tone]}`}
        >
            <span>{warning && <span className="mr-1">⚠</span>}{label}</span>
            <button onClick={onClear} title="Clear this" className="opacity-70 hover:opacity-100 transition-opacity">
                <Cross2Icon className="w-3 h-3" />
            </button>
        </span>
    );
}

export default function DatasetPage() {
    const params = useParams();
    const idParam = params?.id;
    const datasetId = idParam ? parseInt(Array.isArray(idParam) ? idParam[0] : idParam) : undefined;

    // The query the page opened with, read once, from the router (FilterContext says why). The address then follows
    // the filters, and the router reports each change here: the provider's element is kept, so that renders only this.
    const searchParams = useSearchParams();
    const [search] = useState(() => searchParams.toString());
    // Whether the address follows the filters (FRIDGE_LIVE_ADDRESS) is known before the provider writes any: the page
    // waits for the app's settings (lib/runtime-config.ts; usually asked for already, as the app started).
    const liveAddress = useLiveAddress();
    return useMemo(() => liveAddress === undefined ? <LoadingScreen /> : (
        <FilterProvider datasetId={datasetId} search={search} liveAddress={liveAddress}>
            <ProtectedRoute>
                <DatasetPageContent />
            </ProtectedRoute>
        </FilterProvider>
    ), [datasetId, search, liveAddress]);
}

function DatasetPageContent() {
    const params = useParams();
    const idParam = params?.id;
    const datasetId = idParam ? parseInt(Array.isArray(idParam) ? idParam[0] : idParam) : null;

    const [isMounted, setIsMounted] = useState(false);
    // eslint-disable-next-line react-hooks/set-state-in-effect -- synchronize existing per-view UI state after a prop or client-mount change
    useEffect(() => setIsMounted(true), []);

    const [isSettingsOpen, setIsSettingsOpen] = useState(false);
    const [isJobHistoryOpen, setIsJobHistoryOpen] = useState(false);
    const [selectedSample, setSelectedSample] = useState<Sample | null>(null);
    // The grid panel the open modal was launched from — its sample list drives prev/next.
    const [modalSourcePanelId, setModalSourcePanelId] = useState<string | null>(null);
    // The clicked ROW's id (the object id in an object grid, even though the modal then shows
    // its PARENT image) — this, not the displayed sample's id, is what indexes prev/next.
    const [modalSourceId, setModalSourceId] = useState<number | null>(null);
    // When the modal shows an object's PARENT image, the object's box to outline.
    const [highlightCuboidField, setHighlightCuboidField] = useState<string | null>(null);
    const [highlightCuboidId, setHighlightCuboidId] = useState<string | null>(null);
    const [highlightBox, setHighlightBox] = useState<[number, number, number, number] | null>(null);

    // Per-panel grain: each grid panel (by layout id) independently shows images or objects
    // (+ an optional image->objects pivot), so an image grid and an object grid coexist.
    // Default is image. The scatter/sidebar/map/count default to image grain too.
    const [panelGrain, setPanelGrain] = useState<Record<string, { grain: Grain; pivot: ComplexFilter | null }>>({});
    const getGrain = useCallback(
        (id: string) => panelGrain[id] ?? { grain: 'image' as Grain, pivot: null },
        [panelGrain],
    );
    // Per-panel grid sample lists: each grid panel writes the rows it currently shows into its
    // OWN slot (keyed by panel id), so an action reads the rows of the panel it fired from —
    // not whichever grid last wrote a single shared ref. The slots are plain mutable containers
    // (not React refs) kept in a ref'd registry, so each is stable across renders.
    const gridSamplesRefs = useRef<Record<string, React.MutableRefObject<Sample[]>>>({});
    const getGridSamplesRef = useCallback((panelId: string): React.MutableRefObject<Sample[]> => {
        const reg = gridSamplesRefs.current;
        if (!reg[panelId]) reg[panelId] = { current: [] };
        return reg[panelId];
    }, []);
    // Per-panel "load more" hooks, registered the same way: the modal walks a grid's loaded rows
    // and asks that grid for its next page at the end.
    const gridMoreRefs = useRef<Record<string, React.MutableRefObject<GridMore | null>>>({});
    const getGridMoreRef = useCallback((panelId: string): React.MutableRefObject<GridMore | null> => {
        const reg = gridMoreRefs.current;
        if (!reg[panelId]) reg[panelId] = { current: null };
        return reg[panelId];
    }, []);
    const [similaritySearchSample, setSimilaritySearchSample] = useState<Sample | null>(null);
    // The seeds of the search being set up, fixed when the dialog opens: the grid's selection when
    // several are ticked (their embeddings are averaged), else just the dialog's sample. It used to
    // be re-read from the selection at search time, so the modal's Find Similar averaged whatever
    // the grid had ticked instead of the sample on screen.
    const [similaritySeedIds, setSimilaritySeedIds] = useState<number[] | null>(null);
    // Find-unlabeled dialog target (object seed + the panel that triggered it), or null.
    const [findUnlabeled, setFindUnlabeled] = useState<{ objectId: number; panelId: string } | null>(null);
    const [isSearching, setIsSearching] = useState(false);
    const textSearchSeq = useRef(0);
    // Find similar: how many of the closest images to show (shared with the search's chip), whether a search stays
    // within the filters, and the latest search, which its chip's "top N" runs again.
    const [searchLimit, setSearchLimit] = useState(DEFAULT_SEARCH_LIMIT);
    const [searchScope, setSearchScope] = useState<SearchScope>('filtered');
    const [lastSearch, setLastSearch] = useState<{ id: string; scope: SearchScope; text?: string; image?: ImageSearchInput } | null>(null);
    const [showTagModal, setShowTagModal] = useState(false);
    // Tag dialog opened from the single-image view: tags exactly the image shown (without it,
    // tagging it meant closing the view, ticking its tile, using the grid's Tag).
    const [tagSampleId, setTagSampleId] = useState<number | null>(null);
    // The grain of the grid whose Export opened the dialog (null: closed).
    const [exportGrain, setExportGrain] = useState<Grain | null>(null);
    const queryClient = useQueryClient();
    const { user } = useUser();
    const [selectionNotice, setSelectionNotice] = useState<{ view: string; message: string } | null>(null);
    // currentPolygon moved to context

    // Use Global Filter Context
    const {
        stagedFilters,
        globalFilters,
        userFilters,
        viewStages,
        setViewStages,
        sourceView,
        setSourceView,
        openView,
        stagesRestored,
        expiredSelections,
        setExpiredSelections,
        addStage,
        removeStage,
        updateStage,
        filterMode,
        setFilterMode,
        simpleFilters,
        setSimpleFilters,
        advancedFilters,
        setAdvancedFilters,
        applyFilters,
        resetFilters,
        defaultView,
        setDefaultView,
        showAllImages,
        showResultsAsView,
        hasUnappliedChanges,
        selectedIds,
        setSelectedIds,
        clearSelection,
        selectAll,
        setSelectAll,
        deselectedIds,
        setDeselectedIds,
        selectionCount,
        toggleSampleSelected,
        isSampleSelected,
        selectionGrain,
        setSelectionGrain,
        brushedIds,
        setBrushedIds,
        currentPolygon,
        setCurrentPolygon,
        currentEmbeddingRegion,
        setCurrentEmbeddingRegion,
        selectionSource,
        setSelectionSource,
        link,
        settleLink,
        linkPending,
        openingSort,
        setAddressOf,
        setAddressSort,
        openSample,
        stepSample,
        closeSample,
        replaceSample,
        restoredSample,
    } = useFilters();
    const { addToast } = useToast();

    const { data: dataset, error: datasetError, status: datasetStatus, isFetchedAfterMount: datasetFetchedOnOpen } = useQuery({
        queryKey: ['dataset', datasetId],
        queryFn: () => getDataset(datasetId!),
        enabled: !!datasetId,
        // Asked again each time the dataset opens, also after in-app navigation: the sidebar reads
        // whether its sections open expanded from this visit's answer, not from one cached before an
        // ingest took the dataset across the line.
        staleTime: 0,
        refetchOnWindowFocus: false,
    });
    // Until the record has answered, a panel shows a failure of its own as loading (lib/dataset-answer.ts).
    const answered = datasetAnswered(datasetId, datasetStatus);
    // The user's level in this dataset (backend/access.py): what it doesn't allow is disabled and says why.
    const level = dataset?.access_level;
    // Tagging takes tag: `tags`, and on a mirror its own `@local.tags` too.
    const tagRefusal = refusal(level, 'tag');

    // A lasso drawn on an earlier layout of its map (the dataset's map_layouts): its chip, applied or draft, warns, and
    // a toast says so once per lasso while the page is open. The lasso keeps filtering (lib/stale-lasso.ts).
    // A region of a map's 3D layout (lassos drawn on the 3D view) is the same with the map's 3D layout (map_layouts3).
    const mapLayouts = dataset?.map_layouts;
    const mapLayouts3 = dataset?.map_layouts3;
    const staleDraftLasso = useMemo(
        () => currentEmbeddingRegion ? staleLasso(lassoFilter(currentEmbeddingRegion), mapLayouts, mapLayouts3) : null,
        [currentEmbeddingRegion, mapLayouts, mapLayouts3],
    );
    // The grid's selection is picked from the filters as they are (Select All, or a page of them): with a stale lasso
    // among them, the tag dialog says it may hold other samples than the lasso was drawn around. A region on a map
    // with no 3D layout is not one of those: it takes no samples, and its chip and the toast say so.
    const staleSelectionLasso = useMemo(
        () => [...viewStages.map((stage) => staleLasso(stage.filter, mapLayouts, mapLayouts3)), staleDraftLasso]
            .find((lasso) => lasso && !regionWithoutLayout(lasso, mapLayouts3)) ?? null,
        [viewStages, mapLayouts, mapLayouts3, staleDraftLasso],
    );
    const announcedLassos = useRef(new Set<string>());
    useEffect(() => {
        for (const lasso of [...viewStages.map((stage) => staleLasso(stage.filter, mapLayouts, mapLayouts3)), staleDraftLasso]) {
            if (!lasso) continue;
            const key = lassoKey(datasetId, lasso);
            if (announcedLassos.current.has(key)) continue;
            announcedLassos.current.add(key);
            addToast(`A lasso on the ${lasso.field} map: ${lassoWarning(lasso, mapLayouts3)}`, 'warning', 10000);
        }
    }, [viewStages, staleDraftLasso, mapLayouts, mapLayouts3, datasetId, addToast]);

    const [activeOverlayFields, setActiveOverlayFields] = useState<string[]>([]);

    // The fields a grid and the sample view open on for everyone (the dataset's grid_media_field and
    // modal_media_field) are set in Dataset Settings → General, which takes edit. Choosing another in a View select
    // changes only the user's own view, at every level: nothing is sent, and this browser remembers the choice for
    // the dataset, the sample view's apart from the grids' (lib/media-field-pick.ts). Each grid keeps its own
    // (components/grid-panel.tsx). The sample view shows the user's pick while it is one of the media fields, else the
    // default. Picking the default, which each View select marks, forgets the pick: the user follows the default again,
    // also when it changes later.
    const [modalMediaPick, setModalMediaPick] = useState<string | null>(() => datasetId != null ? readMediaFieldPick(datasetId, 'modal') : null);
    const modalMediaField = shownMediaField(modalMediaPick, dataset?.media_fields, dataset?.modal_media_field);
    const setModalMediaField = (field: string) => {
        setModalMediaPick(datasetId != null ? rememberMediaFieldPick(datasetId, 'modal', field, dataset?.modal_media_field) : field);
    };

    // Fast mode (default true; `lightningMode` / `lightning_mode` in code and the API)
    const [lightningMode, setLightningMode] = useState(true);

    // The dataset opens on its default view (FilterContext applies it once it knows which it is).
    useEffect(() => {
        if (!dataset) return;
        // Its stages as the app applies them (openedStages): once they are, when one names a concept. A stage left out is
        // told once for the view as it is now, in this browser: again only when the view's filters change.
        const view = dataset.default_view ?? null;
        const stages = view?.content?.viewStages;
        if (!view || !stages || !stages.some(stage => filterHasConcept(stage.filter))) {
            setDefaultView(view);
            return;
        }
        let current = true;
        void openedStages(dataset.id, stages).then(opened => {
            if (!current) return;
            setDefaultView({ ...view, content: { ...view.content, viewStages: opened.stages }, savedStages: opened.saved });
            if (opened.dropped.length && !toldOnce(`fridge-default-view-notice-${dataset.id}`, `${view.id}:${view.updated_at ?? ''}`)) {
                addToast(missingConceptsNotice(opened.dropped, `the default view “${view.name}”`), 'warning', 10000);
            }
        });
        return () => { current = false; };
    }, [dataset, setDefaultView, addToast]);


    // Does this dataset have object rows at all? The cross-grain link only applies when it
    // does (else withGrain emits a plain grain filter, preserving regression negation).
    const { data: datasetHasObjects, isPending: hasObjectsPending, failureCount: hasObjectsFailures } = useQuery({
        queryKey: ['hasObjects', datasetId],
        queryFn: async () => {
            // limit 0: the count alone (an index lookup). limit 1 also read a first row ORDER BY id,
            // which walked every id when the dataset had no objects.
            const r = await getSamples(datasetId!, 0, 0, {
                logic: 'AND',
                filters: [{ field: 'media_type', operator: '=', value: 'object' }],
            });
            return (r.total ?? 0) > 0;
        },
        enabled: !!datasetId,
        staleTime: 300_000,
        refetchOnWindowFocus: false,
    });
    const hasObjects = !!datasetHasObjects;
    // The answer changes the shape of a FILTERED request (withGrain's cross-grain link), so a filtered
    // count or first page sent before it is sent again after it. Those wait for it (or its first failure).
    const grainKnown = !hasObjectsPending || hasObjectsFailures > 0;

    // The top-bar count, sidebar/facets, map, and duplicates show the dataset at IMAGE
    // grain (objects are an opt-in per-grid grain), so wrap the grain-less globalFilters.
    const imageGrainFilters = useMemo(() => withGrain(globalFilters, 'image', null, hasObjects), [globalFilters, hasObjects]);

    // Fetch Global Count (Independent of Draft/Staged Filters)
    // This drives the "X samples" count in the top bar, ensuring it doesn't jump
    // when using transient selections (like embeddings or map) until applied.
    // Shared with any grid asking the same (useSampleCount): with nothing staged, one request answers both.
    // After a tag edit or a finished job it keeps the number while the same filters are counted again.
    const { data: appliedCount, failureReason: globalCountFailure, error: globalCountError } = useSampleCount(datasetId, imageGrainFilters, {
        // Not for the saved filters a link is about to replace.
        enabled: !linkPending && (grainKnown || !globalFilters.filters?.length),
        keepWhileRecounting: true,
    });

    // The pending selections the sidebar reads before they're applied, with lightning mode off (on: the applied view
    // alone): a brushed set, the grid rows the user has ticked, a drawn polygon, a lasso. Never the sidebar's own
    // drafts, so the panel doesn't reload on every tick. The list and the range read all four (ticking rows shows their
    // values); the value picker reads what the grid previews, the brushed set, the polygon and the lasso, and not the
    // ticked rows: the grid doesn't filter by them, so a value outside them still shows rows.
    const { pendingSelections, previewedSelections } = useMemo((): Record<'pendingSelections' | 'previewedSelections', ComplexFilter[]> => {
        if (lightningMode) return { pendingSelections: [], previewedSelections: [] };

        // Add brushed IDs from embeddings — but NOT when an embeddings region is active.
        // With a region, the in_selection token below is the authoritative (full) filter and
        // brushedIds is only the visible-point highlight; adding it here would wrongly
        // intersect the selection down to just the on-screen points.
        const brushed: ComplexFilter[] = brushedIds.length > 0 && !currentEmbeddingRegion
            ? [{ field: 'id', operator: 'in', value: brushedIds }]
            : [];

        // Add selection IDs (selected samples)
        const ticked: ComplexFilter[] = selectedIds.length > 0 ? [{ field: 'id', operator: 'in', value: selectedIds }] : [];

        // Add polygon from map
        const polygon: ComplexFilter[] = currentPolygon
            ? [{ field: 'location', operator: 'geo_polygon', value: currentPolygon.geometry.coordinates[0] }]
            : [];

        // Add embeddings lasso region as a LIVE geometric filter (embedding_polygon),
        // so it composes with the other filters and stays consistent with the applied
        // stage. (See FilterContext for why this isn't the frozen in_selection token.)
        const lasso: ComplexFilter[] = currentEmbeddingRegion ? [lassoFilter(currentEmbeddingRegion)] : [];
        return {
            pendingSelections: [...brushed, ...ticked, ...polygon, ...lasso],
            previewedSelections: [...brushed, ...polygon, ...lasso],
        };
    }, [lightningMode, brushedIds, selectedIds, currentPolygon, currentEmbeddingRegion]);

    // The sidebar's list and ranges read the applied view with the pending selections, inside the image grain's
    // wrapping (sidebarView, as the grid reads them applied); the value picker reads the applied view with what the
    // grid previews and the other fields' ticks (pickerView).
    const schemaFilters = useMemo(
        () => sidebarView(globalFilters, pendingSelections, null, hasObjects),
        [globalFilters, pendingSelections, hasObjects],
    );
    const pickerView = useCallback(
        (ticks: ComplexFilter | null) => sidebarView(globalFilters, previewedSelections, ticks, hasObjects),
        [globalFilters, previewedSelections, hasObjects],
    );

    const { data: schemaAnswer, isLoading: schemaLoading, isPlaceholderData: schemaIsPrevious, isFetching: schemaFetching } = useQuery<DatasetSchemaAnswer>({
        queryKey: ['schema', datasetId, schemaFilters, lightningMode],
        queryFn: ({ signal }) => getDatasetSchema(datasetId!, schemaFilters, lightningMode, signal),
        enabled: !!datasetId && !linkPending,  // not for the saved filters a link is about to replace
        staleTime: 60_000,
        refetchOnWindowFocus: false,
        // Field-stats can take a long time on large filtered datasets. Stacking
        // retries triggers Postgres LockManager LWLock contention and ECONNRESET
        // cascades — one in-flight request is always better than four piling up.
        // A concept being rescored is the exception: retried every few seconds until its job ends.
        retry: (_count: number, error: unknown) => isRescoringRefusal(error),
        // Keep serving the previous schema while a filtered recompute is in flight —
        // applying a filter changes the queryKey, and without this every consumer
        // (sidebar, stage editor field types/operators) sees schema=[] until the slow
        // filtered field-stats call returns.
        placeholderData: (prev: DatasetSchemaAnswer | undefined) => prev,
    });
    const schema = schemaAnswer?.fields;
    // Whether the sidebar shows a field as "Statistics pending": the jobs poll then follows the statistics runs.
    const showsPendingField = useMemo(() => !!schema?.some(isStatsPending), [schema]);

    // Per-field overlay display config (heatmap colormap/range/opacity), keyed by field
    // name, derived from the schema and passed to the renderers (grid composite URL +
    // modal canvas) so UI-set config is applied.
    const overlayConfigs = useMemo(() => {
        const m: Record<string, { colormap?: string; range?: [number, number]; opacity?: number }> = {};
        (schema || []).forEach((f: SchemaField) => { if (f.config) m[f.name] = f.config; });
        return m;
    }, [schema]);

    // Fetch available embedding and hash fields for similarity search
    const { data: embeddingFields } = useQuery({
        queryKey: ['embedding-fields', datasetId],
        queryFn: () => getEmbeddingFields(datasetId!),
        enabled: !!datasetId,
        staleTime: 60_000,
        refetchOnWindowFocus: false,
    });

    // Cross-grain highlight, BOTH directions, so a selection lights up its partners in any
    // panel regardless of grain (mirroring how a patch lights up its image):
    //   forward — selected OBJECTS -> their parent images (highlighted in an image scatter)
    //   reverse — selected IMAGES  -> their objects (highlighted in an object scatter)
    // It's a HIGHLIGHT, not a filter, so it never gates which data is reachable. The forward
    // (parent) lookup is slim id-only and runs at ANY selection size — no silent disable. The
    // reverse (children of selected images) can explode on select-all of an image grid (every
    // object of every image), so it keeps an explicit, generous fetch ceiling to avoid pulling
    // millions of rows for a cosmetic highlight; the underlying data is never capped.
    const REVERSE_HIGHLIGHT_MAX = 200_000;
    const { data: selectionCrossGrainIds } = useQuery({
        queryKey: ['selection-crossgrain', datasetId, selectedIds],
        queryFn: async () => {
            const partners = new Set<number>();
            // forward: read the selected rows' parent_id (set on object rows) — slim id+parent_id.
            const sel = await getSamples(
                datasetId!, selectedIds.length, 0,
                { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: selectedIds }] },
                undefined, undefined, true, true, 'metadata.parent_id',
            );
            for (const s of sel.items) {
                const pid = (s.metadata as Record<string, unknown> | undefined)?.parent_id;
                if (pid != null) partners.add(Number(pid));
            }
            // reverse: objects whose parent is one of the selected ids (no-op for an object
            // selection, since an object's parent is an image, never another object).
            const kids = await getSamples(
                datasetId!,
                REVERSE_HIGHLIGHT_MAX,
                0,
                {
                    logic: 'AND',
                    filters: [
                        { field: 'media_type', operator: '=', value: 'object' },
                        { field: 'parent_id', operator: 'in', value: selectedIds },
                    ],
                },
                undefined,
                undefined,
                true, // skip_count
                true, // slim
                'id', // ids only
            );
            for (const s of kids.items) partners.add(s.id);
            return [...partners];
        },
        enabled: !!datasetId && selectedIds.length > 0,
        staleTime: 30_000,
        refetchOnWindowFocus: false,
    });
    // Object ids and image ids don't collide, so the union safely highlights objects in an
    // object scatter and their parents/children in an image/object scatter.
    const scatterHighlightIds = useMemo(
        () => [...new Set([...selectedIds, ...(selectionCrossGrainIds || [])])],
        [selectedIds, selectionCrossGrainIds],
    );

    const patchState = usePatchState({
        datasetId,
        onSearchStart: () => setIsSearching(true),
        onSearchEnd: () => setIsSearching(false),
        onSearchResults: (ids, description) => {
            showResultsAsView({
                type: 'similarity',
                description,
                filter: { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: ids }] },
            });
        },
        // Its results are the new filters: the view's entry is rewritten without it, never Back (which would undo them).
        onCloseModal: () => { setSelectedSample(null); replaceSample(null); },
        viewStages,
    });


    const { data: hashFieldsData } = useQuery({
        queryKey: ['hashFields', datasetId],
        queryFn: async () => {
            const resp = await fetch(`/api/datasets/${datasetId}/hashes/fields`);
            if (!resp.ok) return [];
            const data: Array<{ field_name: string; count: number }> = await resp.json();
            return data.map((f) => f.field_name);
        },
        enabled: !!datasetId,
        staleTime: 60_000,
        refetchOnWindowFocus: false,
    });

    // Auto-switch modes
    const handleSimpleFilterChange = (newFilters: Filters) => {
        setSimpleFilters(newFilters);
        setFilterMode('simple');
    };

    // Grain-aware sample click: clicking an OBJECT (a per-detection crop row) opens its
    // PARENT image in the modal — the object->image link. The parent's detections (incl.
    // this object's box) render via the normal overlay. Images open as themselves.
    const handleSampleClick = useCallback(async (sample: Sample, panelId: string) => {
        setModalSourcePanelId(panelId);
        setModalSourceId(sample.id);  // index prev/next by the clicked row, not the (maybe parent) shown sample
        const parentId = sample.media_type === 'object' ? sample.metadata?.parent_id : null;
        if (parentId != null) {
            try {
                // Asked again after a network error (readAgain, lib/api.ts).
                const resp = await getSamples(datasetId!, 1, 0, {
                    logic: 'AND',
                    filters: [{ field: 'id', operator: 'in', value: [Number(parentId)] }],
                }, undefined, undefined, undefined, undefined, undefined, undefined, undefined, {});
                if (resp.items?.[0]) {
                    setHighlightCuboidField(typeof sample.metadata?.cuboid_field === 'string' ? sample.metadata.cuboid_field : null);
                    setHighlightCuboidId(typeof sample.metadata?.cuboid_id === 'string' ? sample.metadata.cuboid_id : null);
                    const cb = sample.metadata?.crop_bbox;
                    setHighlightBox(Array.isArray(cb) && cb.length === 4 ? (cb as [number, number, number, number]) : null);
                    setSelectedSample(resp.items[0]);
                    return;
                }
            } catch {
                // fall through to showing the object crop itself
            }
        }
        setHighlightBox(null);
        setHighlightCuboidId(null);
        setHighlightCuboidField(null);
        setSelectedSample(sample);
    }, [datasetId]);

    // The sample view in the address (FilterContext openSample and the rest): opening a sample is a history entry, its
    // address naming the row opened, from the grid `panelId` (null: another panel, which shows the row itself).
    // `sampleSeqRef` counts the opens and closes, so a sample still being fetched for an entry left meanwhile isn't shown.
    const sampleSeqRef = useRef(0);
    const openSampleView = useCallback((row: Sample, panelId: string | null) => {
        sampleSeqRef.current += 1;
        if (panelId !== null) {
            void handleSampleClick(row, panelId);
        } else {
            setModalSourcePanelId(null);
            setModalSourceId(null);  // the row a grid opened before isn't this one: Space selects the sample shown
            setSelectedSample(row);
        }
        openSample({ id: row.id, panelId });
    }, [handleSampleClick, openSample]);
    const hideSampleView = useCallback(() => {
        sampleSeqRef.current += 1;
        setSelectedSample(null);
        setHighlightBox(null);
        setHighlightCuboidId(null);
        setTagSampleId(null);
    }, []);
    // The sample a link or a history entry names (the entry has it open already), fetched by id and shown: from the grid
    // it was opened from (`panelId`; null: another panel), else, as a link's, from the grid holding it or the grid
    // rendered last, which the entry then records. One that can't be shown says why and is left out of the entry.
    const showSampleById = useCallback(async (id: number, panelId?: string | null) => {
        const seq = sampleSeqRef.current;
        const notice = (message: string) => addToast(message, 'warning', 10000);
        let sample: Sample | undefined;
        try {
            if (Number.isSafeInteger(id)) {
                // Asked again after a network error while this is still the sample being opened (readAgain, lib/api.ts).
                const found = await getSamples(datasetId!, 1, 0, { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: [id] }] }, undefined, undefined, true,
                    undefined, undefined, undefined, undefined, { stillWanted: () => seq === sampleSeqRef.current });
                sample = found.items[0];
            }
        } catch (error) {
            if (seq !== sampleSeqRef.current) return;
            notice(`Couldn't open the linked sample: ${(error as Error).message}`);
            replaceSample(null);
            return;
        }
        if (seq !== sampleSeqRef.current) return;
        if (!sample) {
            notice("The linked sample isn't in this dataset.");
            replaceSample(null);
            return;
        }
        if (panelId === null) {
            setModalSourcePanelId(null);
            setModalSourceId(null);
            setSelectedSample(sample);
            return;
        }
        // The panels open once the link has settled (they wait for it): give the grid a moment to be there with its
        // first rows, so next and previous have rows to walk (the view reads them as it renders). Without them the
        // sample still opens.
        const loaded = () => Object.entries(gridSamplesRefs.current).some(([key, rows]) => (!panelId || key === panelId) && rows.current.length > 0);
        for (let waited = 0; waited < 40 && !loaded(); waited += 1) {
            await new Promise(resolve => setTimeout(resolve, 50));
        }
        if (seq !== sampleSeqRef.current) return;
        // The grid holding it, else the grid panel rendered last (a saved layout replaces the default one).
        const grids = Object.entries(gridSamplesRefs.current);
        const grid = panelId && gridSamplesRefs.current[panelId]
            ? panelId
            : (grids.find(([, rows]) => rows.current.some(row => row.id === id)) ?? grids[grids.length - 1])?.[0] ?? 'center';
        void handleSampleClick(sample, grid);
        if (grid !== panelId) replaceSample({ id, panelId: grid });
    }, [datasetId, addToast, handleSampleClick, replaceSample]);
    // Back, Forward or a reload went to an entry with another sample open, or none: the view follows.
    const restoredRef = useRef<typeof restoredSample>(null);
    useEffect(() => {
        if (!restoredSample || restoredRef.current === restoredSample || datasetId == null) return;
        restoredRef.current = restoredSample;
        if (!restoredSample.sample) {
            // eslint-disable-next-line react-hooks/set-state-in-effect -- the view follows the history entry restored
            hideSampleView();
            return;
        }
        sampleSeqRef.current += 1;
        void showSampleById(restoredSample.sample.id, restoredSample.sample.panelId);
    }, [restoredSample, datasetId, hideSampleView, showSampleById]);

    // The sort the address opened with (a link's, or that of the page's own entry reopened: FilterContext read it as
    // the page opened) is the grids' before they open (they open on the next render).
    const openingSortedRef = useRef(false);
    useEffect(() => {
        if (!openingSort || datasetId == null || openingSortedRef.current) return;
        openingSortedRef.current = true;
        rememberGridSort(datasetId, openingSort.by, openingSort.order);
    }, [openingSort, datasetId]);
    // The grids' sort in this tab, which the address and Copy link name: the one remembered for the dataset is the last
    // chosen in any tab, so another tab's choice would reach this tab's address and, on a reload, its grids.
    const [initialSort] = useState(() => openingSort ?? (datasetId != null ? readGridSort(datasetId) : {}));
    const gridSortRef = useRef<{ by?: string; order?: 'asc' | 'desc' }>(initialSort);
    useEffect(() => subscribeGridSort((id, by, order) => {
        const sort = gridSortRef.current;
        if (id !== datasetId || ((sort.by || undefined) === (by || undefined) && (!by || sort.order === order))) return;
        gridSortRef.current = { by, order };
        setAddressSort({ by, order });
    }), [datasetId, setAddressSort]);
    // The address of each history entry (FilterContext writes it, lib/links.ts datasetAddress): the link Copy link
    // would copy for its state, with the grids' sort as it is when the address is made. Text the server didn't answer
    // for goes in f=, which opens the same filters.
    const linkTexts = useRef(new Map<string, string | null>());
    // The saved view chosen last: one chosen while an earlier one waits for its concepts (openedStages) wins.
    const viewChosen = useRef(0);
    const addressOf = useCallback(async ({ stages, expired, source }: AddressState) => datasetAddress({
        origin: window.location.origin,
        datasetId: datasetId!,
        stages,
        expired,
        source,
        parts: await linkQueryParts(datasetId!, stages, linkTexts.current).catch(() => null),
        sort: gridSortRef.current,
    }), [datasetId]);
    useEffect(() => {
        if (datasetId != null) setAddressOf(addressOf);
    }, [datasetId, addressOf, setAddressOf]);
    // Once the dataset has answered (a dataset the reader can't open answers as it does without a link), the link's
    // filter replaces the restored one, then its sample opens, with next/previous walking the grid as it loads.
    const linkOpenedRef = useRef(false);
    // A link whose request failed (the network, the server) rather than was refused: until the person tries again or
    // opens the dataset without it, the page waits and the link stays in the address, so a reload opens it again. The
    // address names the link until its filters are in place (or it is refused): FilterContext writes it from then on.
    const [linkFailure, setLinkFailure] = useState<string | null>(null);
    const [linkTries, setLinkTries] = useState(0);
    // The link's filters in place (null: the dataset as it opens without the link), then its sample: the entry the link
    // opened has it open (FilterContext), and the address keeps it while it is shown.
    const settleOpenedLink = useCallback(async (stages: ViewStage[] | null, source: SourceView | null) => {
        settleLink(stages, source);
        if (link?.sample !== undefined) await showSampleById(Number(link.sample));
    }, [link, settleLink, showSampleById]);
    useEffect(() => {
        if (!link || !dataset || datasetId == null || linkOpenedRef.current) return;
        linkOpenedRef.current = true;
        const notice = (message: string) => addToast(message, 'warning', 10000);
        void (async () => {
            let opened: Awaited<ReturnType<typeof linkStages>> = { stages: null, source: null };
            try {
                opened = await linkStages(datasetId, link);
                if (opened.notice) notice(opened.notice);
            } catch (error) {
                if (!(error instanceof LinkError)) {
                    setLinkFailure(`Couldn't open the link: ${(error as Error).message}`);
                    return;
                }
                notice(error.message);
            }
            await settleOpenedLink(opened.stages, opened.source);
        })();
    }, [link, dataset, datasetId, addToast, settleOpenedLink, linkTries]);
    // A dataset that doesn't answer has nothing to open the link on: the page shows why, without the link.
    useEffect(() => {
        if (!link || !datasetError || linkOpenedRef.current) return;
        linkOpenedRef.current = true;
        settleLink(null);
    }, [link, datasetError, settleLink]);

    // Image -> objects pivot (for the grid panel `panelId`): show every object whose
    // parent_id is one of the selected images. Switches THAT panel to object grain with the
    // parent_id filter in its pivot slot; clears the shared selection (it's grain-scoped).
    const handleShowObjectsOfSelected = useCallback((panelId: string) => {
        if (selectedIds.length === 0) return;
        const pivot: ComplexFilter = { field: 'parent_id', operator: 'in', value: [...selectedIds] };
        setPanelGrain(prev => ({ ...prev, [panelId]: { grain: 'object', pivot } }));
        clearSelection();
        setBrushedIds([]);
        setCurrentEmbeddingRegion(null);
    }, [selectedIds, clearSelection, setBrushedIds, setCurrentEmbeddingRegion]);

    // Object -> parent-images pivot (the mirror of Show Objects): flip `panelId` to image grain
    // showing exactly the selected objects' parent images. Image grain has no pivot slot
    // (grainPredicate ignores pivot off the object grain), so stage an id-IN view of the parents,
    // mirroring the find-unlabeled flip-to-grain flow. Look the parents up via a slim metadata fetch.
    const handleShowImagesOfSelected = useCallback(async (panelId: string) => {
        if (selectedIds.length === 0) return;
        const res = await getSamples(
            datasetId!, selectedIds.length, 0,
            { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: [...selectedIds] }] },
            undefined, undefined, true, true, 'metadata',
            undefined, undefined, {},  // asked again after a network error (readAgain, lib/api.ts)
        );
        const parentIds = [...new Set(
            res.items.map(s => Number(s.metadata?.parent_id)).filter(n => Number.isFinite(n)),
        )];
        if (parentIds.length === 0) return;
        clearSelection();
        setBrushedIds([]);
        setCurrentEmbeddingRegion(null);
        setPanelGrain(prev => ({ ...prev, [panelId]: { grain: 'image', pivot: null } }));
        setViewStages([{
            type: 'filter',
            description: `Images of ${parentIds.length} object${parentIds.length === 1 ? '' : 's'}`,
            filter: { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: parentIds }] },
        }]);
    }, [selectedIds, datasetId, clearSelection, setBrushedIds, setCurrentEmbeddingRegion, setViewStages]);

    // Find-unlabeled: from a labeled object, surface similar UNLABELED patch regions across
    // the dataset (object's clip_obj vector vs the patch space, IoU-excluding covered tiles).
    // Results are parent images, ranked, with the matched tile highlighted via the patch overlay;
    // the triggering panel flips to image grain to show them.
    const handleFindUnlabeled = useCallback(async (
        objectId: number,
        panelId: string,
        patchScale?: string,
        limit: number = 60,
    ) => {
        setIsSearching(true);
        try {
            const hits = await searchObjectToPatches({ datasetId: datasetId!, objectSampleId: objectId, patchScale, limit });
            if (!hits.length) {
                alert('No unlabeled look-alikes found. (Have patch embeddings been computed for this dataset?)');
                return;
            }
            // Show the matched parent images in image grain, ranked by similarity.
            clearSelection();
            setBrushedIds([]);
            setCurrentEmbeddingRegion(null);
            setPanelGrain(prev => ({ ...prev, [panelId]: { grain: 'image', pivot: null } }));
            const ids = hits.map(h => h.sample_id);
            showResultsAsView({
                type: 'similarity',
                description: `Unlabeled look-alikes (${ids.length})`,
                filter: { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: ids }] },
            });
            // Highlight the matched tile per image (reuses the patch-overlay highlight path).
            const patchMap = new Map<number, Array<{ row: number; col: number; scale: string }>>();
            for (const h of hits) {
                if (h.patch_scale) patchMap.set(h.sample_id, [{ row: h.patch_row, col: h.patch_col, scale: h.patch_scale }]);
            }
            patchState.handleEmbeddingsPatchSelection(patchMap);
        } catch (e) {
            alert(`Find-unlabeled failed: ${e instanceof Error ? e.message : 'Unknown error'}`);
        } finally {
            setIsSearching(false);
        }
    }, [datasetId, clearSelection, setBrushedIds, setCurrentEmbeddingRegion, showResultsAsView, patchState]);

    // Calculate Map Display Filters (Global + Current Polygon)
    // Must be done at top level to avoid Rules of Hooks violation
    const mapDisplayFilters = useMemo(() => {
        const mapFilters = { ...imageGrainFilters };
        if (currentPolygon) {
            mapFilters.filters = [
                ...(mapFilters.filters || []),
                {
                    field: 'location',
                    operator: 'geo_polygon',
                    value: currentPolygon.geometry.coordinates[0]
                }
            ];
        }
        return mapFilters;
    }, [imageGrainFilters, currentPolygon]);
    // The region chips applied, whose outlines the map draws.
    const mapRegions = useMemo(() => regionTests(viewStages.map(s => s.filter)), [viewStages]);

    // Rank order for the grid when a similarity / patch search is active: the search returned its
    // matches ranked, so render them in that order (not default id order). The rank is GRAIN-
    // specific. An OBJECT search ranks objects directly (primaryIds) and ranks their PARENT images
    // by each image's best (first / most-similar) object — parentRankIds, computed at search time
    // since objects have no clip_img of their own to rank an image by. An image/patch search ranks
    // images directly. rankForGrain picks the list that matches a given grid's grain.
    const similarityRank = useMemo(() => {
        const sim = viewStages.find(s => s.type === 'similarity');
        const inner = sim?.filter?.filters?.find((f) => f?.field === 'id' && f?.operator === 'in');
        const primaryIds = Array.isArray(inner?.value) && inner.value.length > 0 ? (inner.value as number[]) : undefined;
        const parentRankIds = Array.isArray(sim?.metadata?.parentRankIds) ? (sim.metadata.parentRankIds as number[]) : undefined;
        // parentBoxes (imageId -> [x,y,w,h]) lets the cross-grain IMAGE grid outline the matching
        // object on each parent. Materialized into a Map keyed by number (JSON keys are strings).
        const pb = sim?.metadata?.parentBoxes as Record<string, [number, number, number, number]> | undefined;
        const parentBoxMap = pb && typeof pb === 'object'
            ? new Map<number, [number, number, number, number]>(
                Object.entries(pb).map(([k, v]) => [Number(k), v]),
            )
            : undefined;
        return { primaryIds, parentRankIds, wasObjectSearch: !!parentRankIds, parentBoxMap };
    }, [viewStages]);

    // Returns the rank list for a grid of the given grain, plus byParent when the list holds IMAGE
    // ids but the grid shows OBJECT rows (the backend then ranks each object by its parent's rank).
    const rankForGrain = useCallback((grain: Grain): { ids?: number[]; byParent?: boolean } => {
        const { primaryIds, parentRankIds, wasObjectSearch } = similarityRank;
        if (grain === 'object') {
            // Object search ranks objects directly; an image/patch search ranks the cross-grain
            // object grid by each object's parent image (byParent).
            return wasObjectSearch ? { ids: primaryIds } : { ids: primaryIds, byParent: true };
        }
        // Image grid: an object search ranks parents by their best object; otherwise the image ids.
        return { ids: wasObjectSearch ? parentRankIds : primaryIds };
    }, [similarityRank]);

    // A Select All IS the result set of the view it was made in (an id list or a server token of
    // exactly those rows). When the grid's filters change it no longer means "all": the token
    // mode painted every tile of the new view as selected and the badge kept the old count, and
    // Tag / Export acted on rows the user could no longer see.
    // So a Select All is dropped when the staged view changes; hand-picked selections persist
    // across views. Keyed on the view, not on selectionSource — unticking one
    // tile after a Select All relabels the source 'Grid' but the set is still view-bound.
    const selectAllViewRef = useRef<string | null>(null);
    const stagedViewKey = useMemo(() => JSON.stringify(stagedFilters), [stagedFilters]);
    if (selectionNotice && selectionNotice.view !== stagedViewKey) setSelectionNotice(null);
    useEffect(() => {
        if (selectAllViewRef.current === null) return;
        if (selectionCount === 0) {
            selectAllViewRef.current = null;
        } else if (selectAllViewRef.current !== stagedViewKey) {
            selectAllViewRef.current = null;
            clearSelection();
        }
    }, [stagedViewKey, selectionCount, clearSelection]);

    // A selection is of the grain it was made in: an Objects grid's Select All is a token of its objects, and sample
    // ids differ across grains. A grid of the other grain beside it ticked every tile in token mode, and its Tag
    // tagged the objects. Only grids of the selection's grain show it now, so Tag and Export act on what is ticked,
    // and a pick in a grid of the other grain starts a new selection there.
    const ownsSelection = (grain: Grain) => selectionGrain === null || selectionGrain === grain;
    // Make the selection `grain`'s, dropping one of the other grain first. True when it was already this grain's.
    const claimSelection = (grain: Grain) => {
        const owned = ownsSelection(grain);
        if (!owned) clearSelection();
        setSelectionGrain(grain);
        return owned;
    };

    // Select all samples matching current filters.
    // `filters` is the calling grid panel's grain-scoped staged filters, so Select All
    // selects exactly that grid's grain (e.g. its objects), not the grain-less superset.
    const selectAllVisible = async (filters: ComplexFilter, grain: Grain) => {
        setSelectionNotice(null);
        try {
            // Small selections keep the explicit id list (so id-based ops — concepts,
            // similarity, duplicates — still work); large ones materialize a server-side
            // token so a million-sample Select-All stays weightless (no giant array in
            // state / on the wire / in history). SELECT_ALL_TOKEN_THRESHOLD mirrors the
            // 50k persistence cap: below it an id array is cheap everywhere.
            const total = (await retryDropped(() => getSamples(datasetId!, 1, 0, filters))).total;
            // The count may have changed since the button rendered. Never send a guest
            // to the write-only token route, even during that race.
            if (user?.role === 'guest' && total > SELECT_ALL_TOKEN_THRESHOLD) {
                setSelectionNotice({ view: stagedViewKey, message: GUEST_SELECT_ALL_MESSAGE });
                return;
            }
            setSelectAll(null);
            setSelectedIds([]);
            setDeselectedIds([]);
            setSelectionGrain(grain);
            if (!total || total <= 0) {
                setSelectionSource('Select All');
                return;
            }
            if (total <= SELECT_ALL_TOKEN_THRESHOLD) {
                const response = await retryDropped(() => getSamples(
                    datasetId!, total, 0, filters,
                    undefined, undefined,
                    true,  // skip_count
                    true,  // slim
                    'id',  // ids only
                ));
                setSelectedIds(response.items.map((s: Sample) => s.id));
            } else {
                const { token, count } = await retryDropped(() => createSelectionToken(datasetId!, filters));
                setSelectAll({ token, count });
            }
            selectAllViewRef.current = stagedViewKey;
            setSelectionSource('Select All');
        } catch (error) {
            console.error('Failed to select all:', error);
            alert(`Select All failed: ${(error as Error).message}`);
        }
    };

    // Handle embedding similarity search
    const handleSimilaritySearch = async (field: string, limit: number, useCurrentView: boolean) => {
        if (!similaritySearchSample || !datasetId) return;

        setIsSearching(true);
        try {
            // Grain-aware search field, keyed on the SEED, not a global grain: an object
            // only has the clip_obj embedding (not the image field), so similarity on an
            // object must search clip_obj — else the backend errors "No <field> embedding".
            const isObjectSeed = similaritySearchSample.media_type === 'object';
            const searchField = isObjectSeed ? 'clip_obj' : field;
            const filters = useCurrentView ? globalFilters : undefined;
            const results = await searchSimilar({
                datasetId,
                sampleId: similaritySeedIds ? undefined : similaritySearchSample.id,
                sampleIds: similaritySeedIds ?? undefined,
                embeddingField: searchField,
                limit,
                filters
            });

            // Stay in the seed's grain: an object seed returns similar OBJECTS (shown in the
            // object grid + clip_obj scatter, where the id filter keeps them visible — NOT
            // collapsed to parents, which blanked the object view). An image seed returns
            // similar images. Object->image is reachable via the per-object parent link.
            const resultIds = results.map(s => s.id);
            // Say how many came back vs. how many were asked for: a short result is then explained
            // on the chip instead of looking like a broken search.
            const got = (resultIds.length < limit ? `${resultIds.length} of ${limit} requested` : `${resultIds.length}`)
                + (results.incomplete ? ', more may match' : '');
            const description = isObjectSeed ? `Similar objects (${got})` : `Similarity Search (${got})`;

            const similarityFilter: ComplexFilter = {
                logic: 'AND',
                filters: [{
                    field: 'id',
                    operator: 'in',
                    value: resultIds
                }]
            };

            // For an OBJECT search, rank the PARENT images by each image's best (first / most-
            // similar) object, so the cross-grain image grid orders by similarity too. Dedupe
            // parent_ids preserving rank order: the image holding the top-ranked object comes first.
            // In the same pass, capture each parent's best object's crop_bbox so the image grid can
            // outline WHICH object drove the rank (parentBoxes: imageId -> [x,y,w,h] normalized).
            let parentRankIds: number[] | undefined;
            let parentBoxes: Record<number, [number, number, number, number]> | undefined;
            if (isObjectSeed) {
                const seen = new Set<number>();
                parentRankIds = [];
                parentBoxes = {};
                for (const s of results) {
                    const meta = s.metadata as Record<string, unknown> | undefined;
                    const pid = Number(meta?.parent_id);
                    if (Number.isFinite(pid) && !seen.has(pid)) {
                        seen.add(pid);
                        parentRankIds.push(pid);
                        const cb = meta?.crop_bbox;
                        if (Array.isArray(cb) && cb.length === 4) {
                            parentBoxes[pid] = cb as [number, number, number, number];
                        }
                    }
                }
            }

            // The results ARE the view: replaces applied stages, draft filters, brush, region,
            // map polygon and selection (see FilterContext.showResultsAsView).
            showResultsAsView({
                type: 'similarity',
                description,
                filter: similarityFilter,
                ...(parentRankIds ? { metadata: { parentRankIds, parentBoxes } } : {}),
            });

            console.log('Set similarity results:', description, resultIds.length);
        } catch (error) {
            console.error('Similarity search failed:', error);
            // Show user-friendly error message
            const errorMsg = error instanceof Error ? error.message : 'Unknown error';
            if (errorMsg.includes('embedding found')) {
                alert(`❌ No "${field}" embedding found for this sample.\n\nPlease select a different sample or ensure embeddings have been computed for this dataset.`);
            } else {
                alert(`❌ Similarity search failed: ${errorMsg}`);
            }
        } finally {
            setIsSearching(false);
        }
    };


    // A text or image search stays within the applied filters (an earlier search excepted: a new one replaces it),
    // or searches the whole dataset and replaces them (showResultsAsView).
    const searchKept = (scope: SearchScope) => (scope === 'filtered' ? viewStages.filter(s => s.type !== 'similarity') : []);
    const searchFilters = (kept: ViewStage[]) => (kept.length
        ? withGrain({ logic: 'AND', filters: kept.map(s => s.filter) }, 'image', null, hasObjects)
        : undefined);
    // The search's chip. Its label, the count it asked for and the count it found are kept, so the page's latest
    // search can offer "top N" on its chip.
    const searchStage = (label: string, kept: ViewStage[], resultIds: number[], limit: number, searchId: string, incomplete = false): ViewStage => {
        const scoped = kept.length ? `${label} · within filters` : label;
        const got = (resultIds.length < limit ? `${resultIds.length} of ${limit} requested` : `${resultIds.length}`)
            + (incomplete ? ', more may match' : '');
        return {
            type: 'similarity',
            description: `${scoped} · top ${got}`,
            filter: { logic: 'AND', filters: [{ field: 'id', operator: 'in', value: resultIds }] },
            metadata: { search: { id: searchId, label: scoped, found: resultIds.length, limit, incomplete } },
        };
    };
    // The results land on the stages as they are when they arrive, so a chip added or removed while the search ran
    // stays that way. A re-run (the chip's "top N") replaces only its own chip, whatever its scope.
    const showSearchResults = (stage: ViewStage, scope: SearchScope, rerun: boolean) => {
        const searchId = stage.metadata?.search?.id;
        if (rerun) {
            setViewStages(current => {
                const at = current.findIndex(s => s.metadata?.search?.id === searchId);
                return at < 0 ? [...current, stage] : current.map((s, i) => (i === at ? stage : s));
            });
            return;
        }
        if (scope === 'all') {
            showResultsAsView(stage);
            return;
        }
        // As showResultsAsView, but the filters it searched within stay.
        setViewStages(current => [...current.filter(s => s.type !== 'similarity'), stage]);
        setSimpleFilters({});
        setAdvancedFilters({ logic: 'AND', filters: [] });
        setBrushedIds([]);
        setCurrentPolygon(null);
        setCurrentEmbeddingRegion(null);
        clearSelection();
    };

    // Natural-language search: the server CLIP-text-encodes the prompt and returns the
    // closest samples; shown as a similarity stage (same ranked-grid path as Find Similar).
    const handleTextSearch = async (prompt: string, limit: number, scope: SearchScope, searchId: string, rerun = false) => {
        if (!datasetId) return;
        const kept = searchKept(scope);
        setIsSearching(true);
        // Sequence guard: a slow earlier query must not clobber a newer one's results.
        const seq = ++textSearchSeq.current;
        try {
            const field = (embeddingFields || []).includes('clip')
                ? 'clip'
                : (embeddingFields || []).find(f => !f.includes('_patch_') && f !== 'clip_obj') || (embeddingFields || [])[0];
            const results = await searchSimilar({ datasetId, text: prompt, embeddingField: field, limit, filters: searchFilters(kept) });
            if (seq !== textSearchSeq.current) return;
            const resultIds = results.map(s => s.id);
            showSearchResults(searchStage(`Similar to “${prompt}”`, kept, resultIds, limit, searchId, results.incomplete), scope, rerun);
        } catch (error) {
            // The server explains 501 (encoder not installed) / 400 (non-CLIP field) precisely.
            alert(`❌ Text search failed: ${error instanceof Error ? error.message : error}`);
        } finally {
            setIsSearching(false);
        }
    };

    // Reverse image search: rank the grid by CLIP similarity to an uploaded image or an
    // image URL. Mirrors handleTextSearch (same CLIP field pick, sequence guard, and
    // 'similarity' view stage), differing only in the query source.
    const handleImageSearch = async (input: ImageSearchInput, limit: number, scope: SearchScope, searchId: string, rerun = false) => {
        if (!datasetId) return;
        const kept = searchKept(scope);
        setIsSearching(true);
        const seq = ++textSearchSeq.current;
        try {
            const field = (embeddingFields || []).includes('clip')
                ? 'clip'
                : (embeddingFields || []).find(f => !f.includes('_patch_') && f !== 'clip_obj') || (embeddingFields || [])[0];
            const results = await searchByImage({
                datasetId,
                imageBase64: input.imageBase64,
                imageUrl: input.imageUrl,
                embeddingField: field,
                limit,
                filters: searchFilters(kept),
            });
            if (seq !== textSearchSeq.current) return;
            const resultIds = results.map(s => s.id);
            const shortLabel = input.label.length > 40 ? `${input.label.slice(0, 37)}…` : input.label;
            showSearchResults(searchStage(`Similar to 🖼 ${shortLabel}`, kept, resultIds, limit, searchId, results.incomplete), scope, rerun);
        } catch (error) {
            // The server explains 501 (encoder not installed) / 400 (non-CLIP field / bad image) precisely.
            alert(`❌ Image search failed: ${error instanceof Error ? error.message : error}`);
        } finally {
            setIsSearching(false);
        }
    };

    // Show exact (hash) duplicates of the selected sample
    const handleShowDuplicates = async (mode: string) => {
        if (!datasetId || selectedIds.length < 1) return;
        setIsSearching(true);
        try {
            const { sample_ids } = await sampleDuplicates(datasetId, selectedIds[0], mode);
            // The backend returns just the seed itself when there are no duplicates.
            if (!sample_ids || sample_ids.length <= 1) {
                alert('No exact duplicates found for this image.');
                return;
            }
            // "Show duplicates" is a fresh selection — clear any active embeddings lasso /
            // map polygon first, or the brushed id-filter is suppressed and nothing changes.
            setCurrentEmbeddingRegion(null);
            setCurrentPolygon(null);
            setSelectionSource('Duplicates');
            setBrushedIds(sample_ids);
        } catch (error) {
            console.error('Show duplicates failed:', error);
            alert(`❌ Show duplicates failed: ${error instanceof Error ? error.message : 'Unknown error'}`);
        } finally {
            setIsSearching(false);
        }
    };


    // Panel Renderer
    const renderPanel = (type: PanelType, panelId: string) => {
        const g = getGrain(panelId);  // this panel's grain (image|object) + optional pivot
        const owns = ownsSelection(g.grain);  // a grid shows (and tags, exports) only a selection of its grain
        const pivotCount = Array.isArray(g.pivot?.value) ? (g.pivot.value as unknown[]).length : 0;
        const rank = rankForGrain(g.grain);  // similarity rank list for this grid's grain
        // On an object→image ranked grid, outline the matching object's box on each parent image.
        const highlightBoxes = g.grain === 'image' ? similarityRank.parentBoxMap : undefined;
        switch (type) {
            case 'grid':
                return (
                    <GridPanel
                        datasetId={datasetId!}
                        dataset={dataset}
                        datasetAnswered={answered}
                        filters={withGrain(stagedFilters, g.grain, g.pivot, hasObjects)}
                        filtersReady={grainKnown || !stagedFilters.filters?.length}
                        grainMode={g.grain}
                        onGrainModeChange={hasObjects ? (mode) => {
                            // Per-panel grain switch. Only the grid's own checkbox selection is
                            // grain-scoped (it highlights cells by id, meaningless across grains),
                            // so clear that. The embeddings region and brush selection are
                            // server-side filters that cross-link via withGrain (a clip_img region
                            // resolves to those images' objects on the object grid), so they PERSIST.
                            setPanelGrain(prev => ({ ...prev, [panelId]: { grain: mode, pivot: null } }));
                            clearSelection();
                        } : undefined}
                        onShowObjects={hasObjects ? () => handleShowObjectsOfSelected(panelId) : undefined}
                        onShowImages={hasObjects ? () => handleShowImagesOfSelected(panelId) : undefined}
                        onFindUnlabeledClick={selectedIds.length === 1 ? () => setFindUnlabeled({ objectId: selectedIds[0], panelId }) : undefined}
                        pivotImageCount={pivotCount}
                        onClearPivot={() => setPanelGrain(prev => ({ ...prev, [panelId]: { grain: 'object', pivot: null } }))}
                        rankOrderIds={rank.ids}
                        rankByParent={rank.byParent}
                        highlightBoxes={highlightBoxes}
                        schema={schema || []}
                        selectedIds={owns ? selectedIds : NO_IDS}
                        selectAllActive={owns && !!selectAll}
                        deselectedIds={owns ? deselectedIds : NO_IDS}
                        selectionCount={owns ? selectionCount : 0}
                        otherSelection={!owns && selectionGrain ? { count: selectionCount, grain: selectionGrain } : undefined}
                        activeOverlayFields={activeOverlayFields}
                        overlayConfigs={overlayConfigs}
                        onSampleClick={(s) => openSampleView(s, panelId)}
                        onToggleSelection={(sid) => {
                            setSelectionSource('Grid');
                            if (claimSelection(g.grain)) toggleSampleSelected(sid);
                            else setSelectedIds([sid]);
                        }}
                        onRangeSelection={(ids, select = true) => {
                            setSelectionSource('Grid');
                            if (!claimSelection(g.grain)) {
                                if (select) setSelectedIds(ids);
                            } else if (selectAll) {
                                // In select-all mode a range toggles EXCEPTIONS: "deselect" adds to
                                // the exception set, "select" removes from it.
                                const s = new Set(ids);
                                setDeselectedIds(select
                                    ? deselectedIds.filter(id => !s.has(id))
                                    : [...new Set([...deselectedIds, ...ids])]);
                            } else if (select) {
                                setSelectedIds([...new Set([...selectedIds, ...ids])]);
                            } else {
                                const remove = new Set(ids);
                                setSelectedIds(selectedIds.filter(sid => !remove.has(sid)));
                            }
                        }}
                        onClearSelection={clearSelection}
                        onSelectAll={() => selectAllVisible(withGrain(stagedFilters, g.grain, g.pivot, hasObjects), g.grain)}
                        guest={user?.role === 'guest'}
                        onTagClick={() => setShowTagModal(true)}
                        onExportClick={() => setExportGrain(g.grain)}
                        // Always: with nothing filtered or selected it exports the whole dataset (the
                        // button only appeared once a filter, draft or selection existed).
                        canExport
                        onFindSimilarClick={(embeddingFields && embeddingFields.length > 0) ? () => {
                            // Seed = the selected row from THIS panel's own sample list. Fall back
                            // to a minimal seed carrying the panel's grain (media_type) when the
                            // selection isn't on the loaded page — all the search needs is the id +
                            // grain (object seed -> clip_obj).
                            const found = getGridSamplesRef(panelId).current.find(s => s.id === selectedIds[0]);
                            setSimilaritySeedIds(selectedIds.length > 1 ? [...selectedIds] : null);
                            setSimilaritySearchSample(found ?? ({ id: selectedIds[0], media_type: g.grain } as unknown as Sample));
                        } : undefined}
                        hashFields={hashFieldsData || []}
                        onShowDuplicates={handleShowDuplicates}
                        // A mirror's tags are the primary's (with tags both ways, a tag edit here is made there), and its own
                        // tags (`@local.tags`) are its own while it follows: the tag dialog offers whichever it may edit.
                        canTag={!dataset?.mirror || dataset.mirror.state !== 'stopped'}
                        tagRefusal={tagRefusal}
                        canDeleteObjects={!dataset?.mirror}
                        deleteObjectsRefusal={refusal(level, 'edit')}
                        gridSamplesRef={getGridSamplesRef(panelId)}
                        gridMoreRef={getGridMoreRef(panelId)}
                        // Patches are a sub-grid of IMAGES only. An object-grain grid never shows
                        // them — even though gridPatchMode is shared state, so selecting a scale on
                        // one (image) grid doesn't leak overlays onto an object grid.
                        selectedPatches={g.grain === 'object' ? undefined : patchState.selectedPatches}
                        onPatchSelect={g.grain === 'object' ? undefined : patchState.handlePatchGridSelect}
                        availablePatchScales={g.grain === 'object' ? [] : patchState.availablePatchScales}
                        patchScaleLabels={patchState.patchScaleLabels}
                        gridPatchMode={g.grain === 'object' ? null : patchState.gridPatchMode}
                        onGridPatchModeChange={patchState.setGridPatchMode}
                        onClearPatches={patchState.clearSelectedPatches}
                    />
                );
            case 'filters':
                return (
                    <div className="h-full w-full overflow-y-auto bg-zinc-900">
                        {/* Mounted once this visit's dataset answer is in (not a cached one): whether its
                            sections open expanded is read then, so no section moves afterwards. */}
                        {(datasetFetchedOnOpen || datasetError) && <FilterSidebar
                            key={datasetId}
                            expandAll={dataset?.sidebar_expand_all ?? false}
                            datasetId={datasetId!}
                            level={level}
                            schema={schema || []}
                            isLoading={schemaLoading}
                            filters={simpleFilters}
                            globalFilters={imageGrainFilters}
                            pickerView={pickerView}
                            onChange={handleSimpleFilterChange}
                            activeOverlayFields={activeOverlayFields}
                            onToggleOverlay={(field) => {
                                setActiveOverlayFields(prev =>
                                    toggleOverlayField(prev, field, schema)
                                );
                            }}
                            onSchemaUpdate={() => {
                                queryClient.invalidateQueries({ queryKey: ['schema', datasetId] });
                            }}
                            lightningMode={lightningMode}
                            filterActive={(globalFilters.filters?.length ?? 0) > 0}
                            appliedFilters={globalFilters}
                            valuesUpdating={schemaIsPrevious}
                        />}
                    </div>
                );
            case 'embeddings':
                return (
                    <div className="h-full w-full overflow-hidden bg-zinc-900">
                        <EmbeddingsPanel
                            datasetId={datasetId!}
                            dataset={dataset}
                            level={level}
                            schema={schema || []}
                            selectedIds={brushedIds}
                            highlightedIds={scatterHighlightIds}
                            // userFilters (grain-less): the panel grain-wraps internally by its
                            // selected embedding field (clip_img/clip_patch -> image, clip_obj ->
                            // object), so a cross-grain filter still populates each scatter from its
                            // partners (e.g. find-similar objects shows their parent images in the
                            // clip_img scatter). hasObjects gates the cross-grain link on.
                            filters={userFilters}
                            hasObjects={hasObjects}
                            onSelection={(ids, region) => {
                                setSelectionSource('Embeddings');
                                if (region) {
                                    // Lasso: the region token is the FULL server-side
                                    // selection filter (incl. off-screen points). Keep the
                                    // visible ids as brushedIds so the scatter stays
                                    // HIGHLIGHTED and the panel's clear button shows — the
                                    // filter builder uses the token (not brushedIds) while a
                                    // region is active, so this does NOT narrow the selection.
                                    setCurrentEmbeddingRegion(region);
                                    setBrushedIds(ids);
                                } else if (region === null) {
                                    // Cleared lasso.
                                    setCurrentEmbeddingRegion(null);
                                    setBrushedIds([]);
                                } else {
                                    // Immediate visible-point highlight (bounded).
                                    setBrushedIds(ids);
                                }
                            }}
                            patchHighlightKeys={patchState.embeddingHighlightKeys}
                            onPatchSelection={patchState.handleMapPatchSelection}
                            onPatchSelectionEnd={patchState.endMapPatchSelection}
                        />
                    </div>
                );
            case 'map':
                return (
                    <div className="h-full w-full relative bg-zinc-900">
                        {currentPolygon && (
                            <div className="absolute top-3 left-3 z-10">
                                <button
                                    onClick={() => setCurrentPolygon(null)}
                                    className="bg-purple-500/20 hover:bg-purple-500/30 text-purple-200 border border-purple-500/50 text-xs px-2 py-1 rounded flex items-center gap-2 transition-colors"
                                    title="Clear polygon selection"
                                >
                                    <span>Polygon selected</span>
                                    <span className="text-xs">✕</span>
                                </button>
                            </div>
                        )}
                        <MapPanel
                            datasetId={datasetId!}
                            datasetAnswered={answered}
                            filters={mapDisplayFilters}
                            regions={mapRegions}
                            regionsRestored={stagesRestored}
                            selectedIds={selectedIds}
                            initialPolygon={currentPolygon}
                            onSelection={(ids, polygon) => {
                                setSelectionSource('Map');
                                // MapPanel's lasso only ever emits a Polygon feature.
                                setCurrentPolygon((polygon as Feature<Polygon> | null | undefined) ?? null);
                                // Only auto-select individual IDs if under 10K to prevent browser crash
                                // The polygon filter already scopes the grid regardless
                                if (ids.length > 0 && ids.length <= 10000) {
                                    claimSelection('image');  // the map's points are images
                                    setSelectedIds(ids);
                                }
                            }}
                        />
                    </div>

                );
            case 'histogram':
                return (
                    <div className="h-full w-full overflow-hidden bg-zinc-900">
                        <HistogramPanel
                            datasetId={datasetId!}
                            datasetAnswered={answered}
                            schema={schema || []}
                            globalFilters={imageGrainFilters}
                            activeOverlayFields={activeOverlayFields}
                            onToggleOverlay={(field) => {
                                setActiveOverlayFields(prev =>
                                    toggleOverlayField(prev, field, schema)
                                );
                            }}
                        />
                    </div>
                );
            case 'duplicates':
                return (
                    <div className="h-full w-full overflow-hidden bg-zinc-900">
                        <DuplicatesPanel
                            datasetId={datasetId!}
                            datasetAnswered={answered}
                            level={level}
                            hasObjects={hasObjects}
                            selectedIds={selectedIds}
                            onSelection={(ids) => {
                                setSelectionSource('Duplicates');
                                // A lasso still held would keep filtering and these ids would be ignored.
                                setCurrentEmbeddingRegion(null);
                                setBrushedIds(ids);
                            }}
                            onSampleClick={(s) => openSampleView(s, null)}
                            onToggleSelection={(id) => {
                                setSelectionSource('Duplicates');
                                // The panel's groups are images.
                                const kept = claimSelection('image') ? selectedIds : NO_IDS;
                                setSelectedIds(
                                    kept.includes(id)
                                        ? kept.filter(sid => sid !== id)
                                        : [...kept, id]
                                );
                            }}
                        />
                    </div>
                );
            case 'concepts':
                return (
                    <div className="h-full w-full overflow-hidden bg-zinc-900">
                        <ConceptsPanel
                            datasetId={datasetId!}
                            datasetAnswered={answered}
                            level={level}
                            onSampleClick={(s) => openSampleView(s, null)}
                        />
                    </div>
                );
            case 'sparse-sample':
                return (
                    <div className="h-full w-full overflow-hidden bg-zinc-900">
                        <SparseSamplePanel
                            datasetId={datasetId!}
                            datasetAnswered={answered}
                            filters={imageGrainFilters}
                            onSelection={(ids) => {
                                setSelectionSource('Sparse Sample');
                                // A lasso still held would keep filtering and these ids would be ignored.
                                setCurrentEmbeddingRegion(null);
                                setBrushedIds(ids);
                            }}
                        />
                    </div>
                );
            default:
                return (
                    <div className="flex items-center justify-center h-full text-zinc-500 text-sm">
                        Select a panel type from the dropdown above
                    </div>
                );
        }
    };

    // Find similar: a search remembers what it searched for, so its chip's "top N" can run it again.
    const searchable = (embeddingFields || []).some(f => !f.includes('_patch_') && f !== 'clip_obj');
    const newSearchId = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    const runTextSearch = (prompt: string) => {
        const search = { id: newSearchId(), scope: searchScope, text: prompt };
        setLastSearch(search);
        void handleTextSearch(prompt, searchLimitOf(searchLimit), search.scope, search.id);
    };
    const runImageSearch = (input: ImageSearchInput) => {
        const search = { id: newSearchId(), scope: searchScope, image: input };
        setLastSearch(search);
        void handleImageSearch(input, searchLimitOf(searchLimit), search.scope, search.id);
    };
    const changeSearchLimit = (limit: number) => {
        setSearchLimit(limit);
        if (lastSearch?.text != null) void handleTextSearch(lastSearch.text, limit, lastSearch.scope, lastSearch.id, true);
        else if (lastSearch?.image) void handleImageSearch(lastSearch.image, limit, lastSearch.scope, lastSearch.id, true);
    };
    const hasDraft = hasUnappliedChanges || brushedIds.length > 0 || selectedIds.length > 0 || !!currentPolygon;
    // Copy link (lib/links.ts): the applied filters and the grid's sort, and the sample shown when given. The draft
    // isn't applied, so it isn't in the link.
    const copyDatasetLink = (sampleId?: number) => {
        if (datasetId == null) return;
        const stages = viewStages;
        const link = (async () => datasetLink({
            origin: window.location.origin,
            datasetId,
            stages,
            expired: expiredSelections,
            source: sourceView,
            parts: await linkQueryParts(datasetId, stages, linkTexts.current),
            sort: gridSortRef.current,
            sample: sampleId,
        }))();
        const copied = sampleId !== undefined ? 'Link to this sample copied' : stages.length ? 'Link to these filters copied' : 'Link to this dataset copied';
        void copyLink(link, hasDraft ? `${copied}. It holds the applied filters only, not the draft.` : copied, addToast);
    };

    if (!isMounted) return null;

    // No access (403) or no such dataset (404): one clear page, instead of every panel repeating
    // "Couldn't load data: Access denied for this dataset".
    if (datasetError instanceof ApiError && (datasetError.status === 403 || datasetError.status === 404)) {
        return (
            <div className="h-screen flex flex-col bg-zinc-950">
                <Header />
                <div data-testid="dataset-unavailable" className="flex-1 flex flex-col items-center justify-center gap-3 text-center">
                    <p className="text-zinc-300">
                        {datasetError.status === 403 ? "You don't have access to this dataset." : "This dataset doesn't exist."}
                    </p>
                    <Link href="/" className="text-sm text-cyan-400 hover:text-cyan-300">← Back to datasets</Link>
                </div>
            </div>
        );
    }

    // A link's filters are on their way (a view fetched, a query parsed): no panel opens on the filters this
    // browser had saved, which would be queried and shown only to be replaced.
    if (linkPending) {
        return (
            <div className="h-screen flex flex-col bg-zinc-950">
                <Header />
                <div data-testid="link-opening" className="flex-1 flex flex-col items-center justify-center gap-3 text-sm text-zinc-400">
                    {linkFailure ? (
                        <>
                            <p role="alert" className="text-amber-300">{linkFailure}</p>
                            <div className="flex gap-3">
                                <button
                                    onClick={() => {
                                        setLinkFailure(null);
                                        linkOpenedRef.current = false;
                                        setLinkTries(tries => tries + 1);
                                    }}
                                    className="px-3 py-1.5 rounded bg-cyan-600 hover:bg-cyan-500 text-white font-medium"
                                >
                                    Try again
                                </button>
                                <button
                                    onClick={() => {
                                        setLinkFailure(null);
                                        void settleOpenedLink(null, null);
                                    }}
                                    className="px-3 py-1.5 rounded bg-zinc-800 hover:bg-zinc-700 text-white"
                                >
                                    Open the dataset without it
                                </button>
                            </div>
                        </>
                    ) : 'Opening the link…'}
                </div>
            </div>
        );
    }

    return (
        <div className="h-screen flex flex-col bg-zinc-950">
            <Header />
            {/* The digest and the statistics marker the sidebar's fields came with, for the key in use (not the previous
                key's, shown meanwhile), once no newer answer for it is on its way (the page's own edits ask for one): the
                jobs poll's digest differs once a field's kind changed, its marker once a statistics run finished. */}
            {dataset && datasetId != null && <DatasetJobs key={datasetId} datasetId={datasetId} onShowHistory={() => setIsJobHistoryOpen(true)} fieldsDigest={schemaIsPrevious || schemaFetching ? undefined : schemaAnswer?.digest} statsMarker={schemaIsPrevious || schemaFetching ? undefined : schemaAnswer?.statsMarker} showsPending={showsPendingField} />}
            {dataset?.deleting && <DatasetDeletion dataset={dataset} />}

            {/* Sub-header: the dataset, its draft (not yet applied) filters, and its tools */}
            <div className="border-b border-zinc-800 bg-zinc-900/50 shrink-0">
                <div className="px-6 py-2.5 flex items-center gap-4">
                    <Link href="/" className="text-zinc-400 hover:text-white transition-colors flex items-center gap-1 text-sm font-medium shrink-0">
                        ← Back
                    </Link>
                    <div className="h-4 w-px bg-zinc-800" />
                    <div className="flex-1 min-w-[10rem]">
                        <h1 className="text-lg font-bold text-white truncate flex items-center gap-2" title={dataset?.name}>
                            <span className="truncate">{dataset?.name || `Dataset ${datasetId}`}</span>
                            {dataset?.mirror && <MirrorBadge mirror={dataset.mirror} />}
                        </h1>
                        <DatasetDescription description={dataset?.description} />
                        {selectionNotice?.view === stagedViewKey && <p role="status" className="text-xs text-zinc-400">{selectionNotice.message}</p>}
                    </div>

                    {/* Draft (not yet applied) filters: one chip each, each clearable (✕), then Clear Draft / Apply. */}
                    {hasDraft && (
                        <div data-testid="draft-filters" className="flex flex-wrap items-center justify-end gap-2 text-xs">
                            <span className="text-[11px] text-zinc-500">Not applied:</span>
                            {/* Embeddings lasso = an AREA. Always shown as a "region" chip
                                (never individual points), whether or not the server token
                                has resolved yet. */}
                            {(currentEmbeddingRegion || (selectionSource === 'Embeddings' && brushedIds.length > 0)) && (
                                <DraftChip
                                    tone={staleDraftLasso ? 'amber' : 'indigo'}
                                    label={currentEmbeddingRegion?.cuts?.length ? 'Embeddings 3D region' : 'Embeddings region'}
                                    warning={staleDraftLasso ? lassoWarning(staleDraftLasso, mapLayouts3) : undefined}
                                    onClear={() => { setCurrentEmbeddingRegion(null); setBrushedIds([]); }}
                                />
                            )}
                            {/* Brush/point selection from other panels (map / duplicates / sparse) */}
                            {brushedIds.length > 0 && selectionSource !== 'Embeddings' && !currentEmbeddingRegion && (
                                <DraftChip
                                    tone={selectionSource === 'Map' ? 'purple' : 'indigo'}
                                    label={`${selectionSource && selectionSource !== 'Manual' ? selectionSource : 'Selection'} (${brushedIds.length.toLocaleString()} selected)`}
                                    onClear={() => setBrushedIds([])}
                                />
                            )}
                            {/* Grid checkbox selection */}
                            {selectedIds.length > 0 && (
                                <DraftChip
                                    tone="cyan"
                                    label={`Grid (${selectedIds.length.toLocaleString()} selected)`}
                                    onClear={clearSelection}
                                />
                            )}
                            {/* Token Select-All (large selection held server-side; selectedIds is empty) */}
                            {selectAll && (
                                <DraftChip
                                    tone="cyan"
                                    label={`Select All (${selectionCount.toLocaleString()} selected)`}
                                    onClear={clearSelection}
                                />
                            )}
                            {/* Map polygon region */}
                            {currentPolygon && (
                                <DraftChip tone="purple" label="Map region" onClear={() => setCurrentPolygon(null)} />
                            )}
                            {/* The sidebar's picks, one chip per field, so each says what it is and can go alone */}
                            {Object.entries(simpleFilters).map(([key, value]) => {
                                // One filter comes back as itself; nothing as an empty AND group.
                                const filter = convertSimpleFiltersToComplex({ [key]: value });
                                if (filter.filters && filter.filters.length === 0) return null;
                                return (
                                    <DraftChip
                                        key={key}
                                        tone="zinc"
                                        label={describeFilter(filter)}
                                        onClear={() => setSimpleFilters(Object.fromEntries(Object.entries(simpleFilters).filter(([other]) => other !== key)))}
                                    />
                                );
                            })}
                            {(advancedFilters.filters?.length ?? 0) > 0 && (
                                <DraftChip tone="zinc" label="Advanced filters" onClear={() => setAdvancedFilters({ logic: 'AND', filters: [] })} />
                            )}
                            <button
                                onClick={() => {
                                    setSimpleFilters({});
                                    setAdvancedFilters({ logic: 'AND', filters: [] });
                                    setBrushedIds([]);
                                    setCurrentPolygon(null);
                                    setCurrentEmbeddingRegion(null);
                                    clearSelection();
                                }}
                                className="px-3 py-1.5 text-xs font-medium text-zinc-400 hover:text-white bg-zinc-800 hover:bg-zinc-700 rounded transition-colors flex items-center gap-1"
                            >
                                <Cross2Icon className="w-3 h-3" />
                                Clear Draft
                            </button>
                            {hasUnappliedChanges && (
                                <button
                                    onClick={applyFilters}
                                    data-testid="apply-filters"
                                    className="px-3 py-1.5 text-xs font-medium text-white bg-cyan-600 hover:bg-cyan-500 rounded transition-colors flex items-center gap-1"
                                >
                                    <CheckIcon className="w-3 h-3" />
                                    Apply
                                </button>
                            )}
                        </div>
                    )}

                    <div className="flex shrink-0 items-center gap-2">
                        {datasetId && (
                            <ViewManager
                                datasetId={datasetId}
                                currentFilters={globalFilters} // View content filters (legacy/compiled)
                                currentViewStages={viewStages} // New: Stages history
                                defaultViewId={dataset?.default_view_id ?? null}
                                mirror={dataset?.mirror ?? null}
                                level={level}
                                onDefaultViewChanged={() => queryClient.invalidateQueries({ queryKey: ['dataset', datasetId] })}
                                onLoadView={(view) => {
                                    const stages = view.content.viewStages;
                                    if (!stages) return;
                                    const chosen = ++viewChosen.current;
                                    const open = (opened: Awaited<ReturnType<typeof openedStages>>) => {
                                        if (chosen !== viewChosen.current) return;
                                        openView(view, opened.stages, opened.saved);
                                        setExpiredSelections([]);
                                        if (opened.dropped.length) addToast(missingConceptsNotice(opened.dropped, `the view “${view.name}”`), 'warning', 10000);
                                    };
                                    if (stages.some(stage => filterHasConcept(stage.filter))) void openedStages(view.dataset_id, stages).then(open);
                                    else open({ stages, saved: stages, dropped: [] });
                                }}
                                sourceView={sourceView}
                                onViewSaved={(view) => {
                                    // The applied filters are the view's now (a temporary selection aside, which it
                                    // can't hold). The default view's get its mark again, and the dataset its filters.
                                    const saved = view.content.viewStages ?? [];
                                    if (view.id === defaultView?.id) {
                                        if (sameStages(saved, viewStages)) setViewStages(defaultViewStages({ ...defaultView, content: view.content }));
                                        queryClient.invalidateQueries({ queryKey: ['dataset', datasetId] });
                                    }
                                    setSourceView(sourceOf(view, saved));
                                }}
                            />
                        )}
                        <button
                            onClick={() => copyDatasetLink()}
                            data-testid="copy-link"
                            className="px-3 py-1 border rounded text-sm transition-colors flex items-center gap-2 bg-zinc-800 text-zinc-300 border-zinc-700 hover:bg-zinc-700 hover:text-white"
                            title="Copy a link that opens this dataset on the applied filters and the grid's sort. It opens only for people who can open the dataset."
                        >
                            <Link2Icon />
                            Copy link
                        </button>
                        <button
                            onClick={() => setIsJobHistoryOpen(true)}
                            data-testid="open-job-history"
                            className="px-3 py-1.5 text-xs font-medium text-zinc-400 hover:text-white bg-zinc-800 hover:bg-zinc-700 rounded transition-colors"
                            title="Job history"
                        >
                            Jobs
                        </button>
                        <button
                            onClick={() => setIsSettingsOpen(true)}
                            className="p-2 text-zinc-400 hover:text-white hover:bg-zinc-800 rounded-full transition-colors"
                            title="Dataset Settings"
                        >
                            <GearIcon className="w-5 h-5" />
                        </button>
                        <button
                            onClick={() => setLightningMode(prev => !prev)}
                            className={`p-1.5 rounded-md transition-colors ${lightningMode
                                ? 'text-yellow-400 bg-yellow-400/10 hover:bg-yellow-400/20'
                                : 'text-zinc-600 hover:bg-zinc-900 hover:text-zinc-300'
                            }`}
                            title={`Fast mode: ${lightningMode ? 'ON' : 'OFF'}`}
                        >
                            <Rocket className="w-4 h-4" />
                        </button>
                    </div>
                </div>

                {/* Filter bar: Add Filter and Find similar, the applied filters as chips, and what they come to */}
                <div className="px-6 pb-3 pt-0">
                    <QueryBuilderBar
                        stages={viewStages}
                        mapLayouts={dataset?.map_layouts}
                        mapLayouts3={dataset?.map_layouts3}
                        canUpdateView={mayUpdateView(sourceView, user, can(level, 'edit'))}
                        expiredSelections={expiredSelections}
                        onRemoveExpired={(index) => setExpiredSelections(prev => prev.filter((_, i) => i !== index))}
                        onRemoveStage={removeStage}
                        onUpdateStage={updateStage}
                        onAddStage={addStage}
                        onClearAll={resetFilters}
                        defaultView={defaultView}
                        onShowAll={showAllImages}
                        datasetId={datasetId!}
                        schema={schema || []}
                        actions={
                            <FindSimilar
                                onTextSearch={searchable ? runTextSearch : undefined}
                                onImageSearch={searchable ? runImageSearch : undefined}
                                isSearching={isSearching}
                                allowImageUrl={user?.role !== 'guest'}
                                limit={searchLimit}
                                onLimitChange={setSearchLimit}
                                scope={searchScope}
                                onScopeChange={setSearchScope}
                                hasFilters={viewStages.some(s => s.type !== 'similarity')}
                            />
                        }
                        trailing={
                            <div data-testid="total-samples" className="whitespace-nowrap px-2 text-sm text-zinc-300">
                                {/* While the COUNT runs this said "0 samples" — 13 s on main for one filter.
                                    On a dataset with object rows it counts the IMAGE grain, so
                                    say images: "2000 samples" sat next to "11,072 objects". */}
                                {appliedCount !== undefined
                                    ? `${appliedCount} ${hasObjects ? 'images' : 'samples'}`
                                    : isRescoringRefusal(globalCountFailure)
                                        ? 'Waiting for concept scoring…'
                                        : globalCountError && answered ? 'Count unavailable' : 'Counting…'}
                            </div>
                        }
                        activeSearchId={lastSearch?.id ?? null}
                        onSearchLimit={changeSearchLimit}
                    />
                </div>
            </div>

            <div className="flex-1 overflow-hidden bg-zinc-950">
                <PanelLayout
                    renderPanel={renderPanel}
                    getIsActive={(type) => {
                        if (type === 'filters' && filterMode === 'simple') return true;
                        return false;
                    }}
                />
            </div>



            {
                // eslint-disable-next-line react-hooks/refs -- modal navigation snapshots the independently subscribed grid cache
                selectedSample && (() => {
                    // Prev/next walks the sample list of the panel the modal was opened from,
                    // indexed by the CLICKED row (modalSourceId) — not selectedSample, which for
                    // an object grid is the parent IMAGE and isn't in the object-id list. Stepping
                    // re-runs handleSampleClick so the next row re-derives its shown sample/box.
                    const samples = modalSourcePanelId ? getGridSamplesRef(modalSourcePanelId).current : [];
                    const idx = samples.findIndex(s => s.id === modalSourceId);
                    // At the last LOADED row, Next fetches the grid's next page instead of dead-ending.
                    const more = modalSourcePanelId ? getGridMoreRef(modalSourcePanelId).current : null;
                    const atLoadedEnd = idx >= 0 && idx === samples.length - 1;
                    const canLoadNext = atLoadedEnd && !!more && more.hasMore();
                    // Select the row that was CLICKED: in object grain the modal shows the parent
                    // image, and toggling that id selected an image no object grid highlights
                    //. The context helpers also honour token Select-All.
                    const selectionTarget = modalSourceId ?? selectedSample.id;
                    // That row's grain: its grid's, or (opened from another panel) the sample's own.
                    const modalGrain: Grain = modalSourcePanelId
                        ? getGrain(modalSourcePanelId).grain
                        : selectedSample.media_type === 'object' ? 'object' : 'image';
                    const sampleIsSelected = ownsSelection(modalGrain) && isSampleSelected(selectionTarget);
                    // Next and previous rewrite the view's history entry (its address names the row shown).
                    const step = (row: Sample) => {
                        void handleSampleClick(row, modalSourcePanelId!);
                        stepSample({ id: row.id, panelId: modalSourcePanelId });
                    };
                    return (
                        <SampleModal
                            sample={selectedSample}
                            activeMediaField={modalMediaField}
                            availableMediaFields={dataset?.media_fields || ['filepath']}
                            defaultMediaField={dataset?.modal_media_field}
                            activeOverlayFields={activeOverlayFields}
                            overlayConfigs={overlayConfigs}
                            segmentationConfig={dataset?.segmentation_config}
                            // A mirror's settings, its default rules included, are its primary's: trying one is fine, saving isn't.
                            classRuleRefusal={refusal(level, 'edit')}
                            onSaveClassRule={datasetId != null && !dataset?.mirror
                                ? async (fieldName, rule) => {
                                    await setClassRule(datasetId, fieldName, rule);
                                    await queryClient.invalidateQueries({ queryKey: ['dataset', datasetId] });
                                }
                                : undefined}
                            onMediaFieldChange={setModalMediaField}
                            highlightBox={highlightBox}
                            highlightCuboidField={highlightCuboidField}
                            highlightCuboidId={highlightCuboidId}
                            onClose={() => { closeSample(); hideSampleView(); }}
                            hasPrevious={idx > 0}
                            hasNext={(idx >= 0 && idx < samples.length - 1) || canLoadNext}
                            onPrevious={idx > 0 ? () => step(samples[idx - 1]) : undefined}
                            onNext={idx >= 0 && idx < samples.length - 1
                                ? () => step(samples[idx + 1])
                                : canLoadNext
                                    ? async () => {
                                        const longer = await more!.loadNextPage();
                                        const next = longer[longer.findIndex(s => s.id === modalSourceId) + 1];
                                        if (next) step(next);
                                    }
                                    : undefined}
                            isSelected={sampleIsSelected}
                            onToggleSelection={() => {
                                setSelectionSource('Grid');
                                if (claimSelection(modalGrain)) toggleSampleSelected(selectionTarget);
                                else setSelectedIds([selectionTarget]);
                            }}
                            onFindSimilar={embeddingFields && embeddingFields.length > 0 ? () => {
                                // Seed with the CLICKED row (an object in object grain), like Space does.
                                const seed = samples[idx] ?? selectedSample;
                                setSelectedSample(null);
                                replaceSample(null);  // its search then sets new filters: never Back, which would undo them
                                setSimilaritySeedIds(null);
                                setSimilaritySearchSample(seed);
                            } : undefined}
                            onTag={() => setTagSampleId(selectedSample.id)}
                            tagRefusal={tagRefusal}
                            // The row opened (an object shows as its parent image): a link to it opens the same view.
                            onCopyLink={() => copyDatasetLink(modalSourcePanelId != null && modalSourceId != null ? modalSourceId : selectedSample.id)}
                            onCloseOverlay={() => setTagSampleId(null)}
                            overlay={tagSampleId !== null && datasetId ? (
                                <TagManagementModal
                                    mirror={dataset?.mirror ?? null}
                                    selectedSampleIds={[tagSampleId]}
                                    selectionCount={1}
                                    datasetId={datasetId}
                                    onClose={() => setTagSampleId(null)}
                                    onUpdate={async () => {
                                        notifySamplesMutated(datasetId);
                                        queryClient.invalidateQueries({ queryKey: ['schema', datasetId] });
                                        // The view shows a snapshot of the sample: re-read it so its Properties
                                        // list the new tags (the grid refreshes via notifySamplesMutated).
                                        const id = tagSampleId;
                                        // Asked again after a network error (readAgain, lib/api.ts).
                                        const resp = await getSamples(datasetId, 1, 0, { field: 'id', operator: 'in', value: [id] },
                                            undefined, undefined, undefined, undefined, undefined, undefined, undefined, {});
                                        const fresh = resp.items?.[0];
                                        if (fresh) setSelectedSample(cur => (cur && cur.id === id ? fresh : cur));
                                    }}
                                />
                            ) : undefined}
                            availablePatchScales={patchState.availablePatchScales}
                            patchScaleLabels={patchState.patchScaleLabels}
                            onPatchSearch={patchState.handlePatchSearch}
                            patchScale={patchState.gridPatchMode}
                            onPatchScaleChange={patchState.setGridPatchMode}
                        />
                    );
                })()
            }

            {datasetId != null && (
                <DatasetJobHistoryDialog datasetId={datasetId} level={level} open={isJobHistoryOpen} onOpenChange={setIsJobHistoryOpen} />
            )}

            {
                isSettingsOpen && dataset && (
                    <DatasetSettingsModal
                        dataset={dataset}
                        onClose={() => setIsSettingsOpen(false)}
                        onViewSamples={(token, total, label) => {
                            // Apply the version-diff selection as a server-side stage
                            // (in_selection token) — no id list materialized client-side.
                            setSelectionSource(`Version: ${label}`);
                            setCurrentEmbeddingRegion(null);
                            setBrushedIds([]);
                            setViewStages([{
                                type: 'filter',
                                description: `Version: ${label}`,
                                filter: { logic: 'AND', filters: [{ field: 'id', operator: 'in_selection', value: token }] },
                            }]);
                            setIsSettingsOpen(false);
                        }}
                    />
                )
            }

            {
                similaritySearchSample && embeddingFields && embeddingFields.length > 0 && (
                    <SimilaritySearchModal
                        sample={similaritySearchSample}
                        seedCount={similaritySeedIds?.length ?? 1}
                        embeddingFields={embeddingFields || []}
                        currentFilters={globalFilters}
                        currentViewCount={appliedCount}
                        hasDraftFilters={hasUnappliedChanges}
                        onSearch={handleSimilaritySearch}
                        onClose={() => setSimilaritySearchSample(null)}
                    />
                )
            }

            {
                findUnlabeled && (
                    <FindUnlabeledModal
                        availablePatchScales={patchState.availablePatchScales}
                        patchScaleLabels={patchState.patchScaleLabels}
                        onSearch={(patchScale, limit) =>
                            handleFindUnlabeled(findUnlabeled.objectId, findUnlabeled.panelId, patchScale, limit)}
                        onClose={() => setFindUnlabeled(null)}
                    />
                )
            }

            {
                showTagModal && datasetId && (
                    <TagManagementModal
                        mirror={dataset?.mirror ?? null}
                        staleLassoMap={staleSelectionLasso?.field ?? null}
                        selectedSampleIds={selectedIds}
                        selectionToken={selectAll?.token ?? null}
                        excludedIds={deselectedIds}
                        selectionCount={selectionCount}
                        datasetId={datasetId}
                        onClose={() => setShowTagModal(false)}
                        onUpdate={() => {
                            // The grid's page cache lives outside React Query — signal it
                            // directly so tag changes show without a manual filter change.
                            // (['samples']/['grid-samples'] were dead keys nothing used.)
                            notifySamplesMutated(datasetId);
                            queryClient.invalidateQueries({ queryKey: ['schema', datasetId] });
                        }}
                    />
                )
            }

            {exportGrain && datasetId && (
                <ExportDialog
                    datasetId={datasetId}
                    schema={schema || []}
                    dataset={dataset}
                    appliedCount={appliedCount}
                    // Export applies the same IMAGE grain `appliedCount` is measured at, so the
                    // displayed count and the exported rows describe the same set.
                    hasObjects={hasObjects}
                    // A selection of the other grain isn't the opening grid's to export.
                    offerSelection={ownsSelection(exportGrain)}
                    onClose={() => setExportGrain(null)}
                />
            )}
        </div >
    );
}
