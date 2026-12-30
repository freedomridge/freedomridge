import type { PatchScaleInfo } from './patch-scales';
import type { ScatterPoints, ScatterRow } from './scatter-points';
import type { RegionCut } from './scatter-camera';
import type { ClassRule } from './class-rules';
import type { DefaultView } from './default-view';
import type { AccessLevel } from './access-level';
import type { MultiPolygon } from 'geojson';
import type { AssistantCalls } from './assistant-calls';
import type { MapDims } from './map-layouts';

// Segmentation visualization configuration
export interface FieldColorConfig {
    colorByAttribute: 'label' | 'id';
    valueColors?: Record<string, string>;  // label name -> hex color (for polygons/detections)
    idColors?: Record<string, string>;     // class ID -> hex color (for masks)
    opacity?: number;
}

export interface SegmentationConfig {
    default_mask_targets?: Record<string, string>;  // id -> class name
    mask_targets?: Record<string, Record<string, string>>;  // field -> {id -> class name}
    color_scheme?: {
        color_pool?: string[];
        opacity?: number;
        fields?: Record<string, FieldColorConfig>;
    };
    class_rules?: Record<string, ClassRule>;  // class-probability field -> its default rule
}

export interface Dataset {
    id: number;
    deleting?: boolean;
    deletion_job_id?: string | null;
    name: string;
    description: string;
    media_fields: string[];
    grid_media_field: string;
    modal_media_field: string;
    segmentation_config?: SegmentationConfig;
    // True: every signed-in user sees the dataset. False (the default for new datasets): admins and the
    // users and groups it is shared with.
    is_global: boolean;
    // What a global dataset gives every signed-in user. Not read while it is private.
    everyone_level?: 'view' | 'tag' | 'edit';
    // GET /datasets and GET /datasets/{id} only: the caller's level in the dataset (backend/access.py).
    access_level?: AccessLevel | null;
    created_at: string;
    // GET /datasets/{id} only: the filter sidebar opens with every field expanded and computed (the
    // dataset's rows are few enough to filter every field at once).
    sidebar_expand_all?: boolean | null;
    // The public saved view the app opens the dataset on (lib/default-view.ts). Set by an administrator
    // (PATCH default_view_id; null removes it). `default_view` is GET /datasets/{id} only.
    default_view_id?: number | null;
    default_view?: DefaultView | null;
    // GET /datasets/{id} only: each embeddings map's current layout id, by map (a whole-image field or a patch
    // scale). A map not listed has layout id null: not laid out again since the upgrade that added layout ids.
    map_layouts?: Record<string, string> | null;
    /** The 3D layout's id of each map that has one (a region drawn on the 3D view records it). */
    map_layouts3?: Record<string, string> | null;
    // The layouts setting: which layouts the dataset's embeddings maps have (lib/map-layouts.ts).
    map_dims: MapDims;
    // GET /datasets/{id} only: the maps whose 2D places are a view of their 3D layout.
    flat_maps?: string[] | null;
    // GET /datasets/{id} and a change of map_dims: the maps whose next fit removes a layout, by that layout.
    will_remove?: { '2d': string[]; '3d': string[] } | null;
    // Set when the dataset is a read-only mirror of one on a primary instance (docs/FOLLOWERS.md).
    mirror?: DatasetMirror | null;
    // The assistant may not read it (docs/ASSISTANT.md): this server's own, a mirror's too. Set at manage.
    assistant_closed?: boolean;
}

export interface DatasetMirror {
    state: 'copying' | 'following' | 'stopped';
    primary_url: string | null;
    origin_dataset_id: number;
    tags: 'primary' | 'both';
    views: 'primary' | 'both';
    // Shared views on the primary that use a concept: concepts belong to each instance, so they stay there.
    concept_views: string[];
    // How many versions the primary keeps of the dataset. They stay there too. null: it hasn't said.
    primary_versions?: number | null;
}

export interface ActiveDatasetJob {
    id: string;
    kind: string;
    lane: 'user' | 'maintenance' | 'background';
    placement: 'server' | 'compute';
    state: 'running' | 'queued';
    started_by: string;
    progress: { done: number; total: number | null; message: string | null };
    cancel_requested: boolean;
    can_cancel: boolean;
    stalled: boolean;
    retry_delayed: boolean;
    // false: a job about this dataset that owns no dataset lane (an index review)
    dataset_lane?: boolean;
    // a queued job not started yet: what it waits for ("for another index build to finish ...")
    waiting_for?: string | null;
    // the kind of the earlier job of its lane it waits for, if that is what it waits for (named with jobName)
    waiting_for_kind?: string | null;
}

export interface ActiveDatasetJobs {
    running: ActiveDatasetJob[];
    resuming: ActiveDatasetJob[];
    waiting: ActiveDatasetJob[];
    next_cursor: string | null;
    // What the dataset's fields' kinds are made of now; differs from the digest of the fields a page shows once a
    // field's kind changed (DatasetJobs asks for them again).
    fields_digest?: string;
    // The dataset's last finished statistics run, as an opaque text (null while none ever finished); differs from the
    // marker of the fields a page shows once a run finished since (DatasetJobs asks again while one shows as pending).
    // Absent from an older server.
    stats_marker?: string | null;
}

export async function getActiveDatasetJobs(datasetId: number, cursor?: string): Promise<ActiveDatasetJobs> {
    const params = new URLSearchParams({ limit: '25' });
    if (cursor) params.set('cursor', cursor);
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/jobs/active?${params}`, { credentials: 'include' });
    if (!response.ok) throw new ApiError(response.status, 'Could not read dataset jobs');
    return response.json();
}

export interface JobRecord {
    created_by?: number | null;
    id: string;
    kind: string;
    dataset_id: number | null;
    lane: 'user' | 'maintenance' | 'background';
    placement: 'server' | 'compute';
    state: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
    progress: { done: number; total: number | null; message: string | null };
    started_by?: string;
    created_at: string;
    started_at: string | null;
    finished_at: string | null;
    attempt: number;
    failures: number; // failed tries in a row: only a step that publishes a new checkpoint sets it back to 0
    max_failures: number; // the failures in a row after which the job fails, by kind
    field?: string | null; // an index build's field
    cancel_requested: boolean;
    waiting_for?: string | null; // a queued job not started yet: what it waits for
    waiting_for_kind?: string | null; // the earlier job of its lane it waits for, if that is it (named with jobName)
    can_control?: boolean; // the job lists only: whether the caller may stop, resume or discard it
    result?: unknown; // only sent to admins and the job's submitter
    error?: unknown; // only sent to admins and the job's submitter
}

export interface JobRecordPage {
    items: JobRecord[];
    next_cursor: string | null;
}

async function getJobPage(path: string, cursor?: string): Promise<JobRecordPage> {
    const params = new URLSearchParams({ limit: '25' });
    if (cursor) params.set('cursor', cursor);
    const response = await fetch(`${API_BASE}${path}?${params}`, { credentials: 'include' });
    await ensureOk(response, 'Could not read job history');
    return response.json();
}

export function getDatasetJobHistory(datasetId: number, cursor?: string): Promise<JobRecordPage> {
    return getJobPage(`/datasets/${datasetId}/jobs`, cursor);
}

// Jobs that belong to no dataset (scheduled maintenance); admin only.
export function getGlobalJobs(cursor?: string): Promise<JobRecordPage> {
    return getJobPage('/admin/jobs', cursor);
}

export async function cancelJob(jobId: string): Promise<JobRecord> {
    const response = await fetch(`${API_BASE}/jobs/${jobId}/cancel`, { method: 'POST', credentials: 'include' });
    await ensureOk(response, 'Could not cancel the job');
    return response.json();
}

// Dataset Jobs panel → Schedules (backend/routers/schedules.py).
export interface ScheduleRule {
    enabled: boolean;
    frequency: 'daily' | 'weekly';
    weekday: number | null; // weekly only; 0 = Sunday
    time: string; // 'HH:MM', wall-clock time in `timezone`
    timezone: string;
    min_new_samples: number | null; // null: no sample condition
    min_days_between: number | null; // null: no frequency condition
    window_minutes: number; // a due run starts only this long after its time, else it is skipped
}

export type ScheduleJobType = 'map_refit' | 'index_review';

export interface DatasetSchedule extends ScheduleRule {
    id: number;
    dataset_id: number;
    job_type: ScheduleJobType;
    target: string;
    next_run_at: string | null;
    last_run_at: string | null;
    last_result: { skipped?: string; points?: number } | null;
    last_check: { at: string; ran: boolean; reason: string } | null;
    last_job: {
        id: string;
        state: JobRecord['state'];
        message: string | null;
        created_at: string;
        started_at: string | null;
        finished_at: string | null;
    } | null;
    map: {
        model_id: string | null;
        refitted_at: string | null;
        points_at_refit: number;
        current_points: number;
        new_samples: number;
        refit_running: boolean;
    } | null; // null for an index review
}

export interface DatasetScheduleList {
    items: DatasetSchedule[];
    defaults: ScheduleRule;
    review_defaults?: ScheduleRule;
    // While nothing can run a map re-fit queued now, the server's sentence saying so.
    refit_warning?: string | null;
    // An administrator's: whether "Run on this server" is offered, or why the server cannot run a re-fit.
    can_run_on_server?: boolean;
    run_on_server_refusal?: string | null;
}

export async function getSchedules(datasetId: number): Promise<DatasetScheduleList> {
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/schedules`, { credentials: 'include' });
    await ensureOk(response, 'Could not read schedules');
    return response.json();
}

export async function createSchedule(
    datasetId: number,
    target: string,
    rule: ScheduleRule,
    jobType: ScheduleJobType = 'map_refit',
): Promise<DatasetSchedule> {
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/schedules`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(jobType === 'index_review' ? { job_type: jobType, ...rule } : { job_type: jobType, target, ...rule }),
    });
    await ensureOk(response, 'Could not add the schedule');
    return response.json();
}

export async function updateSchedule(datasetId: number, scheduleId: number, rule: ScheduleRule): Promise<DatasetSchedule> {
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/schedules/${scheduleId}`, {
        method: 'PUT',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(rule),
    });
    await ensureOk(response, 'Could not save the schedule');
    return response.json();
}

export async function deleteSchedule(datasetId: number, scheduleId: number): Promise<void> {
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/schedules/${scheduleId}`, {
        method: 'DELETE',
        credentials: 'include',
    });
    await ensureOk(response, 'Could not delete the schedule');
}

export interface ScheduleRun {
    job_id: string;
    state: string;
    created: boolean;
    // The server's sentence when the job waits for a compute worker that nothing can bring.
    warning?: string | null;
    // Run on this server: the re-fit of the map that waited for a compute worker, cancelled for it.
    replaced_job_id?: string | null;
}

// `onServer`: an administrator's "Run on this server" of a map re-fit.
export async function runSchedule(datasetId: number, scheduleId: number, onServer = false): Promise<ScheduleRun> {
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/schedules/${scheduleId}/run`, {
        method: 'POST',
        credentials: 'include',
        ...(onServer ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ on_server: true }) } : {}),
    });
    await ensureOk(response, 'Could not start the job');
    return response.json();
}


// Index advisor (backend/index_advisor.py; administrators only): Dataset Settings → Indexes and
// Settings → System status.
export interface AdvisorIndex {
    name: string;
    table: string;
    kind: 'core' | 'field' | 'ann' | 'array' | 'other';
    method: string;
    dataset_id: number | null;
    field: string | null;
    definition: string;
    size_bytes: number;
    scans: number;
    last_scan: string | null;
    observed_since: string;
    valid: boolean;
    needed: string[];
    orphan?: boolean; // a field index whose dataset no longer exists
    invalid?: boolean;
    idle_days?: number | null;
}

export interface AdvisorOverlap {
    redundant: AdvisorIndex;
    kept: AdvisorIndex;
    rule: 'duplicate' | 'prefix' | 'operators';
    reason: string;
}

export interface AdvisorUsage {
    uses: number;
    mean_ms: number;
    p50_ms: number | null;
    p95_ms: number | null;
    reference_ms: number | null;
    slower: boolean;
}

export interface AdvisorSuggestion {
    field: string;
    type: string;
    reason: 'slow' | 'index_missing';
    usages: Partial<Record<'filter' | 'sort' | 'facet' | 'histogram', AdvisorUsage>>;
    excess_seconds: number;
    build_seconds: number | null;
    pays_back: boolean | null;
}

export interface IndexReview {
    scope: 'dataset' | 'system';
    dataset_id: number | null;
    reviewed_at: string;
    window_days: number;
    idle_days_required: number; // an index must go this long unused to be listed (two review periods)
    stats_since: string;
    history_since: string; // the later of the statistics start and when the advisor began watching
    enough_history: boolean;
    possibly_unused: AdvisorIndex[];
    too_new: AdvisorIndex[];
    overlapping: AdvisorOverlap[];
    building: AdvisorIndex[];
    needed?: AdvisorIndex[];
    missing_core?: { name: string; table: string }[];
    telemetry_since?: string | null;
    suggested?: AdvisorSuggestion[];
    build_seconds?: number | null;
    skipped?: string;
    // Removals the review closed because their index is back (re-created another way, or a stopped removal)
    recreated?: { index_name: string; removed_at: string; note: string }[];
}

export interface ReviewScheduleRule {
    enabled: boolean;
    frequency: 'daily' | 'weekly';
    weekday: number | null;
    time: string;
    timezone: string;
}

export interface ReviewSchedule extends ReviewScheduleRule {
    id?: number;
    next_run_at: string | null;
    last_run_at: string | null;
}

// An index the advisor removed: removing (the drop job runs), removed (gone: Restore), restoring,
// stopped (the removal ended with the index still there: Remove again), or back (re-created another way).
export interface AdvisorRemoval {
    id: number;
    index_name: string;
    table: string;
    kind: AdvisorIndex['kind'];
    field: string | null;
    definition: string;
    size_bytes: number | null;
    scans: number | null;
    last_scan: string | null;
    observed_since: string | null;
    reason: string | null;
    removed_by: string | null;
    removed_at: string;
    dropped_at: string | null;
    state: 'removing' | 'removed' | 'restoring' | 'stopped' | 'back';
    restore_failed: string | null;
}

export interface IndexAdvisorState {
    removed?: AdvisorRemoval[];
    // Indexes with a removal or restore queued or running (a removal is recorded by its first step).
    pending_actions?: string[];
    // A dataset's fields whose index is being rebuilt in the background (after an upgrade): not indexed until it is.
    rebuilding?: string[];
    review: IndexReview | null;
    review_job: { id: string; finished_at: string | null } | null;
    active_job: { id: string; state: 'queued' | 'running'; created_at: string } | null;
    last_failure: { id: string; state: string; finished_at: string | null; message: string | null } | null;
    schedule: ReviewSchedule | null;
    window_days: number;
    dataset?: { id: number; name: string };
}

