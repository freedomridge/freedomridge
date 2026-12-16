// How the page names each kind of job: the one place for the names.
const NAMES: Record<string, string> = {
    dataset_deletion: 'Deleting dataset',
    bulk_mutation: 'Editing or deleting samples',
    concept_rescore: 'Scoring concept',
    field_index_build: 'Building field index',
    ann_index_build: 'Building ANN index',
    statistics: 'Updating statistics',
    concept_scoring: 'Scoring concepts',
    duplicate_maintenance: 'Updating duplicate groups',
    field_kinds: 'Updating which kinds of sample have each field',
    refresh_stats: 'Updating statistics',
    statistics_refresh: 'Updating statistics',
    create_version: 'Creating version',
    revert_version: 'Reverting version',
    bulk_tag: 'Bulk tagging',
    umap_fit: 'Fitting UMAP',
    map_refit: 'Re-fitting the map',
    map_place: 'Placing new points on the map',
    backup: 'Backing up the database',
    index_review: 'Reviewing indexes',
    index_drop: 'Removing an index',
    index_restore: 'Restoring an index',
    region_load: 'Loading region boundaries',
    list_field_registration: 'Adding a list field',
    field_type_change: "Changing a field's type",
    image_metrics: 'Image metrics',
};

export function jobName(kind: string) {
    return NAMES[kind] || kind.replace(/[_-]+/g, ' ');
}

type Waiting = { waiting_for?: string | null; waiting_for_kind?: string | null };

// What a queued job that hasn't started waits for, as the server says it (waiting_for), with the earlier job of its
// dataset's lane it waits for named as the page names jobs (waiting_for_kind).
export function waitingFor(job: Waiting): string | null {
    if (!job.waiting_for) return null;
    return job.waiting_for_kind ? `${job.waiting_for} (${jobName(job.waiting_for_kind)})` : job.waiting_for;
}

// A job put back because something it needs is busy (QueueContended: another index build, a database lock, a backup)
// is waiting, not failing. Its last "error" is a status, and its attempts only count how often it looked. How long it
// has waited tells a stuck wait from a fresh one.
// A queued job that hasn't started yet while another job owns what it needs (one index build at a time, one map
// re-fit) is waiting too: the server says what for (waiting_for).
export function waitingNote(
    job: { state: string; error?: unknown; started_at?: string | null; created_at: string } & Waiting,
    now: number = Date.now(),
): string | null {
    if (job.state !== 'queued' && job.state !== 'running') return null;
    const since = Date.parse(job.started_at ?? job.created_at);
    const error = job.error as { type?: unknown; message?: unknown } | null | undefined;
    if (error == null || typeof error !== 'object' || error.type !== 'QueueContended') {
        const reason = waitingFor(job);
        return reason ? `Waiting ${waitedFor(now - since)}: ${reason}` : null;
    }
    const reason = String(error.message ?? 'something it needs is busy').replace(/^waiting\s+/i, '');
    return `Waiting ${waitedFor(now - since)}: ${reason}`;
}

function waitedFor(ms: number): string {
    const minutes = Math.floor(Math.max(0, ms) / 60_000);
    if (minutes < 1) return 'under a minute';
    if (minutes < 60) return `${minutes} min`;
    const hours = Math.floor(minutes / 60);
    return minutes % 60 ? `${hours} h ${minutes % 60} min` : `${hours} h`;
}

// A field index rebuild that ended without building (a bulk job held its dataset; the queue builds it later): it
// "succeeded" as a job, but it is no finished build. Its message says so (backend index_jobs.NOT_REBUILT), its result
// too for those who may see results.
export function notRebuilt(job: { kind: string; state: string; result?: unknown; progress?: { message: string | null } }): boolean {
    if (job.kind !== 'field_index_build' || job.state !== 'succeeded') return false;
    const result = job.result as { rebuilt?: unknown } | null | undefined;
    return result?.rebuilt === false || (job.progress?.message ?? '').startsWith('Not rebuilt yet');
}

type IndexJob = { kind: string; state: string; dataset_id: number | null; field?: string | null; created_at: string };

// A failed or cancelled vector index build can be started again, unless a later build of the same field is waiting,
// running or done. Whether the user may (edit in its dataset) is the caller's to show.
export function canRetryIndexBuild(job: IndexJob, listed: IndexJob[]): boolean {
    if (job.kind !== 'ann_index_build' || (job.state !== 'failed' && job.state !== 'cancelled')) return false;
    if (!job.field || job.dataset_id == null) return false;
    const after = Date.parse(job.created_at);
    return !listed.some(other => other.kind === job.kind && other.dataset_id === job.dataset_id && other.field === job.field
        && Date.parse(other.created_at) > after && ['queued', 'running', 'succeeded'].includes(other.state));
}