function advisorPath(datasetId?: number) {
    return datasetId === undefined ? '/admin/index-advisor' : `/datasets/${datasetId}/index-advisor`;
}

export async function getIndexAdvisor(datasetId?: number): Promise<IndexAdvisorState> {
    const response = await fetch(`${API_BASE}${advisorPath(datasetId)}`, { credentials: 'include' });
    await ensureOk(response, 'Could not read the index review');
    return response.json();
}

// Start a field's vector index build and answer at once: the Jobs list shows it (a power user's or admin's).
export async function buildAnnIndex(datasetId: number, field: string): Promise<unknown> {
    const response = await fetch(`${API_BASE}/datasets/${datasetId}/quality/ann-index?wait=false`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ field }),
    });
    await ensureOk(response, 'Could not start the index build');
    return response.json();
}

export async function reviewIndexes(datasetId?: number): Promise<{ job_id: string; state: string }> {
    const response = await fetch(`${API_BASE}${advisorPath(datasetId)}/review?wait=false`, {
        method: 'POST',
        credentials: 'include',
    });
    await ensureOk(response, 'Could not start the index review');
    return response.json();
}

export async function removeIndex(
    name: string,
    definition: string,
    reason: 'unused' | 'overlap' | 'invalid',
): Promise<{ job_id: string; state: string }> {
    const response = await fetch(`${API_BASE}/admin/indexes/${encodeURIComponent(name)}/remove?wait=false`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ definition, reason }),
    });
    await ensureOk(response, 'Could not remove the index');
    return response.json();
}

export async function restoreIndex(name: string): Promise<{ job_id: string; state: string }> {
    const response = await fetch(`${API_BASE}/admin/indexes/${encodeURIComponent(name)}/restore?wait=false`, {
        method: 'POST',
        credentials: 'include',
    });
    await ensureOk(response, 'Could not restore the index');
    return response.json();
}

export async function saveSystemReviewSchedule(rule: ReviewScheduleRule): Promise<ReviewSchedule> {
    const response = await fetch(`${API_BASE}/admin/index-advisor/schedule`, {
        method: 'PUT',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(rule),
    });
    await ensureOk(response, 'Could not save the review schedule');
    return response.json();
}

export interface Sample {
    id: number;
    version_id?: number;
    filepath: string;
    media_type: string;
    tags: string[];
    // Per-sample JSONB blob: a handful of well-known string keys plus arbitrary
    // dynamic fields (annotations, heatmaps, per-field overlays) read by name at
    // runtime, so the open index stays `any`.
    metadata: {
        filename?: string;
        source_id?: string;
        thumbnail_path?: string;
        // eslint-disable-next-line @typescript-eslint/no-explicit-any -- dynamic sample JSONB; fields read by name at runtime
        [key: string]: any;
    };
    location?: {
        type: string;
        coordinates: [number, number];
    };
    // On a mirror, its own fields (`@local.<name>`, lib/local-fields.ts).
    local_metadata?: Record<string, unknown> | null;
    local_tags?: string[] | null;
    distance?: number;
    created_at?: string;
    last_modified_at?: string;
}

export interface Filters {
    // Per-field draft filter values are genuinely heterogeneous (scalars, arrays,
    // {min,max} ranges, {_op} markers) and consumed via untyped index access in the
    // sidebar, which relies on `any` to bypass indexed-access narrowing.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any -- dynamic per-field draft-filter map; see comment
    [key: string]: any;
}


export interface User {
    id: number;
    username: string;
    email?: string;
    created_at: string;
}

export interface ViewStage {
    type: 'filter' | 'selection' | 'map_region' | 'similarity';
    description: string;
    filter: ComplexFilter; // Only the filter this stage ADDS; the global filter is the AND of all stages.
    // Heterogeneous per-stage bag
    // (count/source/collapse/config/dupGroupCollapse/groupRep/originalDescription),
    // read by name without narrowing by panels we can't widen the contract for.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any -- heterogeneous per-stage metadata bag read by name
    metadata?: any;
}

export interface View {
    id: number;
    dataset_id: number;
    user_id?: number;
    name: string;
    description?: string;
    slug: string;
    content: {
        filters: ComplexFilter; // Legacy, kept for backward compatibility and as the "compiled" filter
        viewStages?: ViewStage[]; // The history of how we got here
        sort?: string;
        order?: 'asc' | 'desc';
        made_on?: string; // The follower instance the view was made on (docs/FOLLOWERS.md)
        made_by?: string; // Who made it there: shown only, set by the primary (docs/FOLLOWERS.md)
    };
    is_public: boolean;
    shared_with_user_ids: number[];
    created_at: string;
    from_primary?: boolean; // On a mirror: this view is the copy of one on its primary
    updated_at?: string | null; // When its filters last changed (stamped by the database); null: not since 2.11
}

export interface ComplexFilter {
    // Logic Node
    logic?: 'AND' | 'OR' | 'NOT';
    filters?: ComplexFilter[];

    // Leaf Node
    field?: string;
    operator?: '=' | '!=' | '>' | '<' | '>=' | '<=' | 'in' | 'not in' | 'contains' | 'geo_polygon' | 'geo_polygon_exclude' | 'geo_region' | 'geo_region_exclude' | 'embedding_polygon' | 'embedding_polygon_exclude' | 'embedding_region_3d' | 'in_selection' | 'is_null' | 'is_not_null' | 'is_empty' | 'is_not_empty' | 'exists' | 'not_exists' | 'concept_select' | 'concept_exclude' | 'parent_matches' | 'has_matching_object' | 'cg_self' | 'unlinked_object';
    // Leaf value shape depends on the operator: scalar for comparisons, an array
    // for in/not-in, a ring of [lon,lat]/[x,y] points for geo_/embedding_polygon, a
    // string token for in_selection, an object {concept_id, op, threshold} for
    // concept_select/concept_exclude, null for is_null/exists/not_exists. Consumers
    // (query builders, stage editor) bind it straight into untyped form controls, so
    // the leaf value stays `any`.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any -- operator-dependent leaf value bound into untyped form controls
    value?: any;
    // embedding_polygon: the layout of the map the polygon was drawn on (the scatter's layout_id; none for one drawn
    // before 2.11, or on a map not laid out again since). The app compares it with the map's current one
    // (lib/stale-lasso.ts) to warn; the server keeps it and never filters by it.
    layout_id?: string | null;
    // embedding_polygon: the re-fitted map's model the polygon was drawn on. 2.11 ignores it, and writes it beside
    // layout_id until 2.12, for followers on 2.10 or earlier (lib/stale-lasso.ts lassoFilter).
    model_id?: string | null;
    // embedding_region_3d (lassos drawn on the 3D view; its value is their cuts, lib/scatter-camera.ts RegionCut): the
    // 3D layout they were drawn on, compared with the map's current one as layout_id is.
    layout3_id?: string | null;
}

export type DeclaredFieldType = 'unknown' | 'boolean' | 'number' | 'string' | 'datetime' | 'list' | 'object';

export type FacetProvenance = 'exact' | 'cached' | 'pending' | 'out_of_budget';

export interface SchemaField {
    declared_type?: DeclaredFieldType;
    // 'local': a mirror's own field (`@local.<name>`, docs/FOLLOWERS.md), stored beside the primary's.
    origin?: 'metadata' | 'native_array' | 'system' | 'local';
    // Who may change it: on a mirror, 'primary' for the primary's fields and 'self' for this server's own.
    owner?: 'self' | 'primary';
    values_complete?: boolean;
    values_truncated?: boolean;
    stats_pending?: boolean;
    name: string;
    // 'derived': an embedding / hash / location (derivedFieldNames), presence-only in the stage editor.
    type: 'unknown' | 'list' | 'object' | 'string' | 'number' | 'boolean' | 'enum' | 'array' | 'datetime' | 'filepath' | 'heatmap' | 'class_probabilities' | 'segmentation' | 'masks' | 'keypoints' | 'cuboids' | 'classification' | 'detections' | 'polygons' | 'derived';
    min?: number | string;
    max?: number | string;
    values?: string[];
    is_promoted?: boolean;
    // Its index is being rebuilt in the background (after an upgrade): not indexed until it is, results stay right.
    index_rebuilding?: boolean;
    index_rebuild_waiting?: string;  // why the rebuild hasn't started (a stopped bulk job), when it waits
    // false: the field's name cannot be used in a query, so it keeps its dataset values for every filter.
    filterable?: boolean;
    // false: not listed in the filter sidebar (parent_id, which names each object's image); still in the schema for
    // the stage editor, the query editor and the sample modal.
    sidebar?: boolean;
    display_type?: string | null;
    null_count?: number;  // samples with no value for this field (drives the "(no value)" filter)
    sortable?: boolean;  // false for native array columns (tags, ...): the grid sort can't order by them
    // Which sample set this field's facet (values or min/max) describes, for the active filter:
    // 'exact' = the filtered set; 'cached' = the whole dataset; 'pending' = the whole dataset until
    // the field is opened (lightning mode); 'out_of_budget' = the whole dataset, the filtered query
    // ran out of time.
    provenance?: FacetProvenance;
    // Per-field overlay display config (heatmaps): UI-set colormap/range/opacity.
    config?: { colormap?: string; range?: [number, number]; opacity?: number } | null;
    // What the field means (Dataset Settings → Fields): 'set' when someone wrote the description, 'default' when the
    // server supplies one (the built-in fields and the SDK's metrics), null when there is none. A unit falls back to
    // the default's on its own. values_private: its values aren't given to the assistant (not shown in the app).
    description?: string | null;
    unit?: string | null;
    description_source?: 'set' | 'default' | null;
    values_private?: boolean;
}

export interface HistogramBucket {
    key: string | number | null;
    count: number;
    label?: string;
    range?: {
        min: number;
        max: number;
        min_label?: string | null;
        max_label?: string | null;
    };
}

export interface HistogramResponse {
    field: string;
    total: number;
    buckets: HistogramBucket[];
    bins?: number;
    missing?: number;
    // Categorical only: total distinct categories (the returned buckets may be a top-N subset) and
    // the sample count in categories beyond those returned — so the cap is shown, never silent.
    distinct_total?: number;
    other_count?: number;
    // Set only by getHistogramPreview: counts are of sampled rows, not of the whole set.
    approximate?: boolean;
    preview?: HistogramPreviewInfo;
}

export interface HistogramPreviewInfo {
    status: 'ok' | 'not_broad' | 'insufficient_sample' | 'timeout' | 'failed';
    method?: string;
    id_range?: [number, number];
    draws?: number;  // distinct sample ids drawn
    matched?: number;  // drawn rows that are in the dataset and match the filter
    estimated_matching_rows?: number;
}

const API_BASE = '/api';

// --- Asking reads again (contract g18) ---------------------------------------------
// Every read the page makes is asked again after a network error. The query library asks its own queries again
// (app/providers.tsx); readAgain asks the reads made outside it, by the library's own test and waits, written once
// here and shared by both. A read the library, RetryImg, retryDropped, the session check or a timer already asks
// again never goes through it: two mechanisms would stack (a read failing every time asked 16 times).

/** How many more times a read is asked after its first failure. */
export const MORE_TRIES = 3;

/** Whether a read that has failed `failureCount` times before this failure (0 at the first) is asked again, by its
 * answer's status: undefined for no answer (a network error, or a body that failed in mid-read). A 5xx and a 429 are
 * asked again (a restart looks like a 502, 503 or 504 to the page); any other 4xx is an answer. The query library's
 * test, and this helper's. */
export function asksAgain(failureCount: number, status: number | undefined): boolean {
    if (status === 429) return failureCount < MORE_TRIES;
    if (status !== undefined && status >= 400 && status < 500) return false;
    return failureCount < MORE_TRIES;
}

/** The wait before asking again after failure number `failureCount` (from 0): 1, 2 and 4 seconds (never over 10). */
export function askAgainDelay(failureCount: number): number {
    return Math.min(1000 * 2 ** failureCount, 10_000);
}

/** No answer: `fetch` rejected, or the body failed in mid-read. The browser gives both as a TypeError; a request the
 * page gave up itself is an AbortError, never asked again. */
export function isNetworkError(error: unknown): boolean {
    return error instanceof TypeError;
}

/** Whether an answer is a failure the library would ask again (a 5xx or a 429), not an answer to hand over. */
function failedAnswer(status: number): boolean {
    return status >= 500 || status === 429;
}

/** A job poll that is no news (rule 4): no answer, a 5xx, or a 429 (a poll refused for its pace says nothing about
 * the job). The poll goes on at its own pace; any other 4xx is an answer. */
export function pollIsNoNews(error: unknown): boolean {
    const status = (error as { status?: unknown } | null | undefined)?.status;
    return isNetworkError(error) || (typeof status === 'number' && (status >= 500 || status === 429));
}

interface Read {
    /** The route, as the server names it. */
    route: string;
    /** Its handler on the server, by file and function. */
    handler: string;
    /** Why a second identical request changes nothing more than the first did and uses up nothing limited (rule 2):
     * what the server's handler does, read with its callees. */
    why: string;
    /** Where the page asks it outside the query library. */
    where: string;
}

/**
 * The reads that go through the helper (rule 2's list, rule 3): each one a read by the bar, made outside the query
 * library and asked again by nothing else. A call names its entry as its first argument, so a read is added here,
 * with its reason, before it can be asked again. tests/read-again.test.cjs holds the list against the code.
 */
export const READS = {
    'samples-query': {
        route: 'POST /api/datasets/{id}/samples/query',
        handler: 'backend/routers/datasets.py list_samples_post',
        why: 'count and page SELECTs only: a selection token is read, never extended or used up; a concept filter starts no scoring',
        where: "the grid's page reads, its range select and next page; the export's loop; opening an object's image, a linked sample and a selection's images; the sample read again after tagging",
    },
    'map-points': {
        route: 'POST /api/datasets/{id}/map_points',
        handler: 'backend/routers/datasets.py get_dataset_map_points_post',
        why: 'SELECTs only (a SET LOCAL of the plan cache mode changes nothing kept)',
        where: "the map's fit to the selected samples",
    },
    'map-extent': {
        route: 'POST /api/datasets/{id}/map_extent',
        handler: 'backend/routers/datasets.py get_dataset_map_extent',
        why: 'one aggregate SELECT of the matching samples\' longitudes and latitudes',
        where: "the map's Zoom to Data, and its fits to an applied region and to a drawn polygon",
    },
    'embeddings-lookup': {
        route: 'POST /api/datasets/{id}/embeddings/lookup',
        handler: 'backend/routers/embeddings.py lookup_coordinates',
        why: 'one SELECT of the stored map coordinates of the samples named',
        where: "the embeddings map's points for selected samples it has not drawn",
    },
    'embeddings-lookup-patches': {
        route: 'POST /api/datasets/{id}/embeddings/lookup-patches',
        handler: 'backend/routers/embeddings.py lookup_patch_coordinates',
        why: 'one SELECT of the stored map coordinates of the patches named',
        where: "the embeddings map's points for selected patches it has not drawn",
    },
    'embeddings-select-region': {
        route: 'POST /api/datasets/{id}/embeddings/select-region',
        handler: 'backend/routers/embeddings.py select_region',
        why: 'a box SELECT and a polygon test in memory; it makes no selection token (its answer\'s token is always null)',
        where: "a lasso on a patch field's embeddings map",
    },
    search: {
        route: 'POST /api/search',
        handler: 'backend/routers/search.py vector_search',
        why: "a nearest-neighbour SELECT; a text is encoded by a model the server keeps (loaded once, the same each time)",
        where: 'Find Similar from a sample or a selection, and the text search',
    },
    'search-by-image': {
        route: 'POST /api/search/by-image',
        handler: 'backend/routers/search.py search_by_image',
        why: 'the image encoded, then the same nearest-neighbour SELECT; an image address is read by the server, never written',
        where: 'the search by an uploaded image or an image address',
    },
    'concept-step': {
        route: 'GET /api/datasets/{id}/concepts/{concept_id}/step',
        handler: 'backend/routers/concepts.py concept_step',
        why: 'a SELECT with an OFFSET',
        where: "a concept card's step buttons",
    },
    'sample-duplicates': {
        route: 'POST /api/datasets/{id}/hashes/sample-duplicates',
        handler: 'backend/routers/hashes.py sample_duplicates',
        why: 'one SELECT of the stored hashes equal to the sample\'s',
        where: "Find Duplicates of the selected sample",
    },
    'sparse-sample': {
        route: 'POST /api/datasets/{id}/sparse-sample',
        handler: 'backend/routers/sampling.py sparse_sample_route',
        why: 'one candidate SELECT and sampling in memory; its slot is held only while it runs, never used up',
        where: 'the Sparse Sample panel',
    },
    'tag-counts': {
        route: 'POST /api/datasets/{id}/samples/tag-counts',
        handler: 'backend/routers/datasets.py get_tag_counts',
        why: 'counts in a read-only transaction; the tag values it registers on sight are inserted only when missing, so a second request inserts nothing',
        where: 'the tag dialog, as it opens',
    },
    'version-current-diff': {
        route: 'GET /api/datasets/{id}/versions/current-diff/{version_id}',
        handler: 'backend/routers/versions.py diff_current',
        why: 'count SELECTs on the live tables; nothing materialised or kept',
        where: 'the count asked before a version is reverted',
    },
    dataset: {
        route: 'GET /api/datasets/{id}',
        handler: 'backend/routers/datasets.py get_dataset',
        why: 'an access check and SELECTs of the dataset, its default view and its map layouts',
        where: "the default view's name asked before a version is reverted",
    },
    versions: {
        route: 'GET /api/datasets/{id}/versions',
        handler: 'backend/routers/versions.py list_versions',
        why: 'one SELECT of the dataset\'s versions',
        where: "the home page's latest version of each dataset",
    },
    'filter-query-parse': {
        route: 'POST /api/datasets/{id}/filter_query/parse',
        handler: 'backend/routers/filter_query.py parse_filter_query',
        why: "SELECTs of the dataset's fields, concepts and regions; the parser itself is pure",
        where: "the stage editor's query text, and the check that a link's query text reads back as its filters",
    },
    'filter-query-format': {
        route: 'POST /api/datasets/{id}/filter_query/format',
        handler: 'backend/routers/filter_query.py format_filter_query',
        why: 'a SELECT of the dataset\'s concepts; the writer itself is pure',
        where: "the stage editor's Query tab, and the address's query text",
    },
    'dataset-views': {
        route: 'GET /api/datasets/{id}/views',
        handler: 'backend/routers/views.py list_dataset_views',
        why: 'one SELECT of the views the user may see',
        where: 'the Saved Views list, as it opens',
    },
    view: {
        route: 'GET /api/views/{slug}',
        handler: 'backend/routers/views.py get_view',
        why: 'a SELECT by slug and an access check; nothing is stamped',
        where: 'Saved Views: going back to the view as it is now',
    },
    concepts: {
        route: 'GET /api/datasets/{id}/concepts',
        handler: 'backend/routers/concepts.py list_concepts',
        why: 'one SELECT of the dataset\'s concepts and their scoring jobs',
        where: "naming the concepts of a link's query text",
    },
    config: {
        route: 'GET /api/config',
        handler: 'backend/main.py get_config',
        why: 'answers an environment value; no database, no session',
        where: 'the sign-in page, whether the demo is on',
    },
} as const satisfies Record<string, Read>;

export type ReadName = keyof typeof READS;

/**
 * Reads that pass the bar but do NOT go through the helper, and why: rule 1 (another mechanism asks them already) or a
 * choice of this piece. The tests hold that none of them is named in a helper call.
 */
export const LEFT_OUT: Record<string, string> = {
    'field-stats': "the sidebar's schema and facets: asked again only after a rescoring refusal, on purpose (retries stacking there caused lock contention and connection resets); the facets have a Retry button",
    'query-library': "every read inside a query of the library (useQuery, useQueries, useInfiniteQuery, fetchQuery): the library asks it again, by asksAgain and askAgainDelay; among them the map's view, the embeddings map, a concept's preview and boundary, the snapshot page, the duplicates, the counts",
    'retry-dropped': "opening a link (its view, its working view, its query text, the concepts of its saved stages) and Select All's reads: retryDropped asks them again (3 tries in all)",
    'session-check': 'GET /api/auth/me: the session check asks again every 5 seconds until it is answered',
    timers: 'reads the page asks again on a timer anyway (the jobs indicator, job history, schedules, the index advisor)',
    'job-poll': "waitForJob's GET /api/jobs/{id}: polled on at its own pace until the job ends (rule 4), never by a count of tries",
    pictures: 'pictures are asked again as a grid tile is (lib/picture-tries.ts), not by this helper',
    autocomplete: "a value search as the user types: each keystroke asks again and supersedes the last (its own signal), and its failure is shown at once (pinned by e2e/registry-review.spec.ts)",
    'storage-test': "the storage page's Test button: its answer is the test the user asked for, shown at once; pressing it again asks again",
    'launcher-check': "the on-demand workers' Check button: as the storage test",
};

/** A caller's say in a further try: `stillWanted` answers false once the answer would be dropped anyway (a view
 * that changed, a fit no longer wanted), and no further try is made. */
export interface AskAgain {
    stillWanted?: () => boolean;
}

/** Stand-ins for a test: the browser's fetch, and the wait (which ends with the signal's reason when it fires). */
export interface ReadAgainEnv {
    fetch?: typeof fetch;
    wait?: (ms: number, signal?: AbortSignal | null) => Promise<void>;
}

function pause(ms: number, signal?: AbortSignal | null): Promise<void> {
    return new Promise((resolve, reject) => {
        if (signal?.aborted) {
            reject(signal.reason);
            return;
        }
        const stop = () => {
            clearTimeout(timer);
            reject(signal?.reason);
        };
        const timer = setTimeout(() => {
            signal?.removeEventListener('abort', stop);
            resolve();
        }, ms);
        signal?.addEventListener('abort', stop, { once: true });
    });
}

/** The answer with its body read whole: a cut body fails here (a TypeError), not later at the caller. The caller reads
 * the bytes in its own form (json, text, arrayBuffer, blob), from memory, where a read cannot fail in mid-read. */
async function readWhole(response: Response): Promise<Response> {
    const status = response.status;
    const empty = status < 200 || status === 204 || status === 205 || status === 304;
    const body = empty ? null : await response.arrayBuffer();
    return new Response(body, { status, statusText: response.statusText, headers: response.headers });
}

/**
 * A read made outside the query library, asked again as the library asks its own: no answer (a network error, or a
 * body that failed in mid-read), a 5xx or a 429, up to 3 more times after 1, 2 and 4 seconds. The same request each
 * time (`init` unchanged). Answers the whole answer: status, headers and the body read whole. After the last try the
 * caller sees what it sees today: the last answer (a 5xx, a 429), or the error rethrown unchanged. A fired signal ends
 * a wait with its reason, and `stillWanted` saying no ends the asking; either way no further try is made.
 */
export async function readAgain(
    read: ReadName,
    input: string,
    init: RequestInit = {},
    { stillWanted }: AskAgain = {},
    env: ReadAgainEnv = {},
): Promise<Response> {
    void read;  // the list's name, read at each call by tests/read-again.test.cjs
    const ask = env.fetch ?? fetch;
    const wait = env.wait ?? pause;
    const signal = init.signal;
    for (let failures = 0; ; failures++) {
        let answer: Response | undefined;
        let error: unknown;
        try {
            answer = await readWhole(await ask(input, init));
        } catch (thrown) {
            if (!isNetworkError(thrown) || signal?.aborted) throw thrown;
            error = thrown;
        }
        if (answer && !failedAnswer(answer.status)) return answer;
        const last = () => {
            if (answer) return answer;
            throw error;
        };
        if (!asksAgain(failures, answer?.status) || (stillWanted && !stillWanted())) return last();
        await wait(askAgainDelay(failures), signal);
        if (stillWanted && !stillWanted()) return last();
    }
}

// A read whose function is called both inside the query library (which asks it again itself) and outside it: the
// outside calls pass `again`, and only those go through the helper (contract g18, rule 1: never two mechanisms).
function readMaybeAgain(read: ReadName, again: AskAgain | undefined, input: string, init?: RequestInit): Promise<Response> {
    return again ? readAgain(read, input, init, again) : fetch(input, init);
}

// --- Sample-mutation signal --------------------------------------------------
// The grid virtualizes over a manual page cache that lives OUTSIDE React Query,
// so queryClient.invalidateQueries can't reach it. Any op that changes sample
// rows (bulk-tag, version revert, bulk-set) calls notifySamplesMutated so the
// grid drops its cache and refetches. datasetId scopes it to the affected grid.
export const SAMPLES_MUTATED_EVENT = 'fridge:samples-mutated';

// How many times the dataset's samples were signalled changed on this page. Part of every count's
// query key (useSampleCount), so after a change each count is asked again, once for all its viewers.
const samplesMutations = new Map<number, number>();

export function samplesMutationVersion(datasetId: number): number {
    return samplesMutations.get(datasetId) ?? 0;
}

export function notifySamplesMutated(datasetId: number) {
    if (typeof window === 'undefined') return;
    samplesMutations.set(datasetId, samplesMutationVersion(datasetId) + 1);
    window.dispatchEvent(new CustomEvent(SAMPLES_MUTATED_EVENT, { detail: { datasetId } }));
}

// --- Long actions ------------------------------------------------------------
// Endpoints whose work can take long (concept scoring, index builds, duplicate rebuilds) run a
// server job and answer within five seconds: the final JSON, or 202 {job_id, state}. A 202 is
// announced (the dataset's Jobs indicator refreshes at once) and then followed to the job's
// result, which has the same shape as the immediate answer.
export const JOB_SUBMITTED_EVENT = 'fridge:job-submitted';

export function notifyJobSubmitted(datasetId: number, jobId: string) {
    if (typeof window === 'undefined') return;
    window.dispatchEvent(new CustomEvent(JOB_SUBMITTED_EVENT, { detail: { datasetId, jobId } }));
}

function jobFailure(job: JobRecord, fallbackMsg: string): string {
    const error = job.error as { message?: unknown } | null | undefined;
    if (error && typeof error === 'object' && error.message) return String(error.message);
    return job.state === 'cancelled' ? `${fallbackMsg}: the job was cancelled` : fallbackMsg;
}

// Follows a job to its end. Leaving the page stops nothing: the job keeps running on the server.
// `onWaiting` hears what the job waits for before it starts (another index build, say), or null once it doesn't, and
// the kind of the earlier job of its lane when that is what it waits for (to name it with job-status's waitingFor).
// A poll that gets no answer, a 5xx or a 429 is no news (a server restarting, a dropped connection, a poll refused for
// its pace): it polls on at its own pace, with no count of tries, until the job ends. Only the job's end or another
// 4xx ends the action (contract g18, rule 4).
export async function waitForJob<T>(
    jobId: string, fallbackMsg: string, intervalMs = 1000, onWaiting?: (waitingFor: string | null, kind: string | null) => void,
): Promise<T> {
    for (;;) {
        let job: JobRecord;
        try {
            job = await getJob(jobId);
        } catch (error) {
            if (!pollIsNoNews(error)) throw error;
            await new Promise(resolve => setTimeout(resolve, intervalMs));
            continue;
        }
        onWaiting?.(job.waiting_for ?? null, job.waiting_for_kind ?? null);
        if (job.state === 'succeeded') return job.result as T;
        if (job.state === 'failed' || job.state === 'cancelled') {
            throw new ApiError(job.state === 'cancelled' ? 409 : 500, jobFailure(job, fallbackMsg));
        }
        await new Promise(resolve => setTimeout(resolve, intervalMs));
    }
}

// A query that filters by a concept whose definition changed answers 409 "Concept … is being
// rescored" until its scoring job finishes (backend require_concept_scores). Such a refusal is
// temporary: queries retry it every RESCORING_RETRY_MS, so every view recovers when the job ends.
export const RESCORING_RETRY_MS = 5000;

export function isRescoringRefusal(error: unknown): boolean {
    return error instanceof ApiError && error.status === 409 && /is being rescored/.test(error.message);
}

// The wait before retry number `attempt` (from 0): a rescore usually ends within minutes; a stopped
// one waits for Resume, so slow down then.
export function rescoringRetryPeriod(attempt: number): number {
    return attempt < 12 ? RESCORING_RETRY_MS : 6 * RESCORING_RETRY_MS;
}

const rescoringTurns = new Map<number, Promise<void>>();

// Resolves at the page's next retry turn: the next multiple of the retry period on the page's own clock
// (performance.now, so pages opened at different moments do not all retry at once). Every refused
// request that waits for it resumes in the same task, so the sidebar's fields refused at different
// moments retry together, in one facet request.
export function rescoringRetryTurn(attempt: number, signal?: AbortSignal): Promise<void> {
    const period = rescoringRetryPeriod(attempt);
    const now = performance.now();
    const at = (Math.floor(now / period) + 1) * period;
    let turn = rescoringTurns.get(at);
    if (!turn) {
        turn = new Promise<void>(resolve => setTimeout(() => {
            rescoringTurns.delete(at);
            resolve();
        }, at - now));
        rescoringTurns.set(at, turn);
    }
    if (!signal) return turn;
    const waited = turn;
    return new Promise<void>((resolve, reject) => {
        const onAbort = () => reject(signal.reason ?? new DOMException('Aborted', 'AbortError'));
        if (signal.aborted) return onAbort();
        signal.addEventListener('abort', onAbort, { once: true });
        void waited.then(() => {
            signal.removeEventListener('abort', onAbort);
            resolve();
        });
    });
}

async function jobResult<T>(
    res: Response, datasetId: number, fallbackMsg: string, onWaiting?: (waitingFor: string | null, kind: string | null) => void,
): Promise<T> {
    await ensureOk(res, fallbackMsg);
    if (res.status !== 202) return res.json();
    const { job_id: jobId } = await res.json();
    notifyJobSubmitted(datasetId, jobId);
    return waitForJob<T>(jobId, fallbackMsg, 1000, onWaiting);
}

// Error that preserves the HTTP status so global 401 handling in providers.tsx
// can distinguish expired sessions from other failures.
export class ApiError extends Error {
    status: number;
    code?: string;
    constructor(status: number, message: string, body?: { code?: unknown }) {
        super(message);
        this.name = 'ApiError';
        this.status = status;
        if (typeof body?.code === 'string') this.code = body.code;
        // A 401 from any API call means the session is gone. Announce it here — at
        // the single choke point every status-bearing API error flows through — so
        // the app logs out even when the caller swallows this error (e.g. a
        // background grid prefetch that does `.catch(() => {})`). Fires before the
        // throw propagates; providers.tsx listens and redirects to login. A deactivated account's session is
        // refused with a 403 saying so (backend/routers/auth.py): it is over too.
        if ((status === 401 || (status === 403 && message === 'Account is inactive')) && typeof window !== 'undefined') {
            window.dispatchEvent(new Event('fridge:unauthorized'));
        }
        noticeLevelRefusal(status, message);
    }
}

// A refusal for want of a level in a dataset (backend/access.py): someone lowered the user's level while the page was
// open. providers.tsx then reads the datasets again, so access_level and every control that follows it catch up.
export const LEVEL_REFUSED_EVENT = 'fridge:level-refused';

/** Whether `message` is the server's refusal for want of a level: "This needs <level> access to the dataset". */
export function isLevelRefusal(message: unknown): boolean {
    return typeof message === 'string' && /^This needs (view|tag|edit|manage) access to the dataset$/.test(message);
}

/** Announces a level refusal (a 403 with that detail). ApiError does it; a raw fetch passes its status and detail. */
export function noticeLevelRefusal(status: number, detail: unknown): void {
    if (status === 403 && isLevelRefusal(detail) && typeof window !== 'undefined') {
        window.dispatchEvent(new Event(LEVEL_REFUSED_EVENT));
    }
}

// Throws an ApiError with the HTTP status. Tries to surface the backend's
// `detail` / `message` from a JSON body so users see the real reason (e.g.
// "Field 'foo' not found") instead of the generic fallback.
async function ensureOk(res: Response, fallbackMsg: string): Promise<void> {
    if (res.ok) return;
    let msg = fallbackMsg;
    let body;
    try {
        body = await res.json();
        if (typeof body?.detail === 'string') msg = body.detail;
        // Older map-writer responses nested the message inside detail.
        else if (typeof body?.detail?.message === 'string') {
            msg = body.detail.message;
            if (typeof body.code !== 'string' && typeof body.detail.code === 'string') {
                body = { ...body, code: body.detail.code };
            }
        }
        else if (Array.isArray(body?.detail)) {
            const details = body.detail.map((item: { msg?: unknown }) => item?.msg).filter((item: unknown) => typeof item === 'string');
            if (details.length) msg = details.join('; ');
        }
        else if (typeof body?.message === 'string') msg = body.message;
    } catch { }
    throw new ApiError(res.status, msg, body);
}

// --- Users ---
export async function createUser(username: string, email?: string): Promise<User> {
    const res = await fetch(`${API_BASE}/users`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, email })
    });
    await ensureOk(res, 'Failed to create user');
    return res.json();
}

export async function getUsers(): Promise<User[]> {
    const res = await fetch(`${API_BASE}/users`);
    await ensureOk(res, 'Failed to fetch users');
    return res.json();
}

// id+username only — unlike getUsers this is not admin-gated, so non-admin
// view owners can pick share targets (ShareViewModal).
export async function getUserNames(): Promise<Pick<User, 'id' | 'username'>[]> {
    const res = await fetch(`${API_BASE}/users/names`);
    await ensureOk(res, 'Failed to fetch users');
    return res.json();
}

// --- Views ---
export async function createView(datasetId: number, view: Partial<View> & { username?: string }): Promise<View> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/views`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(view)
    });
    await ensureOk(res, 'Failed to create view');
    return res.json();
}

// Asked outside the query library only (the Saved Views list): asked again after a network error (readAgain).
export async function getDatasetViews(datasetId: number): Promise<View[]> {
    const res = await readAgain('dataset-views', `${API_BASE}/datasets/${datasetId}/views`);
    await ensureOk(res, 'Failed to fetch views');
    return res.json();
}

// An assistant's working view, for its user (a `w=` link, lib/links.ts): its stages as the filter bar keeps them. Anyone
// else, and a handle that is unknown or has expired, gets a 404 whose message says which.
export interface WorkingView {
    dataset_id: number;
    stages: ViewStage[];
    created_at: string;
    expires_at: string;
}

export async function getWorkingView(handle: string): Promise<WorkingView> {
    const res = await fetch(`${API_BASE}/assistant/views/${encodeURIComponent(handle)}`, { credentials: 'include' });
    await ensureOk(res, "Couldn't read the assistant's view");
    return res.json();
}

// `again`: a call made outside the query library and retryDropped (readAgain).
export async function getView(slug: string, again?: AskAgain): Promise<View> {
    // A slug from a link is any text.
    const res = await readMaybeAgain('view', again, `${API_BASE}/views/${encodeURIComponent(slug)}`);
    await ensureOk(res, 'Failed to fetch view');
    return res.json();
}

// Replaces a saved view's filters with `content` (Update this view): its name, slug, sharing and default-view status
// stay. Its owner or an admin may; a mirror's copy of the primary's view is refused (409 view_on_primary), and so is
// a view whose filters changed since its `updatedAt` was read (409 view_changed).
export async function updateView(datasetId: number, viewId: number, content: View['content'], updatedAt: string | null): Promise<View> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/views/${viewId}/content`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content, updated_at: updatedAt }),
    });
    await ensureOk(res, 'Failed to update view');
    return res.json();
}

export async function deleteView(id: number): Promise<void> {
    const res = await fetch(`${API_BASE}/views/${id}`, { method: 'DELETE' });
    await ensureOk(res, 'Failed to delete view');
}

export async function shareView(datasetId: number, viewId: number, isPublic: boolean, sharedWithUserIds: number[]): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/views/${viewId}/share`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_public: isPublic, shared_with_user_ids: sharedWithUserIds })
    });
    await ensureOk(res, 'Failed to update view sharing');
}

export async function createDataset(data: { name: string; description?: string }): Promise<Dataset> {
    const res = await fetch(`${API_BASE}/datasets`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(data),
    });
    await ensureOk(res, 'Failed to create dataset');
    return res.json();
}

/** What holds the locks a new dataset's creation needs (an index build, a database cleanup, a long transaction). */
export interface DatasetCreationBlocker {
    kind: 'index_build' | 'cleanup' | 'transaction';
    description: string;
    running_seconds: number;
    progress: number | null;
    dataset_id?: number;
    field?: string;
}

export interface DatasetCreation {
    ready: boolean;
    blockers: DatasetCreationBlocker[];
    message: string | null;
}

/** Whether a dataset can be created now (the create dialog asks while it is open). */
export async function getDatasetCreation(): Promise<DatasetCreation> {
    const res = await fetch(`${API_BASE}/datasets/creation`, { credentials: 'include' });
    await ensureOk(res, "Couldn't check whether a dataset can be created now");
    return res.json();
}

export async function getDatasets(): Promise<Dataset[]> {
    const res = await fetch(`${API_BASE}/datasets`);
    await ensureOk(res, 'Failed to fetch datasets');
    return res.json();
}

export async function getDataset(id: number): Promise<Dataset> {
    const res = await fetch(`${API_BASE}/datasets/${id}`);
    await ensureOk(res, 'Failed to fetch dataset');
    return res.json();
}

export async function updateDataset(id: number, data: Partial<Dataset>): Promise<Dataset> {
    const res = await fetch(`${API_BASE}/datasets/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(data)
    });
    await ensureOk(res, 'Failed to update dataset');
    return res.json();
}

export async function deleteDataset(id: number): Promise<{ job_id: string }> {
    const res = await fetch(`${API_BASE}/datasets/${id}`, {
        method: 'DELETE', credentials: 'include',
    });
    await ensureOk(res, 'Failed to delete dataset');
    return res.json();
}

export async function resumeDatasetDeletion(id: number): Promise<{ job_id: string }> {
    const res = await fetch(`${API_BASE}/datasets/${id}/deletion/resume`, {
        method: 'POST', credentials: 'include',
    });
    await ensureOk(res, 'Failed to resume deletion');
    return res.json();
}

// --- Who has access to a dataset (Dataset Settings → Access; manage) ---
export interface DatasetUserGrant {
    user_id: number;
    username: string;
    email: string | null;  // null for a manager who isn't an administrator
    role: string;  // a guest's level is at most view, whatever its share
    level: AccessLevel;
}

export interface DatasetGroupGrant {
    group_id: number;
    name: string;
    level: AccessLevel;
}

export interface DatasetAccess {
    is_global: boolean;
    everyone_level: 'view' | 'tag' | 'edit';
    grants: DatasetUserGrant[];
    group_grants: DatasetGroupGrant[];
}

export async function getDatasetAccess(id: number): Promise<DatasetAccess> {
    const res = await fetch(`${API_BASE}/datasets/${id}/access`, { credentials: 'include' });
    await ensureOk(res, 'Could not read who has access');
    return res.json();
}

// Whom a manager can share the dataset with: every active user's name and every group's.
export async function getAccessCandidates(id: number): Promise<{ users: { id: number; username: string }[]; groups: { id: number; name: string }[] }> {
    const res = await fetch(`${API_BASE}/datasets/${id}/access/candidates`, { credentials: 'include' });
    await ensureOk(res, 'Could not list users and groups');
    return res.json();
}

// Shares the dataset with a user (by id) or a group (by name) at `level`; sharing again changes the level.
export async function grantDatasetAccess(id: number, target: { user_id: number } | { group: string }, level: AccessLevel): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${id}/access`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ ...target, level }),
    });
    await ensureOk(res, 'Could not share the dataset');
}

export async function revokeDatasetAccess(id: number, target: { user_id: number } | { group_id: number }): Promise<void> {
    const path = 'user_id' in target ? `${target.user_id}` : `groups/${target.group_id}`;
    const res = await fetch(`${API_BASE}/datasets/${id}/access/${path}`, { method: 'DELETE', credentials: 'include' });
    await ensureOk(res, 'Could not remove the share');
}

// --- Groups (User Management; administrators) ---
export interface Group {
    id: number;
    name: string;
    members: { id: number; username: string }[];
    // The datasets it is shared with, by name, with its level in each (changed in each dataset's Access section); a
    // dataset being deleted is listed until its deletion finishes.
    datasets: { id: number; name: string; level: AccessLevel; deleting: boolean }[];
}

export async function getGroups(): Promise<Group[]> {
    const res = await fetch(`${API_BASE}/groups`, { credentials: 'include' });
    await ensureOk(res, 'Could not list groups');
    return res.json();
}

export async function createGroup(name: string): Promise<void> {
    const res = await fetch(`${API_BASE}/groups`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ name }),
    });
    await ensureOk(res, 'Could not create the group');
}

export async function renameGroup(id: number, name: string): Promise<void> {
    const res = await fetch(`${API_BASE}/groups/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ name }),
    });
    await ensureOk(res, 'Could not rename the group');
}

export async function deleteGroup(id: number): Promise<void> {
    const res = await fetch(`${API_BASE}/groups/${id}`, { method: 'DELETE', credentials: 'include' });
    await ensureOk(res, 'Could not delete the group');
}

// Settings → Assistant (administrators): whether the MCP server is on, who may use the assistant, whether new
// datasets start closed to it, and the administration tools' switch (docs/ASSISTANT.md). Every change answers the
// whole settings.
export interface AssistantSettings {
    mcp_enabled: boolean;
    roles: { admin: boolean; power_user: boolean; guest: boolean };
    // The groups whose members may use it.
    groups: { id: number; name: string }[];
    // Users with an answer of their own, which decides before their groups and role.
    users: { id: number; username: string; allowed: boolean }[];
    new_datasets_closed: boolean;
    // Whether a tool may read samples' own fields and file paths (get_samples' `fields`).
    sample_fields: boolean;
    // Whether an administrator's AI client may use the administration tools (status, jobs, backups, index advice).
    admin_tools: boolean;
}

export async function getAssistantSettings(): Promise<AssistantSettings> {
    const res = await fetch(`${API_BASE}/admin/assistant`, { credentials: 'include' });
    await ensureOk(res, 'Could not read the assistant settings');
    return res.json();
}

export async function updateAssistantSettings(
    changes: Partial<Pick<AssistantSettings, 'mcp_enabled' | 'new_datasets_closed' | 'sample_fields' | 'admin_tools'>> & { roles?: Partial<AssistantSettings['roles']> },
): Promise<AssistantSettings> {
    const res = await fetch(`${API_BASE}/admin/assistant`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(changes),
    });
    await ensureOk(res, 'Could not save the assistant settings');
    return res.json();
}

/** Let a group's members use the assistant (listed), or take that back. */
export async function setAssistantGroup(groupId: number, listed: boolean): Promise<AssistantSettings> {
    const res = await fetch(`${API_BASE}/admin/assistant/groups/${groupId}`, {
        method: listed ? 'PUT' : 'DELETE',
        credentials: 'include',
    });
    await ensureOk(res, 'Could not change the group');
    return res.json();
}

/** A user's own answer (true or false), or null to remove it: their groups and role decide again. */
export async function setAssistantUser(userId: number, allowed: boolean | null): Promise<AssistantSettings> {
    const res = await fetch(`${API_BASE}/admin/assistant/users/${userId}`, {
        method: allowed === null ? 'DELETE' : 'PUT',
        credentials: 'include',
        ...(allowed === null ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ allowed }) }),
    });
    await ensureOk(res, "Could not change the user's answer");
    return res.json();
}

/** The assistant's recent calls (administrators), newest first: `limit` from `offset`. */
export async function getAssistantCalls(limit: number, offset: number): Promise<AssistantCalls> {
    const res = await fetch(`${API_BASE}/admin/assistant/calls?limit=${limit}&offset=${offset}`, { credentials: 'include' });
    await ensureOk(res, "Could not read the assistant's recent calls");
    return res.json();
}

export async function setGroupMember(id: number, userId: number, member: boolean): Promise<void> {
    const res = await fetch(`${API_BASE}/groups/${id}/members/${userId}`, {
        method: member ? 'PUT' : 'DELETE',
        credentials: 'include',
    });
    await ensureOk(res, member ? 'Could not add the member' : 'Could not remove the member');
}

export async function getJob(jobId: string): Promise<JobRecord> {
    const res = await fetch(`${API_BASE}/jobs/${jobId}`, { credentials: 'include' });
    await ensureOk(res, 'Could not read job status');
    return res.json();
}

// --- Image metrics computed on the server (backend/image_metrics.py) ---

/** What a run would take: the samples of a run's kinds (images, objects, files of unknown kind), how many have the
 * eight numbers and lack them, how many are video or audio (never computed), and the unfinished run. */
export interface ImageMetricsOverview {
    samples: number;
    with_numbers: number;
    without_numbers: number;
    video_or_audio: number;
    run: { job_id: string; recompute: boolean } | null;
}

export type ImageMetricsCause = 'missing' | 'refused' | 'remote_path' | 'not_allowed' | 'size_guard' | 'undecodable';

/** A run's result, for its starter and administrators: each of its samples counted once. */
export interface ImageMetricsResult {
    computed: number;
    had_numbers: number;
    holds_something_else: number;
    not_an_image: number;
    too_large: number;
    // Samples that waited the longest a sample may wait for free memory (two minutes) and were then left for a later
    // run (contract 10.1).
    short_of_memory: number;
    // Samples that reached their time limit without their computing having used the time: the machine was busy, or the
    // file came slowly. The result of a run that ended before they were counted has neither it nor its list: none.
    short_of_time?: number;
    could_not_be_read: Record<ImageMetricsCause, number>;
    gone: number;
    video_or_audio: number;
    // `bytes` is null on a too-large or short-of-time entry whose object's length storage never gave; `needed` and
    // `free` (bytes) are on a short-of-memory entry.
    named: Partial<Record<'holds_something_else' | 'not_an_image' | 'too_large' | 'short_of_memory' | 'short_of_time'
        | 'could_not_be_read',
        { id: number; filepath: string; keys?: string[]; pixels?: number; bytes?: number | null;
          reason?: 'memory' | 'time'; needed?: number; free?: number; cause?: ImageMetricsCause }[]>>;
    ranges: 'ready' | 'next_pass';
}

export async function getImageMetrics(datasetId: number): Promise<ImageMetricsOverview> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/image-metrics`, { credentials: 'include' });
    await ensureOk(res, 'Could not read the image metrics counts');
    return res.json();
}

/** Starts a run (needs edit), or joins the unfinished one asked with the same option; answers with its job id at once
 * (the Jobs indicator hears of it). */
export async function startImageMetrics(datasetId: number, recompute: boolean): Promise<string> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/image-metrics?wait=false`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ recompute }),
    });
    await ensureOk(res, 'Could not start computing image metrics');
    const { job_id: jobId } = await res.json();
    notifyJobSubmitted(datasetId, jobId);
    return jobId;
}

export interface EmbeddingsResponse {
    /** The points as columns (lib/scatter-points.ts), read off the binary answer. */
    points?: ScatterPoints;
    /** The points of a JSON answer (a patch map, an older server), one object each: the panel makes columns of them. */
    rows?: ScatterRow[];
    total: number;
    sampled: boolean;
    /** Coverage ranks predate a re-projection (coords are current; sampling is approximate until a re-rank). */
    rank_stale?: boolean;
    /** The map's current model when it has scheduled re-fits (Jobs → Schedules); null otherwise. */
    map_state?: { model_id: string; refitted_at: string } | null;
    /** The map's current layout id; it changes each time the map is laid out again. Null: not laid out again since
     *  the upgrade that added layout ids (the layout a lasso saved without one was drawn on). */
    layout_id?: string | null;
    /** The map's 3D layout, a second layout of the same points, when it has one: its id changes when it is made
     *  again. Null: the map has no 3D layout (or the server is older than 3D layouts). */
    layout3_id?: string | null;
    /** The map's 2D places are a view of its 3D layout. */
    flat?: boolean;
}

/** Reads the scatter's columnar binary answer (backend/routers/embeddings.py, _embeddings_binary_response) into the
 * points' columns: a 4-byte LE header length, a JSON header, then int32 ids, float32 x and float32 y, each kept as a
 * typed array looking straight at the answer's bytes. No object is made for a point, and no JSON.parse of a multi-MB
 * array happens.
 * When the request named one include field (the map's colour-by) a fourth column follows. Either a uint32 index for
 * each point into the header's `value.values`, which lists every different value once, exactly as the JSON answer
 * gives it under `value.key`. Or, for a field asked as numbers and with nothing but numbers (`value.numbers`), one
 * float64 for each point: its number, or NaN where it has none.
 * When the request asked for 3D places, three float32 columns come after y and before any value column: each point's
 * place in the map's 3D layout, NaN in all three where it has none. The header's `fields` names the columns.
 * A patch map has one column more, before any value column: a uint32 `tile` for each point, its index in the header's
 * `tiles` (the tile fields' names). */
export function parseEmbeddingsBinary(buf: ArrayBuffer): EmbeddingsResponse {
    const headerLen = new DataView(buf).getUint32(0, true);
    const header = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 4, headerLen)));
    const count: number = header.count;
    const at = 4 + headerLen;
    const points: ScatterPoints = {
        count,
        ids: new Int32Array(buf, at, count),
        xs: new Float32Array(buf, at + count * 4, count),
        ys: new Float32Array(buf, at + count * 8, count),
    };
    let valueAt = at + count * 12;
    if (Array.isArray(header.fields) && header.fields.includes('x3')) {
        points.places3 = {
            xs: new Float32Array(buf, at + count * 12, count),
            ys: new Float32Array(buf, at + count * 16, count),
            zs: new Float32Array(buf, at + count * 20, count),
        };
        valueAt = at + count * 24;
    }
    if (Array.isArray(header.fields) && header.fields.includes('tile')) {
        const tiles: string[] = header.tiles;
        points.fieldNames = Array.from(new Uint32Array(buf, valueAt, count), tile => tiles[tile]);
        valueAt += count * 4;
    }
    if (header.value?.numbers) {
        // Copied out: after 4-byte columns this one starts off an 8-byte boundary when the count is odd, where no
        // Float64Array can look.
        points.value = { key: header.value.key, numbers: new Float64Array(buf.slice(valueAt, valueAt + count * 8)) };
    } else if (header.value) {
        points.value = { key: header.value.key, codes: new Uint32Array(buf, valueAt, count), values: header.value.values };
    }
    return {
        points,
        total: header.total,
        sampled: header.sampled,
        rank_stale: header.rank_stale === true,
        map_state: header.map_state ?? null,
        layout_id: header.layout_id ?? null,
        layout3_id: header.layout3_id ?? null,
        flat: header.flat === true,
    };
}

export async function getEmbeddings(
    datasetId: number,
    field: string = "clip",
    filters?: ComplexFilter,
    includeFields?: string[],
    samplePct: number = 30,
    /** The one include field is a number field: its values may come as numbers (the binary answer's number column). */
    valueNumbers: boolean = false,
    /** Also each point's place in the map's 3D layout (the panel's 3D view). */
    include3d: boolean = false,
    /** The field is a patch scale: its tile column is asked for, without which its answer is JSON. */
    tileColumn: boolean = false,
): Promise<EmbeddingsResponse> {
    // The points come back as binary, with one include field (the colour-by) as one more column. More fields stay
    // JSON; a patch map is answered in binary only when the tile column is asked for, and an older server answers JSON
    // for it and for any include field, so branch on the actual response content-type.
    const wantBin = !includeFields || includeFields.length <= 1;
    const url = `${API_BASE}/datasets/${datasetId}/embeddings/query${wantBin ? `?format=bin${tileColumn ? '&tile_column=true' : ''}` : ''}`;
    const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            field,
            filters,
            include_fields: includeFields,
            sample_pct: samplePct,
            value_numbers: valueNumbers || undefined,
            include_3d: include3d || undefined,
        })
    });
    await ensureOk(res, 'Failed to fetch embeddings');
    if ((res.headers.get('content-type') || '').includes('application/octet-stream')) {
        return parseEmbeddingsBinary(await res.arrayBuffer());
    }
    const data = await res.json();
    if (Array.isArray(data)) return { rows: data, total: data.length, sampled: false };
    const { points: rows, ...rest } = data;
    return { ...rest, rows };
}

// The lookups and the region selection below are asked outside the query library only: asked again after a network
// error (readAgain); `again` carries the caller's "still wanted" check.
export async function lookupEmbeddingCoordinates(
    datasetId: number,
    field: string,
    sampleIds: number[],
    includeFields?: string[],
    again?: AskAgain,
    /** Also each sample's place in the map's 3D layout (x3, y3, z3: null where it has none). */
    include3d: boolean = false,
): Promise<{ points: Array<{ sample_id: number; x: number; y: number; [key: string]: unknown }> }> {
    const res = await readAgain('embeddings-lookup', `${API_BASE}/datasets/${datasetId}/embeddings/lookup`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ field, sample_ids: sampleIds, include_fields: includeFields || undefined, include_3d: include3d || undefined }),
    }, again);
    await ensureOk(res, 'Failed to lookup coordinates');
    return res.json();
}

export async function lookupPatchCoordinates(
    datasetId: number,
    patches: Array<{ sample_id: number; field_name: string }>,
    again?: AskAgain,
    /** Also each tile's place in the scale's 3D layout (x3, y3, z3: null where it has none). */
    include3d: boolean = false,
): Promise<{ points: Array<{ sample_id: number; x: number; y: number; field_name: string; patch_position?: string }> }> {
    const res = await readAgain('embeddings-lookup-patches', `${API_BASE}/datasets/${datasetId}/embeddings/lookup-patches`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ patches, include_3d: include3d || undefined }),
    }, again);
    await ensureOk(res, 'Failed to lookup patch coordinates');
    return res.json();
}

export async function selectEmbeddingRegion(
    datasetId: number,
    field: string,
    /** An outline on the 2D map, or the cuts of the lassos drawn on the 3D view. */
    area: { polygon: [number, number][] } | { cuts: RegionCut[] },
    filters?: ComplexFilter,
    again?: AskAgain,
): Promise<{ token: string | null; total: number; patches?: Array<{ sample_id: number; field_name: string }> }> {
    const res = await readAgain('embeddings-select-region', `${API_BASE}/datasets/${datasetId}/embeddings/select-region`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ field, filters, ...area }),
    }, again);
    await ensureOk(res, 'Failed to select region');
    return res.json();
}

// Materialize the samples matching `filters` into a server-side selection token, so a large
// Select-All can be applied/tagged via the indexed in_selection filter without a giant id
// array in the browser or on the wire. Returns { token, count }.
export async function createSelectionToken(
    datasetId: number,
    filters?: ComplexFilter,
): Promise<{ token: string; count: number }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/selection_token`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ filters }),
    });
    await ensureOk(res, 'Failed to create selection');
    return res.json();
}

// The map's view asks this inside the query library; `again`: a call made outside it, the fit to the selected samples
// (readAgain).
export async function getMapPoints(
    datasetId: number,
    filters?: ComplexFilter,
    opts?: { zoom?: number; bbox?: [number, number, number, number]; points?: boolean },
    again?: AskAgain,
) {
    const res = await readMaybeAgain('map-points', again, `${API_BASE}/datasets/${datasetId}/map_points`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filters, zoom: opts?.zoom, bbox: opts?.bbox, points: opts?.points }),
    });
    await ensureOk(res, 'Failed to fetch map points');
    // { mode: 'hybrid'|'points', items, capped }. The server needs the zoom, or points: true.
    return res.json();
}

// --- Filter query language (docs/FILTER_QUERY.md) ---

/** A query the dataset can't take: where, why, and what may have been meant. */
export class FilterQueryProblem extends Error {
    line: number;
    column: number;
    suggestions: string[];
    constructor(detail: { message: string; line: number; column: number; suggestions?: string[] }) {
        super(detail.message);
        this.name = 'FilterQueryProblem';
        this.line = detail.line;
        this.column = detail.column;
        this.suggestions = detail.suggestions ?? [];
    }
}

export interface ParsedFilterQuery {
    filters: ComplexFilter[];  // one per top-level AND part
    parts: (string | null)[];  // each written back as text
    reuse: (number | null)[];  // the index in `current` of an equal filter, to keep its chip
}

/** Text to filters, checked against the dataset's fields. Throws FilterQueryProblem for a mistake. `again`: a call made
 * outside the query library and retryDropped (readAgain). */
export async function parseFilterQuery(
    datasetId: number, query: string, current: ComplexFilter[], again?: AskAgain,
): Promise<ParsedFilterQuery> {
    const res = await readMaybeAgain('filter-query-parse', again, `${API_BASE}/datasets/${datasetId}/filter_query/parse`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query, current }),
    });
    if (res.status === 400) {
        const body = await res.clone().json().catch(() => null);
        const problem = body?.detail?.errors?.[0];
        if (problem && typeof problem.message === 'string') throw new FilterQueryProblem(problem);
    }
    await ensureOk(res, 'Failed to read the query');
    return res.json();
}

/** Each filter as text, or null where the language can't express it (concepts, regions, selections). Asked outside the
 * query library only: asked again after a network error (readAgain). */
export async function formatFilterQuery(datasetId: number, filters: ComplexFilter[]): Promise<{ parts: (string | null)[] }> {
    const res = await readAgain('filter-query-format', `${API_BASE}/datasets/${datasetId}/filter_query/format`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filters }),
    });
    await ensureOk(res, 'Failed to write the filters as a query');
    return res.json();
}

// True data extent for the current filters, used by "Zoom to Data". When the located samples fit in half the globe
// across the antimeridian, the box crosses it and `w` is greater than `e` (lib/map-bounds.ts extentCorners).
// Asked outside the query library only: asked again after a network error (readAgain); `again` carries the
// fit's "still wanted" check.
export async function getMapExtent(
    datasetId: number,
    filters?: ComplexFilter,
    again?: AskAgain,
): Promise<{ w?: number; s?: number; e?: number; n?: number; count: number }> {
    const res = await readAgain('map-extent', `${API_BASE}/datasets/${datasetId}/map_extent`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filters }),
    }, again);
    await ensureOk(res, 'Failed to fetch map extent');
    return res.json();
}

// --- Named regions (docs/REGIONS.md): countries, states or provinces, and groups of states ---

export interface Region {
    key: string;
    kind: 'country' | 'state' | 'group';
    name: string;
    country_key: string;
    country_name: string;
    set: string;
    version: string;
    // [west, south, east, north]; west is greater than east across the antimeridian.
    bbox: [number, number, number, number];
    // With `outline`: the region simplified to at most 5,000 vertices, for drawing on a map.
    outline?: MultiPolygon;
}

// A key the server has no region for is a 404 whose message is the filter's refusal (with close keys).
export async function getRegion(key: string, outline = false): Promise<Region> {
    const res = await fetch(`${API_BASE}/regions/${encodeURIComponent(key)}${outline ? '?outline=true' : ''}`, { credentials: 'include' });
    await ensureOk(res, `Could not read the region ${key}`);
    return res.json();
}

// A boundary set this server can load, and what is loaded of it (null until it is).
export interface RegionSet {
    name: string;
    title?: string;
    version?: string;
    url?: string;
    licence?: string;
    loaded: {
        version: string;
        verified: boolean;
        loaded_from: string;  // 'bundled' (the file that came with this release), 'download' or 'file'
        loaded_at: string;
        loaded_by: { id: number; username: string } | null;  // null: loaded by the server itself, or from a file on it
        counts: { country: number; state: number; group: number };
        removed_keys: string[];  // the keys the last load took away
    } | null;
    // The region load queued or running for the set, whoever started it; null when there is none.
    load_job?: { job_id: string; state: string } | null;
}

export async function getRegionSets(): Promise<RegionSet[]> {
    const res = await fetch(`${API_BASE}/admin/regions`, { credentials: 'include' });
    await ensureOk(res, 'Could not read the region boundaries');
    return (await res.json()).sets;
}

/** Queues the load of a boundary set (from the file that came with this release, else downloaded), or returns the region load already queued or running (`started: false`). */
export async function loadRegionSet(set: string): Promise<{ job_id: string; state: string; started: boolean }> {
    const res = await fetch(`${API_BASE}/admin/regions/load`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ set }),
    });
    await ensureOk(res, 'Could not start loading the boundaries');
    return res.json();
}

export async function getEmbeddingFields(datasetId: number): Promise<string[]> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/embeddings/fields`);
    await ensureOk(res, 'Failed to fetch embedding fields');
    return res.json();
}

// Derived-artifact coverage: how many samples have each embedding/hash field + a location.
// Used by the Concepts panel to know how many embedded samples a concept hasn't scored yet.
export interface DatasetCoverage {
    total_samples: number;
    total_objects?: number;  // object rows among total_samples (patch view)
    embeddings: Array<{ field: string; present: number; missing: number }>;
    hashes: Array<{ field: string; present: number; missing: number }>;
    location: { present: number; missing: number };
}
export async function getDatasetCoverage(datasetId: number): Promise<DatasetCoverage> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/coverage`);
    await ensureOk(res, 'Failed to fetch dataset coverage');
    return res.json();
}

// Object samples with no image (backend/unlinked_objects.py), by kind. The finder links first those whose image is
// there (for a user who may edit the dataset), so they are never counted here.
export const UNLINKED_KINDS = ['image_gone', 'other_dataset', 'object', 'not_a_sample_id', 'no_parent_id'] as const;
export type UnlinkedKind = typeof UNLINKED_KINDS[number];
export const UNLINKED_KIND_LABELS: Record<UnlinkedKind, string> = {
    image_gone: 'whose image is gone',
    other_dataset: 'naming a sample of another dataset',
    object: 'naming another object',
    not_a_sample_id: 'with a parent_id that is not a sample id',
    no_parent_id: 'with no parent_id',
};
export interface UnlinkedObjects {
    total: number;
    kinds: Record<UnlinkedKind, number>;
    linkable: number;
    linked: number;
    mirror: boolean;
    filter: ComplexFilter;
}
export async function findUnlinkedObjects(datasetId: number): Promise<UnlinkedObjects> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/objects/unlinked`, { method: 'POST', credentials: 'include' });
    await ensureOk(res, 'Failed to find the objects with no image');
    return res.json();
}
// Delete the objects with no image of these kinds, as a bulk delete job (admin). No job when there are none.
export async function deleteUnlinkedObjects(
    datasetId: number, kinds: UnlinkedKind[],
): Promise<{ job_id?: string; expected: number; deleted_count?: number }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/objects/unlinked/delete`, {
        method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kinds }),
    });
    await ensureOk(res, 'Could not delete the objects with no image');
    return res.json();
}
// A view of the objects with no image: the stage the "N objects have no image" warning opens. Its operator has no
// form in the builder or the query text, so the chip is read-only (filter-query.ts isReadOnlyStage).
export function unlinkedObjectsStage(filter: ComplexFilter): ViewStage {
    return { type: 'filter', description: 'Objects with no image', filter, metadata: { unlinked: true } };
}

// Filter names of the derived fields /coverage reports: embeddings and hashes are rows in their
// own tables, not metadata keys, so they are `embeddings.<field>` / `hashes.<field>`; plus `location`.
// They take exists / not_exists like any field.
export function derivedFieldNames(coverage: DatasetCoverage): string[] {
    return [
        ...coverage.embeddings.map(e => `embeddings.${e.field}`),
        ...coverage.hashes.map(h => `hashes.${h.field}`),
        'location',
    ];
}

// The grid's coverage warning as one ordinary filter: `<field> not_exists` per gap, OR'ed, i.e. every
// sample behind the warning (the backend uses the predicate /coverage counts, so the counts match).
export function missingFieldsStage(fields: string[]): ViewStage {
    const rules: ComplexFilter[] = fields.map(field => ({ field, operator: 'not_exists', value: null }));
    return {
        type: 'filter',
        // = describeFilter() of this filter, so the label regenerates when the stage is edited.
        description: fields.map(field => `${field}: no value`).join(' or '),
        filter: rules.length === 1 ? rules[0] : { logic: 'OR', filters: rules },
    };
}

// A histogram request. POST with the filter in the body: a saved selection of a few thousand sample ids
// makes a filter too large for a URL, and the server answers 400 past its 64 KB request line.
function histogramRequest(field: string, filters?: ComplexFilter, bins?: number, asNumber?: boolean): RequestInit {
    return {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            field,
            ...(filters ? { filters } : {}),
            ...(bins ? { bins } : {}),
            ...(asNumber ? { as_number: true } : {}),
        }),
    };
}

// The exact histogram. `asNumber` bins a field declared as text numerically (declared text is
// grouped by value by default).
export async function getHistogram(datasetId: number, field: string, filters?: ComplexFilter, bins?: number, asNumber?: boolean): Promise<HistogramResponse> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/histogram`, histogramRequest(field, filters, bins, asNumber));
    await ensureOk(res, 'Failed to fetch histogram');
    return res.json();
}

// An APPROXIMATE histogram of a random sample, for broad sets only. Display-only: never filter
// or select from it. Buckets come back only when `preview.status` is 'ok'.
export async function getHistogramPreview(datasetId: number, field: string, filters?: ComplexFilter, bins?: number, asNumber?: boolean): Promise<HistogramResponse> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/histogram/preview`, histogramRequest(field, filters, bins, asNumber));
    await ensureOk(res, 'Failed to fetch histogram preview');
    return res.json();
}

/** Lays the field's map out on the server: with no `dims` what the dataset's layouts setting says, with 2 its 2D
 * layout, with 3 its 3D layout. The server refuses a map too large for it (413) and names the SDK call that does it.
 * `warning`: the fit is stored, but something the server says in it was left undone. */
export async function reduceEmbeddings(datasetId: number, field: string = "clip", dims?: 2 | 3): Promise<{ warning?: string }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/embeddings/reduce`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ field_name: field, dims }),
    });
    await ensureOk(res, 'Failed to reduce embeddings');
    return res.json();
}

export async function getSampleStats(datasetId: number, sampleIds?: number[]): Promise<Record<string, unknown>> {
    let url = `${API_BASE}/datasets/${datasetId}/stats`;
    if (sampleIds && sampleIds.length > 0) {
        url += `?sample_ids=${sampleIds.join(',')}`;
    }
    const res = await fetch(url);
    await ensureOk(res, 'Failed to fetch sample stats');
    return res.json();
}

// A fields answer, with the fields digest it came with (X-Fields-Digest; null from a server without it) and the
// statistics marker (X-Stats-Marker; null while no statistics run had finished, or from a server without it), which
// the page compares with its jobs poll's.
export interface DatasetSchemaAnswer {
    fields: SchemaField[];
    digest: string | null;
    statsMarker: string | null;
}

export async function getDatasetSchema(
    id: number, filters?: ComplexFilter, lightningMode: boolean = true, signal?: AbortSignal,
): Promise<DatasetSchemaAnswer> {
    // Use fast field-stats endpoint
    // For PROMOTED fields: backend computes filtered min/max based on current filters
    // For NON-PROMOTED fields: backend returns cached global min/max
    // Use POST to handle large filter payloads
    const res = await fetch(`${API_BASE}/datasets/${id}/field-stats`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filters, lightning_mode: lightningMode }),
        // A superseded sidebar request is aborted, so the server stops its work too.
        signal,
    });

    await ensureOk(res, 'Failed to fetch schema');
    // The lightning sidebar request's breadth decision, which the same filter's facet request reuses
    // instead of probing again.
    const breadth = res.headers.get('X-Filter-Breadth');
    if (breadth === 'broad' || breadth === 'selective') rememberBreadth(facetKey(id, filters), breadth);
    else if (lightningMode) knownBreadth.delete(facetKey(id, filters));  // undecided now: forget a stale answer
    return { fields: await res.json(), digest: res.headers.get('X-Fields-Digest'), statsMarker: res.headers.get('X-Stats-Marker') };
}

const facetKey = (id: number, filters: ComplexFilter | undefined) => JSON.stringify([id, filters ?? null]);
const knownBreadth = new Map<string, 'broad' | 'selective'>();
function rememberBreadth(key: string, breadth: 'broad' | 'selective') {
    knownBreadth.delete(key);
    knownBreadth.set(key, breadth);
    if (knownBreadth.size > 100) knownBreadth.delete(knownBreadth.keys().next().value as string);  // only recent filters matter
}

// One field's filtered facet. Requests started together (every expanded sidebar field after a filter
// change or a reload) share one POST, so the backend runs its selectivity probe and stats read once
// for all of them (none at all when the sidebar request's breadth is known). The answer streams one
// line per field as it completes, so each field shows as soon as its own query is done. A line with
// an `error` fails that field alone. A field whose signal aborts stops waiting at once; the shared
// request is aborted once every field in it has.
interface FacetWaiter {
    field: string;
    signal?: AbortSignal;
    resolve: (fields: SchemaField[]) => void;
    reject: (error: unknown) => void;
    done: boolean;
}
const facetBatches = new Map<string, FacetWaiter[]>();

export function getFieldFacet(id: number, filters: ComplexFilter | undefined, field: string, signal?: AbortSignal): Promise<SchemaField[]> {
    return new Promise((resolve, reject) => {
        const key = JSON.stringify([id, filters ?? null]);
        let waiters = facetBatches.get(key);
        if (!waiters) {
            const batch: FacetWaiter[] = [];
            waiters = batch;
            facetBatches.set(key, batch);
            setTimeout(() => {
                facetBatches.delete(key);
                void sendFacetBatch(id, filters, batch);
            }, 0);
        }
        waiters.push({ field, signal, resolve, reject, done: false });
    });
}

// How long the batcher gathers streamed lines before settling their fields together: about one frame,
// so a burst of lines costs one render rather than one each.
const FACET_LINES_FRAME_MS = 16;

async function sendFacetBatch(id: number, filters: ComplexFilter | undefined, waiters: FacetWaiter[]) {
    const controller = new AbortController();
    const settle = (waiter: FacetWaiter, outcome: () => void) => {
        if (waiter.done) return;
        waiter.done = true;
        outcome();
    };
    let gathered: Array<() => void> = [];
    let frame: ReturnType<typeof setTimeout> | undefined;
    const flush = () => {
        if (frame !== undefined) clearTimeout(frame);
        frame = undefined;
        const answers = gathered;
        gathered = [];
        answers.forEach(answer => answer());
    };
    const answer = (field: string, outcome: (waiter: FacetWaiter) => void) => {
        gathered.push(() => {
            for (const waiter of waiters) if (waiter.field === field) settle(waiter, () => outcome(waiter));
        });
        frame ??= setTimeout(flush, FACET_LINES_FRAME_MS);
    };
    const listeners = waiters.map(waiter => {
        const onAbort = () => {
            settle(waiter, () => waiter.reject(waiter.signal?.reason ?? new DOMException('Aborted', 'AbortError')));
            if (waiters.every(w => w.done)) controller.abort();
        };
        if (waiter.signal?.aborted) onAbort();
        else waiter.signal?.addEventListener('abort', onAbort);
        return onAbort;
    });
    try {
        if (waiters.every(w => w.done)) return;  // every field was dropped before the request went out
        const fields = Array.from(new Set(waiters.filter(w => !w.done).map(w => w.field)));
        const res = await fetch(`${API_BASE}/datasets/${id}/field-stats`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filters, lightning_mode: true, fields, stream: true, breadth: knownBreadth.get(facetKey(id, filters)) }),
            signal: controller.signal,
        });
        await ensureOk(res, 'Failed to fetch field values');
        let complete = false;
        await readLines(
            res,
            (entry: SchemaField & { error?: string; done?: boolean; refusal?: { status: number; detail: string; code?: string } }) => {
                if (entry.done) complete = true;
                // Refused after the stream began (a concept being rescored): the same ApiError a 409 answer gives,
                // so the query retries.
                else if (entry.refusal) {
                    const refusal = entry.refusal;
                    answer(entry.name, waiter => waiter.reject(new ApiError(refusal.status, refusal.detail, refusal)));
                }
                else answer(entry.name, waiter => (entry.error ? waiter.reject(new Error(entry.error)) : waiter.resolve([entry])));
            },
            // A line that is not JSON fails the field it names, not the fields after it.
            line => {
                const name = fieldOfLine(line);
                if (name !== undefined) answer(name, waiter => waiter.reject(new Error("Could not read this field's filtered values")));
            },
        );
        flush();
        // Only a complete answer ends with its `done` line; anything else failed on the way.
        if (!complete) throw new Error('The filtered values stopped before they were complete');
        // A field a complete answer did not name (no longer in the dataset) keeps its sidebar values.
        for (const waiter of waiters) settle(waiter, () => waiter.resolve([]));
    } catch (error) {
        flush();  // what did arrive still counts
        for (const waiter of waiters) settle(waiter, () => waiter.reject(error));
        controller.abort();  // nobody waits for the rest: the server stops computing it
    } finally {
        waiters.forEach((waiter, index) => waiter.signal?.removeEventListener('abort', listeners[index]));
    }
}

// The field a line names, read from its start (`{"name": "...", ...}`), when the line is not JSON.
function fieldOfLine(line: string): string | undefined {
    const match = /^\s*\{\s*"name"\s*:\s*("(?:[^"\\]|\\.)*")/.exec(line);
    try {
        return match ? JSON.parse(match[1]) : undefined;
    } catch {
        return undefined;
    }
}

// Calls `onLine` with each JSON line of a streamed (NDJSON) response as soon as the line is complete,
// and `onBadLine` with a line that is not JSON.
async function readLines<T>(res: Response, onLine: (value: T) => void, onBadLine: (line: string) => void): Promise<void> {
    const take = (line: string) => {
        if (!line.trim()) return;
        let value: T;
        try {
            value = JSON.parse(line);
        } catch {
            onBadLine(line);
            return;
        }
        onLine(value);
    };
    if (!res.body) {
        for (const line of (await res.text()).split('\n')) take(line);
        return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let pending = '';
    for (;;) {
        const { done, value } = await reader.read();
        pending += done ? decoder.decode() : decoder.decode(value, { stream: true });
        let end = pending.indexOf('\n');
        while (end >= 0) {
            const line = pending.slice(0, end);
            pending = pending.slice(end + 1);
            take(line);
            end = pending.indexOf('\n');
        }
        if (done) break;
    }
    take(pending);
}

// Save per-field overlay display config (heatmap colormap / range / opacity). Empty
// object clears it (rendering falls back to the heatmap's metadata defaults).
export async function saveOverlayConfig(
    datasetId: number,
    field: string,
    cfg: { colormap?: string; range?: [number, number]; opacity?: number },
): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${encodeURIComponent(field)}/overlay_config`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cfg),
    });
    await ensureOk(res, 'Failed to save overlay config');
}

// The index builds in a server job; this resolves when it is ready (or rejects if it failed).
export async function promoteField(
    datasetId: number, fieldName: string, onWaiting?: (waitingFor: string | null, kind: string | null) => void,
): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${fieldName}/promote`, {
        method: 'POST',
        credentials: 'include',
    });
    await jobResult<{ message: string }>(res, datasetId, 'Failed to promote field', onWaiting);
}

// `exhaustive: false` = the server's bounded value scan hit its time budget and `values` is
// only the cached preview — an empty list then means "could not search", NOT "no such value".
export type AutocompleteResult = { values: Array<{ value: string; count: number | null }>; exhaustive: boolean };

export async function autocompleteField(datasetId: number, fieldName: string, query: string, filters?: ComplexFilter, limit: number = 100, signal?: AbortSignal): Promise<AutocompleteResult> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${fieldName}/autocomplete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ q: query, limit, filters }),
        signal,
    });
    await ensureOk(res, 'Failed to search field values');
    return res.json();
}

// --- Hashes (exact duplicates) ---

// Hash fields available on a dataset (e.g. 'phash_8'), with row counts.
export async function getHashFields(datasetId: number): Promise<Array<{ field_name: string; count: number }>> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/hashes/fields`);
    await ensureOk(res, 'Failed to fetch hash fields');
    return res.json();
}

// How many samples the "collapse duplicates" toggle hides for a hash_config
// (a hash field_name, or '_all'). 0 if not yet built.
// Rebuild the collapse-duplicates set for one config from the current hashes. Without it the set
// only refreshed when the hourly stats job ran — which nothing schedules on a dev box — so new
// duplicates stayed visible and "N hidden" was silently out of date.
export async function refreshDuplicates(datasetId: number, config: string): Promise<{ config: string; hidden: number }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/hashes/refresh-duplicates?config=${encodeURIComponent(config)}`, {
        method: 'POST',
        credentials: 'include',
    });
    return jobResult(res, datasetId, 'Failed to rebuild the duplicate set');
}

export async function getDuplicateCount(datasetId: number, config: string): Promise<{ config: string; hidden: number }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/hashes/duplicate-count?config=${encodeURIComponent(config)}`);
    await ensureOk(res, 'Failed to fetch duplicate count');
    return res.json();
}

// Embedding "concepts": a saved linear direction w → a calibrated [0,1]
// score per sample. Exclude/keep via the concept_select/concept_exclude filter operators.
export interface Concept {
    id: number;
    name: string;
    embedding_field: string;
    kind: string;
    bias: number;
    threshold: number;
    scored_count: number;
    auto_rescore: boolean; // hourly job auto-scores newly-streamed samples for this concept
    matched?: number;
    score_min?: number; // actual score range — the UI ranges the threshold slider to [min,max]
    score_max?: number;
    spec?: Record<string, unknown>;
    created_at?: string;
    updated_at?: string;
    // false between a definition change and the end of its scoring job: filters refuse the concept.
    scores_ready?: boolean;
    // The explicit scoring job that owns the concept, if any (listing only).
    score_job?: { id: string; state: JobRecord['state'] } | null;
}

// `again`: a call made outside the query library and retryDropped (readAgain).
export async function listConcepts(datasetId: number, again?: AskAgain): Promise<Concept[]> {
    const res = await readMaybeAgain('concepts', again, `${API_BASE}/datasets/${datasetId}/concepts`);
    await ensureOk(res, 'Failed to list concepts');
    return res.json();
}

// Create a concept from sample ids. kind='seed' averages their embeddings; kind='probe' fits
// a logistic boundary (positives = seed_ids, negatives = neg_ids or a random background).
export async function createConcept(
    datasetId: number,
    body: { name: string; seed_ids?: number[]; prompt?: string; kind?: string; neg_ids?: number[]; embedding_field?: string; threshold?: number },
): Promise<Concept> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/concepts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: 'seed', ...body }),
    });
    return jobResult(res, datasetId, 'Failed to create concept');
}

// Count of samples passing `score <op> threshold` — index-fast, for live slider tuning.
export async function conceptPreview(
    datasetId: number,
    conceptId: number,
    op: string,
    threshold: number,
): Promise<{ concept_id: number; op: string; threshold: number; matched: number; total: number }> {
    const res = await fetch(
        `${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/preview?op=${encodeURIComponent(op)}&threshold=${threshold}`,
    );
    await ensureOk(res, 'Failed to preview concept');
    return res.json();
}

// Samples straddling the cut (closest to the threshold on both sides), with score + which side
// — so the preview shifts as the slider moves and you can correct either way.
export interface BoundarySample {
    sample_id: number;
    score: number;
    cut: boolean; // true = currently in the excluded set
}
export async function conceptBoundary(
    datasetId: number,
    conceptId: number,
    op: string,
    threshold: number,
    limit = 8,
): Promise<BoundarySample[]> {
    const res = await fetch(
        `${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/boundary?op=${encodeURIComponent(op)}&threshold=${threshold}&limit=${limit}`,
    );
    await ensureOk(res, 'Failed to fetch concept boundary');
    return res.json();
}

// Threshold of the score ~n samples past the current cut (server-computed via an indexed
// offset) — for stepping the slider by a fixed NUMBER of samples instead of a fixed value.
export async function conceptStep(
    datasetId: number,
    conceptId: number,
    threshold: number,
    direction: 'up' | 'down',
    n = 8,
): Promise<{ threshold: number }> {
    // Asked outside the query library only (a button): asked again after a network error (readAgain).
    const res = await readAgain(
        'concept-step',
        `${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/step?threshold=${threshold}&direction=${direction}&n=${n}`,
    );
    await ensureOk(res, 'Failed to step threshold');
    return res.json();
}

// Active-learning refine: keep_ids → negatives ("don't exclude"), exclude_ids → positives
// ("exclude / more like this"). Refits the concept (becomes a probe) and rescores.
export async function refineConcept(
    datasetId: number,
    conceptId: number,
    body: { keep_ids?: number[]; exclude_ids?: number[]; threshold?: number; self_train?: boolean },
): Promise<Concept> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/refine`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    return jobResult(res, datasetId, 'Failed to refine concept');
}

// Overwrite-in-place: retune the saved threshold (no rescore) or rebuild w from new seeds.
export async function rebuildConcept(
    datasetId: number,
    conceptId: number,
    body: { seed_ids?: number[]; threshold?: number },
): Promise<Concept> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/rebuild`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    return jobResult(res, datasetId, 'Failed to rebuild concept');
}

// Re-score new (unscored) samples; full=true rebuilds all scores.
export async function rescoreConcept(
    datasetId: number,
    conceptId: number,
    full = false,
): Promise<{ concept_id: number; scored: number }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/rescore?full=${full}`, {
        method: 'POST',
    });
    return jobResult(res, datasetId, 'Failed to rescore concept');
}

// Continue a stopped concept scoring job from its checkpoint (an administrator or its submitter).
export async function resumeConceptJob<T = unknown>(datasetId: number, jobId: string): Promise<T> {
    const response = await fetch(`${API_BASE}/jobs/${jobId}/resume`, { method: 'POST', credentials: 'include' });
    await ensureOk(response, 'Could not resume scoring');
    notifyJobSubmitted(datasetId, jobId);
    return waitForJob<T>(jobId, 'Scoring failed');
}

// Toggle whether the hourly maintenance job auto-scores newly-streamed samples for this
// concept (keeps a saved concept-exclude/select current as data streams in).
export async function setConceptAutoRescore(
    datasetId: number,
    conceptId: number,
    enabled: boolean,
): Promise<{ id: number; auto_rescore: boolean }> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/concepts/${conceptId}/auto-rescore`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
    });
    await ensureOk(res, 'Failed to update auto-rescore');
    return res.json();
}

export async function deleteConcept(datasetId: number, conceptId: number): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/concepts/${conceptId}`, { method: 'DELETE' });
    await ensureOk(res, 'Failed to delete concept');
}

// Exact duplicates of a single sample. fieldName: a specific hash field,
// '_any' (match on >=1 of the sample's hash fields), or '_all' (every field).
// Asked outside the query library only: asked again after a network error (readAgain).
export async function sampleDuplicates(datasetId: number, sampleId: number, fieldName: string = '_any'): Promise<{sample_ids: number[], field_name: string}> {
    const res = await readAgain('sample-duplicates', `${API_BASE}/datasets/${datasetId}/hashes/sample-duplicates`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sample_id: sampleId, field_name: fieldName }),
    });
    await ensureOk(res, 'Duplicate lookup failed');
    return res.json();
}

export async function findDuplicates(datasetId: number, limit: number = 50, offset: number = 0, fieldName?: string, filters?: ComplexFilter): Promise<{groups: Array<{sample_ids: number[], size: number}>, total_groups: number, total_duplicate_samples?: number}> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/hashes/duplicates`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ limit, offset, field_name: fieldName, filters: filters || undefined }),
    });
    await ensureOk(res, 'Duplicate detection failed');
    return res.json();
}

export async function getHashStats(datasetId: number, filters?: ComplexFilter): Promise<{total_samples: number, fields: Record<string, {samples_with_hashes: number, exact_duplicate_groups: number, exact_duplicate_samples: number}>}> {
    if (filters) {
        const res = await fetch(`${API_BASE}/datasets/${datasetId}/hashes/stats`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filters }),
        });
        await ensureOk(res, 'Hash stats failed');
        return res.json();
    }
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/hashes/stats`);
    await ensureOk(res, 'Hash stats failed');
    return res.json();
}

// A class-probability field's default rule (lib/class-rules.ts); null removes it.
export async function setClassRule(datasetId: number, fieldName: string, rule: ClassRule | null): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/class-rules/${encodeURIComponent(fieldName)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ rule }),
    });
    await ensureOk(res, 'Saving the rule failed');
}

export type FieldTypeChange = { status: string; field_name: string; field_type: DeclaredFieldType; converted: number };

/** A metadata field's type changed (needs edit). What converts to the new type is converted, and a stored value that
 * neither fits nor converts refuses the change (422; its detail says how many, and one sample). A change with many
 * values to convert is a job: `onRunning` hears its id once there is one, and the promise resolves when it ends. */
export async function setFieldType(
    datasetId: number, fieldName: string, fieldType: DeclaredFieldType, onRunning?: (jobId: string) => void,
): Promise<FieldTypeChange> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${encodeURIComponent(fieldName)}/type`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ field_type: fieldType }),
    });
    await ensureOk(res, 'Failed to change field type');
    if (res.status !== 202) return res.json();
    const { job_id: jobId } = await res.json();
    notifyJobSubmitted(datasetId, jobId);
    onRunning?.(jobId);
    return waitForJob<FieldTypeChange>(jobId, 'Failed to change field type');
}

/** A field's description and unit (needs edit): only the keys given change, and "" clears one. Answers the field's
 * values as the schema shows them, a default description included. */
export async function setFieldDescription(
    datasetId: number, fieldName: string, changes: { description?: string; unit?: string; values_private?: boolean },
): Promise<Pick<SchemaField, 'description' | 'unit' | 'description_source' | 'values_private'>> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${encodeURIComponent(fieldName)}/description`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(changes),
    });
    await ensureOk(res, 'Saving the description failed');
    return res.json();
}

export async function setFieldDisplayType(datasetId: number, fieldName: string, displayType: string | null): Promise<void> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${fieldName}/display-type`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ display_type: displayType }),
    });
    await ensureOk(res, 'Failed to set display type');
}

export async function demoteField(datasetId: number, fieldName: string): Promise<void> {
    // The index is dropped online in a server job (DROP INDEX CONCURRENTLY): follow it to the end.
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/fields/${fieldName}/demote`, {
        method: 'POST',
        credentials: 'include',
    });
    await jobResult<{ message: string }>(res, datasetId, 'Failed to demote field');
}

export async function getSamples(
    id: number,
    limit = 100,
    offset = 0,
    filters?: ComplexFilter,
    sort_by?: string,
    sort_order?: 'asc' | 'desc',
    skip_count?: boolean,
    slim?: boolean,
    fields?: string,
    orderByIds?: number[],
    orderByParent?: boolean,
    // A call made outside the query library and retryDropped (the grid's pages, opening a sample, ...): asked again after
    // a network error with the caller's "still wanted" check (readAgain).
    again?: AskAgain,
): Promise<{ items: Sample[], total: number }> {
    const body: {
        limit: number;
        offset: number;
        filters?: ComplexFilter;
        sort_by?: string;
        sort_order?: 'asc' | 'desc';
        skip_count?: boolean;
        slim?: boolean;
        fields?: string;
        order_by_ids?: number[];
        order_by_parent?: boolean;
    } = {
        limit,
        offset
    };

    if (filters) {
        body.filters = filters;
    }

    if (sort_by) {
        body.sort_by = sort_by;
        if (sort_order) {
            body.sort_order = sort_order;
        }
    }

    if (skip_count) {
        body.skip_count = true;
    }

    // Slim path: fetch only the requested columns (e.g. id-only) instead of full
    // sample rows + COUNT(*). Required for any "fetch all matching ids" use.
    if (slim && fields) {
        body.slim = true;
        body.fields = fields;
    }

    // Rank order (similarity / patch search): server orders by position in this id list.
    if (orderByIds && orderByIds.length) {
        body.order_by_ids = orderByIds;
        // Cross-grain rank: the id list holds IMAGE ids and these are OBJECT rows, so order each
        // object by its parent image's position (an image/patch search ranking the object grid).
        if (orderByParent) {
            body.order_by_parent = true;
        }
    }

    const res = await readMaybeAgain('samples-query', again, `${API_BASE}/datasets/${id}/samples/query`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
    });

    await ensureOk(res, 'Failed to fetch samples');
    return res.json();
}

// --- Similarity Search ---
// A search's results. `incomplete`: the index answered with fewer than asked and the server's check for matches it
// left behind ran out of time (X-Search-Incomplete), so more samples may match than came back.
export type SearchResults = Sample[] & { incomplete?: boolean };

async function searchResults(res: Response): Promise<SearchResults> {
    const results: SearchResults = await res.json();
    if (res.headers.get('X-Search-Incomplete')) results.incomplete = true;
    return results;
}

export async function searchSimilar(params: {
    datasetId: number;
    sampleId?: number;
    sampleIds?: number[];
    text?: string;  // natural-language prompt — CLIP-text-encoded server-side
    embeddingField: string;
    limit: number;
    filters?: ComplexFilter;
}): Promise<SearchResults> {
    // Asked outside the query library only: asked again after a network error (readAgain).
    const res = await readAgain('search', `${API_BASE}/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            dataset_id: params.datasetId,
            sample_id: params.sampleId || undefined,
            sample_ids: params.sampleIds || undefined,
            text: params.text || undefined,
            field_name: params.embeddingField,
            limit: params.limit,
            filters: params.filters
        })
    });
    await ensureOk(res, 'Failed to search similar samples');
    return searchResults(res);
}

// Reverse image search: rank the dataset by similarity to an uploaded image (base64,
// optionally a data: URL) or a remote image URL. The server CLIP-encodes the image into
// the field's space and runs the same KNN as searchSimilar. CLIP-family fields only.
export async function searchByImage(params: {
    datasetId: number;
    imageBase64?: string;
    imageUrl?: string;
    embeddingField: string;
    limit: number;
    filters?: ComplexFilter;
}): Promise<SearchResults> {
    // Asked outside the query library only: asked again after a network error (readAgain).
    const res = await readAgain('search-by-image', `${API_BASE}/search/by-image`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            dataset_id: params.datasetId,
            image_base64: params.imageBase64 || undefined,
            image_url: params.imageUrl || undefined,
            field_name: params.embeddingField,
            limit: params.limit,
            filters: params.filters
        })
    });
    await ensureOk(res, 'Failed to search by image');
    return searchResults(res);
}

// --- Patch Similarity Search ---

export interface PatchSearchResult {
    sample_id: number;
    patch_row: number;
    patch_col: number;
    distance: number;
    filepath: string;
    metadata: Record<string, unknown>;
    media_type: string;
    tags: string[];
    location?: Sample['location'];
}

// A matched patch tile from object→patch cross-search (find-unlabeled). Same shape as a
// patch hit, plus the per-hit scale (results can mix scales).
export interface ObjectToPatchResult extends PatchSearchResult {
    patch_scale: string | null;
}

// From a labeled object, find similar patch tiles NOT already covered by a labeled box —
// i.e. unlabeled look-alike regions ("find missing things").
export async function searchObjectToPatches(params: {
    datasetId: number;
    objectSampleId: number;
    baseField?: string;
    patchScale?: string;  // e.g. "4x4"; omit for all computed scales
    limit?: number;
    iouThreshold?: number;
    filters?: ComplexFilter;
}): Promise<ObjectToPatchResult[]> {
    const res = await fetch(`${API_BASE}/search/object-to-patches`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            dataset_id: params.datasetId,
            object_sample_id: params.objectSampleId,
            base_field: params.baseField ?? 'clip',
            patch_scale: params.patchScale,
            limit: params.limit ?? 50,
            iou_threshold: params.iouThreshold ?? 0.3,
            filters: params.filters,
        }),
    });
    await ensureOk(res, 'Find-unlabeled search failed');
    return res.json();
}

export async function getPatchScales(
    datasetId: number,
    fieldName: string = "clip",
): Promise<PatchScaleInfo[]> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/embeddings/patch-scales?field_name=${fieldName}`);
    if (!res.ok) return [];
    return res.json();
}

export async function searchSimilarPatches(params: {
    datasetId: number;
    sampleId: number;
    fieldName: string;
    patchScale: string;
    patchRow: number;
    patchCol: number;
    limit: number;
    filters?: ComplexFilter;
}): Promise<PatchSearchResult[]> {
    const res = await fetch(`${API_BASE}/search/patches`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            dataset_id: params.datasetId,
            sample_id: params.sampleId,
            field_name: params.fieldName,
            patch_scale: params.patchScale,
            patch_row: params.patchRow,
            patch_col: params.patchCol,
            limit: params.limit,
            filters: params.filters,
        })
    });
    await ensureOk(res, 'Patch similarity search failed');
    return res.json();
}

// --- Storage Configs ---
export interface StorageConfig {
    id: number;
    name: string;
    storage_type: string;
    bucket_name: string;
    region: string;
    access_key_id?: string;
    endpoint_url?: string;
    is_public_bucket: boolean;
    is_default: boolean;
    bucket_patterns: string[];
    created_at: string;
    // false: serves every dataset. true: serves only dataset_ids.
    restricted: boolean;
    dataset_ids: number[];
}

export interface StorageConfigCreate {
    name: string;
    storage_type?: string;
    bucket_name: string;
    region?: string;
    access_key_id?: string;
    secret_access_key?: string;
    endpoint_url?: string;
    is_public_bucket?: boolean;
    is_default?: boolean;
    bucket_patterns?: string[];
    restricted?: boolean;
    dataset_ids?: number[];
}

export interface TestConnectionResult {
    success: boolean;
    message: string;
    bucket_location?: string;
    sample_objects?: string[];
}

export async function getStorageConfigs(): Promise<StorageConfig[]> {
    const res = await fetch(`${API_BASE}/storage/configs`, {
        credentials: 'include',
    });
    if (!res.ok) {
        const msg = res.status === 403 ? 'Admin access required' : 'Failed to fetch storage configs';
        throw new ApiError(res.status, msg);
    }
    return res.json();
}

export async function createStorageConfig(config: StorageConfigCreate): Promise<StorageConfig> {
    const res = await fetch(`${API_BASE}/storage/configs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(config),
    });
    await ensureOk(res, 'Failed to create storage config');
    return res.json();
}

export async function updateStorageConfig(id: number, config: Partial<StorageConfigCreate>): Promise<StorageConfig> {
    const res = await fetch(`${API_BASE}/storage/configs/${id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(config),
    });
    await ensureOk(res, 'Failed to update storage config');
    return res.json();
}

export async function deleteStorageConfig(id: number): Promise<void> {
    const res = await fetch(`${API_BASE}/storage/configs/${id}`, {
        method: 'DELETE',
        credentials: 'include',
    });
    await ensureOk(res, 'Failed to delete storage config');
}

export async function testStorageConnection(id: number): Promise<TestConnectionResult> {
    const res = await fetch(`${API_BASE}/storage/configs/${id}/test`, {
        method: 'POST',
        credentials: 'include',
    });
    await ensureOk(res, 'Failed to test connection');
    return res.json();
}

// --- Sparse Sampling ---

export interface SparseSampleField {
    name: string;
    type: 'location' | 'embedding' | 'numeric';
    description: string;
}

export interface SparseSampleResult {
    sample_ids: number[];
    count: number;
    candidate_count: number;
    elapsed_seconds: number;
}

export async function getSparseSampleFields(datasetId: number): Promise<SparseSampleField[]> {
    const res = await fetch(`${API_BASE}/datasets/${datasetId}/sparse-sample/available-fields`, {
        credentials: 'include',
    });
    await ensureOk(res, 'Failed to get available fields');
    return res.json();
}

export async function sparseSample(
    datasetId: number,
    fields: string[],
    opts: { count?: number; percentage?: number; weights?: Record<string, number>; filters?: ComplexFilter }
): Promise<SparseSampleResult> {
    // Asked from a mutation, which the query library never asks again: asked again after a network error here
    // (readAgain).
    const res = await readAgain('sparse-sample', `${API_BASE}/datasets/${datasetId}/sparse-sample`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({
            fields,
            count: opts.count,
            percentage: opts.percentage,
            weights: opts.weights,
            filters: opts.filters,
        }),
    });
    await ensureOk(res, 'Sparse sample failed');
    return res.json();
}

// Settings → System status (admin only): GET /api/admin/status, backend/system_status.py.
export type DiskLevel = 'ok' | 'low' | 'paused' | 'unknown';

export interface CommitInfo {
    commit: string;
    subject: string;
    committed_at: string;
    backend_tree: string;
}

// The folder scripts/backup_local.py writes to (FRIDGE_BACKUP_DIR): its verified dumps and failure records.
export type BackupLevel = 'ok' | 'overdue' | 'failed' | 'none' | 'unreadable' | 'not_configured';

export interface BackupVersions {
    server_version: string | null;
    schema_version: string | null;
    migrations_applied: number | null;
}

export type BackupStatus =
    | { level: 'not_configured'; folder: null }
    | { level: 'unreadable'; folder: string; error: string }
    | {
          level: 'ok' | 'overdue' | 'failed' | 'none';
          folder: string;
          overdue_after_hours: number | null;
          latest:
              | (BackupVersions & {
                    file: string;
                    created_at: string;
                    size_bytes: number | null;
                    dump_seconds: number | null;
                    verify_seconds: number | null;
                    tables: number | null;
                })
              | null;
          last_failure: { failed_at: string; error: string } | null;
          kept: { count: number; total_bytes: number; oldest_created_at: string | null };
          unverified_dumps: number;
          disk: { total_bytes: number; free_bytes: number };
          current?: BackupVersions;
          same_schema?: boolean;
          same_postgres_major?: boolean;
          schedule?: BackupSchedule & { timing_changed_at: string; next_run_at: string | null };
          active_job?: { id: string; state: 'queued' | 'running'; created_at: string; started_at: string | null; cancel_requested: boolean } | null;
      };

// interval_hours null: no scheduled backups (an admin can still back up now).
export interface BackupSchedule {
    interval_hours: number | null;
    start_hour: number;
    keep: number;
}

export async function saveBackupSchedule(schedule: BackupSchedule): Promise<BackupSchedule> {
    const res = await fetch(`${API_BASE}/admin/backups/schedule`, {
        method: 'PUT',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(schedule),
    });
    await ensureOk(res, 'Could not save the backup schedule');
    return res.json();
}

/** Queues a backup job, or returns the one already queued or running (`started: false`). */
export async function runBackupNow(): Promise<{ job_id: string; state: string; started: boolean }> {
    const res = await fetch(`${API_BASE}/admin/backups/run`, { method: 'POST', credentials: 'include' });
    await ensureOk(res, 'Could not start a backup');
    return res.json();
}

export interface SystemStatus {
    backups?: BackupStatus;
    workers?:
        | { available: true; server: { online: number; last_seen: string | null }; compute: { online: number; last_seen: string | null } }
        | { available: false; error: string };
    checked_at: string;
    database_disk: {
        total_bytes: number | null;
        free_bytes: number | null;
        level: DiskLevel;
        low_below_bytes: number;
        ingest_paused_below_bytes: number;
    };
    cache_disks: {
        folders: { label: string; path: string }[];
        total_bytes: number;
        free_bytes: number;
        level: 'ok' | 'low';
    }[];
    database:
        | { reachable: true; size_bytes: number; pending_migrations: string[]; unknown_migrations: string[]; stale_functions: string[] }
        | { reachable: false; error: string };
    server: {
        version: string;
        started_at: string;
        running: CommitInfo | null;
        checkout: CommitInfo | null;
        restart_needed: boolean;
    };
}

export async function getSystemStatus(): Promise<SystemStatus> {
    const res = await fetch(`${API_BASE}/admin/status`, { credentials: 'include' });
    if (!res.ok) {
        // Pass the server's reason on: with the database down the request fails before the
        // status is collected, and "Failed to load" alone hides why.
        const detail = await res.json().then((b: { detail?: unknown }) => b?.detail, () => undefined);
        const msg = res.status === 403 ? 'Admin access required' : 'Failed to load system status';
        throw new ApiError(res.status, typeof detail === 'string' ? `${msg}: ${detail}` : msg);
    }
    return res.json();
}

export async function resumeBulkJob(jobId: string): Promise<{ job_id: string; state: string }> {
    const response = await fetch(`${API_BASE}/jobs/${jobId}/resume`, { method: 'POST', credentials: 'include' });
    await ensureOk(response, 'Could not resume the job');
    return response.json();
}

export async function discardBulkJob(jobId: string): Promise<{ job_id: string; state: string; discarded: boolean }> {
    const response = await fetch(`${API_BASE}/jobs/${jobId}/discard`, { method: 'POST', credentials: 'include' });
    await ensureOk(response, 'Could not discard the job');
    return response.json();
}
