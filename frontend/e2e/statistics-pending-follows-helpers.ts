// Shared by statistics-pending-follows.spec.ts and statistics-pending-follows-large.spec.ts (piece g32: "Statistics
// pending" does not stick on an open page). Written from the contract (DRAFT 3), not from the code.
import { expect, test, type APIResponse, type Locator, type Page, type Request, type Route } from '@playwright/test';
import { apiFetch, datasetJobs, deleteDatasetAndWait, readState } from './api';
import { asLargeDataset, expectTotal, fieldToggle } from './helpers';

// --- Internals these tests lean on that the contract does not name. A build that moves one fails naming it. ---
// The page's test ids: the sidebar, a field's section, its header toggle, its "Statistics pending" line; a grid cell,
// its selection checkbox, the selection count; a query chip; the sub-header's total.
export const IDS = {
    sidebar: 'panel-filters',
    section: (name: string) => `field-section-${name}`,
    toggle: (name: string) => `field-toggle-${name}`,
    pending: 'pending-field',
    cell: 'grid-cell',
    checkbox: 'cell-checkbox',
    selection: 'grid-selection-count',
    chip: 'query-stage-chip',
};
// The text a counted number or datetime field without a range shows.
export const NO_RANGE = 'No compatible range available';
// The open sample's view: its heading.
export const SAMPLE_HEADING = /^Sample \d+$/;
// Where this browser remembers the sections the person collapsed on a dataset (lib/sidebar-sections.ts).
export const COLLAPSED_KEY = (id: number) => `fridge-sidebar-collapsed-${id}`;
// Dataset Settings: its button and dialog, the Fields tab, a field's type select and its Save, the dialog's Cancel there.
export const SETTINGS = {
    open: 'Dataset Settings',
    fields: 'Fields',
    select: (name: string) => `Declared type for ${name}`,
    save: (name: string) => `Save type for ${name}`,
    close: 'Cancel',
};
// The page's requests: the jobs poll (GET .../jobs/active), the job history (GET .../jobs), and the fields request
// (POST .../field-stats): the sidebar's sends `filters` and no `fields`, the settings' field list neither, a facet
// names `fields`. The poll's interval, which Playwright's clock brings forward; the job history's while no job a
// person asked for runs (dataset-jobs.tsx), brought forward the same way.
export const POLL = 5_000;
export const HISTORY = 30_000;
// The jobs whose end makes the page ask for every view of the dataset again, its sidebar's fields included
// (dataset-jobs.tsx, REFRESHING_KINDS): a job history answer that names a newly ended one is the page's "job end"
// reason to ask. The page reads its first history answer only to know what had ended before it opened.
export const REFRESHING_KINDS = new Set(['bulk_mutation', 'concept_rescore', 'field_index_build', 'ann_index_build',
    'duplicate_maintenance', 'index_drop', 'list_field_registration', 'field_type_change', 'image_metrics']);
const ENDED = ['succeeded', 'failed', 'cancelled'];
// The contract's wire names (fixed for the spec writer and the builder).
export const POLL_MARKER = 'stats_marker';
export const HEADER_MARKER = 'x-stats-marker';

export const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';
// G32_SPEC_ROUNDS=N declares every test N times (the repeat check); 1 by default.
export const ROUNDS = Math.max(1, Number(process.env.G32_SPEC_ROUNDS ?? '1') || 1);
export const rounds = (title: string) => Array.from({ length: ROUNDS }, (_, index) => (ROUNDS > 1 ? `${title} (round ${index + 1})` : title));
// A ceiling only, for failing clearly: after the poll that follows the counting run's end, its asking, the answer and
// the page drawing it. When the page asked is read from its requests (`account`), not from this.
export const FOLLOW = 60_000;

export type Entry = { name: string; type: string; stats_pending?: boolean; min?: unknown; max?: unknown };

export interface Asked {
    at: number;
    request: Request;
    kind: 'sidebar' | 'settings' | 'facet';
    givenUp: boolean;
    settled: boolean;
    answeredAt?: number;
    entries?: Entry[];
    marker?: string | null;
    digest?: string | null;
}

export interface Polled {
    at: number;
    parsed: boolean;
    hasMarker: boolean;
    marker?: string | null;
    digest?: string;
}

export interface Seen {
    id: number;
    asked: Asked[];
    polls: Polled[];
    // The page's job history answers; `ended`: one named a refreshing job's end the page had not read before.
    histories: Array<{ at: number; ended: boolean }>;
    loads: number[];
    reads: Array<{ at: number; what: string }>;
}

/** What a fields request of the page is for. */
function kindOf(request: Request): Asked['kind'] {
    const body = (request.postDataJSON() ?? {}) as { fields?: unknown; filters?: unknown };
    return Array.isArray(body.fields) ? 'facet' : body.filters != null ? 'sidebar' : 'settings';
}

/** What the page asks of dataset `id`, read from its own requests and the answers it received. */
export function watch(page: Page, id: number): Seen {
    const seen: Seen = { id, asked: [], polls: [], histories: [], loads: [], reads: [] };
    // The refreshing jobs' ends the page has read since it loaded; undefined until its first history answer.
    let ends: Set<string> | undefined;
    const prefix = `/api/datasets/${id}/`;
    const tail = (request: Request): string | null => {
        const path = new URL(request.url()).pathname;
        return path.startsWith(prefix) ? path.slice(prefix.length) : null;
    };
    page.on('request', request => {
        const rest = tail(request);
        if (rest === null) return;
        if (request.method() === 'POST' && rest === 'field-stats') {
            seen.asked.push({ at: Date.now(), request, kind: kindOf(request), givenUp: false, settled: false });
        } else if (/^(samples\/query|map_|embeddings)/.test(rest)) {
            seen.reads.push({ at: Date.now(), what: `${request.method()} ${rest}` });
        }
    });
    page.on('requestfailed', request => {
        const one = seen.asked.find(each => each.request === request);
        if (!one) return;
        one.givenUp = request.failure()?.errorText === 'net::ERR_ABORTED';
        one.settled = true;
    });
    page.on('response', async response => {
        const request = response.request();
        const rest = tail(request);
        if (rest === null) return;
        const at = Date.now();
        if (request.method() === 'GET' && rest === 'jobs/active') {
            const polled: Polled = { at, parsed: false, hasMarker: false };
            seen.polls.push(polled);
            try {
                const body = await response.json() as Record<string, unknown>;
                polled.hasMarker = POLL_MARKER in body;
                polled.marker = body[POLL_MARKER] as string | null | undefined;
                polled.digest = body.fields_digest as string | undefined;
            } catch {
                // The page went before its answer was read.
            } finally {
                polled.parsed = true;
            }
            return;
        }
        if (request.method() === 'GET' && rest === 'jobs') {
            const history = { at, ended: false };
            seen.histories.push(history);
            try {
                const body = await response.json() as { items?: Array<{ id: string; kind: string; state: string; finished_at?: string | null }> };
                const keys = (body.items ?? []).filter(job => REFRESHING_KINDS.has(job.kind) && ENDED.includes(job.state))
                    .map(job => `${job.id}:${job.finished_at}`);
                history.ended = ends !== undefined && keys.some(key => !ends!.has(key));
                ends = new Set([...(ends ?? []), ...keys]);
            } catch {
                // The page went before its answer was read.
            }
            return;
        }
        const one = seen.asked.find(each => each.request === request);
        if (!one) return;
        one.answeredAt = at;
        const headers = response.headers();
        one.marker = headers[HEADER_MARKER] ?? null;
        one.digest = headers['x-fields-digest'] ?? null;
        try {
            if (one.kind !== 'facet' && response.ok()) one.entries = await response.json() as Entry[];
        } catch {
            // The page gave the request up while its answer was read.
        }
        one.settled = true;
    });
    page.on('domcontentloaded', () => {
        seen.loads.push(Date.now());
        ends = undefined;
    });
    return seen;
}

/** The page's askings: under `next dev`, not the ones it gave up itself before any answer came (Strict Mode). */
export function counted(asked: Asked[]): Asked[] {
    return asked.filter(one => PRODUCTION_BUILD || !one.givenUp);
}

export function sidebarAsked(seen: Seen, since: number): Asked[] {
    return counted(seen.asked.filter(one => one.kind === 'sidebar' && one.at > since));
}

/** The names a fields answer gives "Statistics pending" for, as the page shows it. */
export function pendingNames(entries: Entry[] | undefined): string[] {
    return (entries ?? [])
        .filter(entry => entry.stats_pending && ['number', 'datetime', 'unknown'].includes(entry.type))
        .map(entry => entry.name);
}

/** A field as an answer gives it: absent, pending, "no range" (counted, none), or its range. */
export function stateOf(entry: Entry | undefined): string {
    if (!entry) return 'absent';
    if (entry.stats_pending) return 'pending';
    if (entry.min == null || entry.max == null) return 'no range';
    return `${entry.min}..${entry.max}`;
}

export const entryOf = (entries: Entry[] | undefined, name: string) => (entries ?? []).find(entry => entry.name === name);

/** Until every fields request the page made has its answer (or was given up). */
export async function allSettled(seen: Seen) {
    await expect.poll(() => seen.asked.filter(one => !one.settled).length, { timeout: 30_000 }).toBe(0);
}

/** Until `count` polls have been answered after `since`. */
export async function polls(seen: Seen, since: number, count: number) {
    await expect.poll(() => seen.polls.filter(one => one.at > since && one.parsed).length, {
        timeout: count * POLL + 20_000, message: `the page's polls stopped (${count} wanted after ${since})`,
    }).toBeGreaterThanOrEqual(count);
}

/** The first answer of a sidebar fields request the page made after `since`, once it came (`timeout`: a ceiling). */
export async function firstSidebarAnswer(seen: Seen, since: number, timeout = 60_000): Promise<Asked | undefined> {
    try {
        await expect.poll(() => sidebarAsked(seen, since).some(one => one.entries), { timeout }).toBe(true);
    } catch {
        return undefined;
    }
    return sidebarAsked(seen, since).find(one => one.entries);
}

/**
 * A change from the API (`make`), and the page's next sidebar fields request answered with what the server says right
 * after it: the test asks the page's own `question` itself, at once. So the page is told that `field` is pending however
 * late it asks; asking the server itself, a slow page came after the run that counts the field, due within 5 s, each
 * time. `dropped`: headers left out of that answer. Returns the field's state in it, and when it was given; when that is
 * not "pending", nothing is placed and the page asks the server itself.
 */
export async function changeAndTell(page: Page, id: number, field: string, question: unknown, make: () => Promise<unknown>,
    dropped: string[] = []): Promise<{ state: string; at: number }> {
    let give!: (answer: APIResponse) => void;
    const given = new Promise<APIResponse>(resolve => { give = resolve; });
    let over = false;
    await page.route(new RegExp(`/api/datasets/${id}/field-stats$`), async (route: Route) => {
        if (over || route.request().method() !== 'POST' || kindOf(route.request()) !== 'sidebar') return route.fallback();
        over = true;
        const response = await given;
        const headers = Object.fromEntries(Object.entries(response.headers()).filter(([name]) => !dropped.includes(name)));
        await route.fulfill({ response, headers }).catch(() => undefined);  // the page may have given it up meanwhile
    });
    await make();
    const response = await page.request.post(`/api/datasets/${id}/field-stats`, { data: question });
    expect(response.ok(), 'the fields asked for right after the change').toBe(true);
    const at = Date.now();
    const state = stateOf(entryOf(await response.json() as Entry[], field));
    if (state !== 'pending') over = true;
    give(response);
    return { state, at };
}

/** The question the page last asked for its sidebar's fields. */
export const lastQuestion = (seen: Seen): unknown => sidebarAsked(seen, 0).at(-1)?.request.postDataJSON();

export async function activeKinds(cookie: string, id: number): Promise<string[]> {
    const active = await apiFetch(cookie, `/datasets/${id}/jobs/active`);
    return [...active.running, ...active.resuming, ...active.waiting].map((job: { kind: string }) => job.kind);
}

export async function quiet(cookie: string, id: number) {
    await expect.poll(() => activeKinds(cookie, id), { timeout: 300_000, intervals: [250] }).toEqual([]);
}

export async function serverEntry(cookie: string, id: number, name: string): Promise<Entry | undefined> {
    const entries = await apiFetch(cookie, `/datasets/${id}/field-stats`, { method: 'POST', body: JSON.stringify({ lightning_mode: true }) });
    return entryOf(entries as Entry[], name);
}

/** Until the server's own answer gives `name` its range and no statistics run is queued or running: then. */
export async function serverCounted(cookie: string, id: number, name: string): Promise<{ at: number; entry: Entry }> {
    let entry: Entry | undefined;
    await expect.poll(async () => {
        if ((await activeKinds(cookie, id)).includes('statistics')) return 'statistics queued or running';
        entry = await serverEntry(cookie, id, name);
        return stateOf(entry);
    }, { timeout: 300_000, intervals: [250], message: `the server never counted ${name}` }).toContain('..');
    return { at: Date.now(), entry: entry as Entry };
}

/** The statistics runs of the dataset that ended (succeeded) after `since`, and before `until` when given. */
export async function runsEnded(cookie: string, id: number, since: number, until = Infinity): Promise<number> {
    return (await statisticsRuns(cookie, id)).filter(job => job.state === 'succeeded' && job.finished_at
        && Date.parse(job.finished_at) > since && Date.parse(job.finished_at) < until).length;
}

export type Run = { state?: string; started_at?: string | null; finished_at?: string | null };

/** The dataset's statistics jobs, routine ones included. */
export async function statisticsRuns(cookie: string, id: number): Promise<Run[]> {
    const jobs = await datasetJobs(cookie, id) as Array<Run & { kind: string }>;
    return jobs.filter(job => job.kind === 'statistics');
}

export async function newDataset(cookie: string, name: string): Promise<number> {
    return (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name }) })).id;
}

export async function write(cookie: string, id: number, body: Record<string, unknown>): Promise<number[]> {
    return (await apiFetch(cookie, `/datasets/${id}/samples`, { method: 'POST', body: JSON.stringify(body) })).ids;
}

export async function patchSample(cookie: string, id: number, sampleId: number, metadata: Record<string, unknown>) {
    await apiFetch(cookie, `/datasets/${id}/samples/${sampleId}`, { method: 'PATCH', body: JSON.stringify({ metadata }) });
}

export async function bulkSet(cookie: string, id: number, sampleIds: number[], metadata: Record<string, unknown>) {
    await apiFetch(cookie, `/datasets/${id}/samples/bulk-set`, { method: 'POST', body: JSON.stringify({ sample_ids: sampleIds, metadata }) });
}

export async function removeDataset(cookie: string, id: number, timeout = 120_000) {
    await deleteDatasetAndWait(cookie, id, timeout);
}

/** A trial's own dataset removed at its end: a removal that fails is logged, never thrown, so that it cannot take the
 * place of the trial's own failure (a `finally` that throws replaces the error). Each dataset has a name of its own, so
 * one left behind is reused by nothing; the CI database goes with its run. */
export async function removeAfterTrial(cookie: string, id: number) {
    await removeDataset(cookie, id).catch(error => console.log(`G32SPEC could not remove dataset ${id}: ${error}`));
}

/** Until a statistics run of the dataset ended after `since` (succeeded), or fails "precondition" at the ceiling. */
export async function runEndedAfter(cookie: string, id: number, since: number, what: string) {
    await expect.poll(() => runsEnded(cookie, id, since), {
        timeout: 120_000, intervals: [250], message: `precondition: no statistics run of the dataset ended after ${what}`,
    }).toBeGreaterThanOrEqual(1);
}

// --- Rule 4's accounting ---

export interface Accounting {
    // The marker askings the rule allows: one per polled marker that differed from the shown fields' marker while they
    // showed a field pending (each polled marker once).
    allowed: number;
    // The page's sidebar askings that only such an allowance explains (each uses one up).
    markerAskings: number;
    reasons: Record<string, number>;
    asks: Array<{ at: number; reason: string }>;
    polled: Array<string | null | undefined>;
}

/**
 * The page's sidebar fields requests between `from` and `until`, each named by what explains it, replayed in the order
 * the polls, the answers and the requests came:
 * - load: the page loaded (again, under `next dev`'s router) and has had no fields answer since;
 * - job end: a job history answer named a refreshing job's end the page had not read (it asks for every view then);
 * - marker: an allowance of rule 4 not used yet. One is made for a polled marker, once, whenever (at a poll's answer
 *   or at a fields answer, whichever came last) the latest poll carries the stats_marker key, its marker differs from
 *   the shown fields' X-Stats-Marker (a missing header read as null: "no run had finished", D3) and the shown fields
 *   have a field pending. An allowance lapses once a fields answer brings its marker or shows nothing pending. So an
 *   allowance the page did not need (an answer already in flight brought the new marker) is not owed, and an asking
 *   right after a fields answer, not after a poll, is still the marker's;
 * - save: the type change's own asking (made within `save`, from the click on Save until it is saved and read back);
 * - digest: the latest poll's fields digest differs from the shown fields' (a kind change, g26);
 * - unexplained: anything else, such as an asking again for a marker already asked for.
 */
export function account(seen: Seen, from: number, until: number, save?: { from: number; to: number }): Accounting {
    type Event =
        | { at: number; order: number; kind: 'poll'; poll: Polled }
        | { at: number; order: number; kind: 'answer' | 'ask'; one: Asked }
        | { at: number; order: number; kind: 'load' | 'job end' };
    const events: Event[] = [];
    for (const poll of seen.polls) events.push({ at: poll.at, order: 1, kind: 'poll', poll });
    for (const one of counted(seen.asked.filter(each => each.kind === 'sidebar'))) {
        events.push({ at: one.at, order: 2, kind: 'ask', one });
        if (one.answeredAt !== undefined && one.entries) events.push({ at: one.answeredAt, order: 0, kind: 'answer', one });
    }
    for (const at of seen.loads) events.push({ at, order: 0, kind: 'load' });
    for (const history of seen.histories) {
        if (history.ended) events.push({ at: history.at, order: 1, kind: 'job end' });
    }
    events.sort((a, b) => a.at - b.at || a.order - b.order);
    const key = (marker: string | null | undefined) => String(marker ?? null);
    const result: Accounting = { allowed: 0, markerAskings: 0, reasons: {}, asks: [], polled: [] };
    let poll: Polled | undefined;  // the latest poll's answer
    let shown: Asked | undefined;  // the latest sidebar fields answer
    let cause: 'load' | 'job end' | undefined;
    const allowedFor = new Set<string>();
    let open: string[] = [];  // allowances not used yet and not lapsed
    const consider = (at: number) => {
        if (!poll?.hasMarker || !shown || at <= from) return;
        const polled = key(poll.marker);
        if (polled === key(shown.marker) || pendingNames(shown.entries).length === 0 || allowedFor.has(polled)) return;
        allowedFor.add(polled);
        result.allowed += 1;
        open.push(polled);
    };
    for (const event of events) {
        if (event.at > until) break;
        if (event.kind === 'load') {
            shown = undefined;
            allowedFor.clear();
            open = [];
            cause = 'load';
        } else if (event.kind === 'job end') {
            cause = 'job end';
        } else if (event.kind === 'poll') {
            poll = event.poll;
            if (event.at > from) result.polled.push(poll.marker);
            consider(event.at);
        } else if (event.kind === 'answer') {
            shown = event.one;
            if (cause === 'load') cause = undefined;
            const brought = key(shown.marker);
            open = pendingNames(shown.entries).length === 0 ? [] : open.filter(marker => marker !== brought);
            consider(event.at);
        } else if (event.at > from) {
            let reason: string;
            if (cause) {
                reason = cause;
                if (cause === 'job end') cause = undefined;
            } else if (open.length > 0) {
                open.shift();
                reason = 'marker';
                result.markerAskings += 1;
            } else if (save && event.at >= save.from && event.at <= save.to) {
                reason = 'save';
            } else if (poll?.digest && shown?.digest && poll.digest !== shown.digest) {
                reason = 'digest';
            } else {
                reason = 'unexplained';
            }
            result.reasons[reason] = (result.reasons[reason] ?? 0) + 1;
            result.asks.push({ at: event.at, reason });
        }
    }
    return result;
}

// --- The page's state that must stay ---

export interface Kept {
    sampleHeading: string;
    expanded: Record<string, string>;  // a section's toggle: aria-expanded as the person left it
}

export const heading = (page: Page): Locator => page.getByRole('heading', { name: SAMPLE_HEADING });

/** The selection: the first grid cell, ticked. The page keeps a dataset's selection in this browser and opens on it
 * (the large spec's later attempts reopen its one dataset), and a click on a ticked cell's checkbox unticks it: so it
 * is ticked only when it is not. */
export async function selectFirst(page: Page) {
    const cell = page.getByTestId(IDS.cell).first();
    await expect(cell).toBeVisible();
    await expect(async () => {
        if (await cell.getAttribute('data-selected') !== 'true') await cell.getByTestId(IDS.checkbox).click();
        await expect(cell).toHaveAttribute('data-selected', 'true', { timeout: 2_000 });
    }).toPass({ timeout: 15_000 });
    await expect(page.getByTestId(IDS.selection)).toContainText('1 selected');
}

/** An open sample: the second grid cell opened; its view's heading. */
export async function openSecond(page: Page): Promise<string> {
    await page.getByTestId(IDS.cell).nth(1).click();
    await expect(heading(page)).toBeVisible({ timeout: 15_000 });
    return (await heading(page).textContent()) ?? '';
}

/** What the person set, still as they set it once the page followed: the filter, the sections, the selection and
 * the open sample (closed last, to read the selection under it). */
export async function expectKept(page: Page, kept: Kept) {
    await expect(heading(page), 'the open sample').toHaveText(kept.sampleHeading);
    for (const [name, expanded] of Object.entries(kept.expanded)) {
        await expect(page.getByTestId(IDS.sidebar).getByTestId(IDS.toggle(name)), `the section ${name}`).toHaveAttribute('aria-expanded', expanded);
    }
    await expect(page.getByTestId(IDS.chip), 'the applied filter').toHaveCount(1);
    await expect(page.getByTestId(IDS.section('score')), 'the applied filter').toHaveAttribute('data-filtered', 'true');
    await page.keyboard.press('Escape');
    await expect(heading(page)).toHaveCount(0);
    await expect(page.getByTestId(IDS.selection), 'the selection').toContainText('1 selected');
}

/** The field shown counted, as a page opened now shows it: no "Statistics pending", no "No compatible range", its
 * section's toggle there, open (`expanded`) or closed. */
export async function expectCountedSection(page: Page, name: string, expanded: boolean, timeout: number, message: string) {
    const section = page.getByTestId(IDS.sidebar).getByTestId(IDS.section(name));
    await expect(section.getByTestId(IDS.pending), message).toHaveCount(0, { timeout });
    await expect(section, message).not.toContainText(NO_RANGE);
    await expect(section.getByTestId(IDS.toggle(name)), message).toHaveAttribute('aria-expanded', expanded ? 'true' : 'false');
}

/** The type change through Dataset Settings: Fields, the field's declared type, Save; then the dialog closed. The
 * window of its own asking: from the click until the row shows the saved type again (the dialog asks for the fields
 * once the change is saved, a large dataset's job ended included, and shows the type from their answer). */
export async function changeTypeInSettings(page: Page, name: string, to: string): Promise<{ from: number; to: number }> {
    await page.getByRole('button', { name: SETTINGS.open, exact: true }).click();
    const dialog = page.getByRole('dialog', { name: SETTINGS.open });
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: SETTINGS.fields, exact: true }).click();
    // Exact names: zcode_1's would also match zcode_10's.
    const select = dialog.getByLabel(SETTINGS.select(name), { exact: true });
    await expect(select).toHaveValue('string', { timeout: 60_000 });
    await select.selectOption(to);
    const save = dialog.getByRole('button', { name: SETTINGS.save(name), exact: true });
    const answered = page.waitForResponse(response => new URL(response.url()).pathname.endsWith(`/fields/${name}/type`)
        && response.request().method() === 'PATCH', { timeout: 60_000 });
    const from = Date.now();
    await save.click();
    expect((await answered).ok(), 'the type change was refused').toBe(true);
    // Saved and read back (a large dataset's change is a job the dialog waits for): nothing left to save.
    await expect(save).toHaveText('Save', { timeout: 180_000 });
    await expect(save).toBeDisabled();
    await expect(select).toHaveValue(to);
    const done = Date.now();
    await dialog.getByRole('button', { name: SETTINGS.close, exact: true }).click();
    await expect(dialog).toHaveCount(0);
    return { from, to: done };
}

// --- A trial: the page opened with the person's own choices, the change made while it shows the field pending ---

export const FILTER = 'score >= 0';  // every sample: an applied filter that leaves the grid as it is

export interface Trial {
    id: number;
    field: string;
    ui?: 'number' | 'datetime';  // the page's own type change, from text to this
    // Sections the person had collapsed on this dataset before (remembered by this browser): the page opens with them
    // so.
    collapsed?: string[];
    // The type change is a job (a dataset above the inline size): its end makes the page ask for every view again
    // once its job history reads it. That reading is brought forward, and the precondition is that its asking too
    // showed the field pending, so that nothing but the marker is left to make the page follow.
    jobEnd?: boolean;
    write?: () => Promise<unknown>;  // a write from the API
    bare?: boolean;  // the filter only: no section choice, no selection, no open sample
    opened: (page: Page) => Promise<void>;  // after the page is loaded: until it shows the dataset
    choose: (page: Page) => Promise<Record<string, string>>;  // the person's own section choice: the toggles kept
}

export interface Started { seen: Seen; from: number; save?: { from: number; to: number }; kept: Kept }

/** Attempts on fresh datasets (or fresh fields) until one had its precondition; fails with "precondition" when none
 * had. `attempt` returns the precondition it missed, or null when it ran. */
export async function withAttempts(what: string, attempts: number, attempt: (n: number) => Promise<string | null>) {
    const missed: string[] = [];
    for (let n = 1; n <= attempts; n++) {
        const miss = await attempt(n);
        if (miss === null) return;
        console.log(`G32SPEC precondition missed (${what}), attempt ${n}: ${miss}`);
        missed.push(`attempt ${n}: ${miss}`);
    }
    throw new Error(`precondition: ${what}, in none of ${attempts} attempts: ${missed.join('; ')}`);
}

export const describeAskings = (accounting: Accounting) => JSON.stringify(accounting);

/** The page opened with the person's own choices (a filter applied, a section choice, one sample selected, a sample
 * open), then the change made while the page shows the field pending. Returns what a trial goes on from, or the
 * precondition it missed. Playwright's clock (installed by the test) brings the poll forward after an API write. */
export async function start(page: Page, cookie: string, trial: Trial): Promise<Started | string> {
    // The page of an attempt before, on the same dataset in the large spec, goes first: a request it sends as this one
    // is opened is cut without a word, and would be waited for as this page's (allSettled).
    await page.goto('about:blank');
    const seen = watch(page, trial.id);
    if (trial.collapsed) {
        const collapsed = { key: COLLAPSED_KEY(trial.id), names: trial.collapsed };
        await page.addInitScript(({ key, names }) => {
            if (window.localStorage.getItem(key) === null) window.localStorage.setItem(key, JSON.stringify(names));
        }, collapsed);
    }
    await page.goto(`/datasets/${trial.id}?q=${encodeURIComponent(FILTER)}`);
    await expect(page.getByTestId(IDS.sidebar)).toBeVisible({ timeout: 60_000 });
    await trial.opened(page);
    await expect(page.getByTestId(IDS.chip)).toHaveCount(1);
    const kept: Kept = { sampleHeading: '', expanded: {} };
    if (!trial.bare) {
        kept.expanded = await trial.choose(page);
        await selectFirst(page);
    }
    await allSettled(seen);
    await polls(seen, Date.now(), 1);
    if (trial.ui) {
        const from = Date.now();
        const save = await changeTypeInSettings(page, trial.field, trial.ui);
        // What the page shows once saved: the last of its answers within the Save.
        const answer = sidebarAsked(seen, save.from).filter(one => one.entries && one.at <= save.to).at(-1);
        if (!answer) return 'the page made no sidebar fields request at Save';
        const shown = stateOf(entryOf(answer.entries, trial.field));
        if (shown !== 'pending') return `the page's answer at Save showed ${trial.field} ${shown}`;
        if (trial.jobEnd) {
            // The page's job history, now rather than at its next idle reading (up to 30 s on): it reads the type
            // change job's end and asks for every view again.
            await page.clock.runFor(HISTORY);
            try {
                await expect.poll(() => seen.histories.some(history => history.ended && history.at >= save.from), { timeout: 60_000 }).toBe(true);
            } catch {
                return "the page's job history named no end of the type change's job";
            }
            const ended = seen.histories.find(history => history.ended && history.at >= save.from)!.at;
            const refreshed = await firstSidebarAnswer(seen, ended);
            if (!refreshed) return "the page made no sidebar fields request at the type change job's end";
            const then = stateOf(entryOf(refreshed.entries, trial.field));
            if (then !== 'pending') return `the page's answer at the type change job's end showed ${trial.field} ${then}`;
        }
        // The sample is opened before the page can learn of any run: its jobs poll is held from here until the
        // sample is open (whenever the server counts the field meanwhile, the page follows at its first poll after).
        const release = await holdPolls(page, trial.id);
        try {
            if (!trial.bare) kept.sampleHeading = await openSecond(page);
            const section = page.getByTestId(IDS.sidebar).getByTestId(IDS.section(trial.field));
            await expect(section.getByTestId(IDS.pending), 'the page shows the field pending, its polls held').toHaveCount(1);
        } finally {
            await release();
        }
        return { seen, from, save, kept };
    }
    if (!trial.bare) kept.sampleHeading = await openSecond(page);
    await allSettled(seen);
    const from = Date.now();
    const told = await changeAndTell(page, trial.id, trial.field, lastQuestion(seen), trial.write!);
    if (told.state !== 'pending') return `the server's answer right after the write showed ${trial.field} ${told.state}`;
    await page.clock.runFor(POLL);  // the page's next poll, now: it asks for the new field at once
    const answer = await firstSidebarAnswer(seen, from);
    if (!answer) return 'the page made no sidebar fields request after the write';
    const shown = stateOf(entryOf(answer.entries, trial.field));
    if (shown !== 'pending') return `the page's first answer after the write showed ${trial.field} ${shown}`;
    return { seen, from, kept };
}

/** The page's jobs polls of dataset `id` held (sent, not answered) until the returned function is called; then they go on
 * to the server, and the page polls as before. */
export async function holdPolls(page: Page, id: number): Promise<() => Promise<void>> {
    let open!: () => void;
    const gate = new Promise<void>(resolve => { open = resolve; });
    const pattern = new RegExp(`/api/datasets/${id}/jobs/active(\\?|$)`);
    const handler = async (route: Route) => {
        await gate;
        await route.fallback().catch(() => undefined);  // the page may have given it up meanwhile
    };
    await page.route(pattern, handler);
    return async () => {
        open();
        await page.unroute(pattern, handler);
    };
}

// --- The small datasets ---

export type Sample = { filepath: string; metadata: Record<string, unknown> };
export interface Small { id: number; ids: number[]; samples: Sample[]; wide: string[] }

// The page's own type change is placed before the run that counts the field (no polling page learns of a run before
// the Save's answer): its dataset also has WIDE_SMALL number fields whose names sort before every other field's, so
// that any statistics run of it, which publishes every field one by one in name order, publishes for seconds before it
// reaches the changed field; the person had them collapsed (Trial.collapsed), so the page stays as light as with three.
export const WIDE_SMALL = 600;

/** Three samples (a number, a text, a text of a number, a text of a datetime), with `extra` fields and `wide` wide
 * number fields, counted, nothing running. */
export async function smallDataset(cookie: string, label: string, options: { extra?: (index: number) => Record<string, unknown>; wide?: number } = {}): Promise<Small> {
    const stamp = `${label}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const id = await newDataset(cookie, `g32-spec-${stamp}`);
    const wide = Array.from({ length: options.wide ?? 0 }, (_, k) => `a${String(k).padStart(4, '0')}`);
    const samples = [0, 1, 2].map(index => ({
        filepath: `g32-spec-${stamp}-${index}.jpg`,
        metadata: {
            score: index + 1,
            note: ['alpha', 'beta', 'gamma'][index],
            code: String(4 + 8 * index),
            when: `2024-03-0${5 + index}T10:00:00Z`,
            ...Object.fromEntries(wide.map((name, k) => [name, k + index])),
            ...(options.extra?.(index) ?? {}),
        },
    }));
    const ids = await write(cookie, id, { samples, field_types: { code: 'string', when: 'string' } });
    await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
    await quiet(cookie, id);
    return { id, ids, samples, wide };
}

export interface Change {
    title: string;
    field: string;
    ui?: 'number' | 'datetime';
    write?: (cookie: string, small: Small) => Promise<unknown>;
}

export const CHANGES: Change[] = [
    { title: "the page's own type change, text to number", field: 'code', ui: 'number' },
    { title: "the page's own type change, text to datetime", field: 'when', ui: 'datetime' },
    {
        title: 'a PATCH of a new number field from the API',
        field: 'fresh',
        write: (cookie, small) => patchSample(cookie, small.id, small.ids[0], { fresh: 3.5 }),
    },
    {
        title: 'a bulk set of a new number field from the API',
        field: 'fresh',
        write: (cookie, small) => bulkSet(cookie, small.id, small.ids.slice(0, 2), { fresh: 2 }),
    },
    {
        title: 'an update-mode write bringing a new number field',
        field: 'fresh',
        write: (cookie, small) => write(cookie, small.id, {
            samples: [{ ...small.samples[0], metadata: { ...small.samples[0].metadata, fresh: 7 } }],
            on_duplicate: 'update',
        }),
    },
];

/** The dataset of a trial of `change`: with the wide fields for the page's own type change. */
export const smallFor = (cookie: string, label: string, change: Change) => smallDataset(cookie, label, { wide: change.ui ? WIDE_SMALL : 0 });

/** The trial of `change` on `small`: the page shows three samples; the person closes the note section and leaves
 * score open (every section opens expanded on a small dataset), the wide fields collapsed from before. */
export function smallTrial(cookie: string, small: Small, change: Change, bare = false): Trial {
    return {
        id: small.id,
        field: change.field,
        ui: change.ui,
        collapsed: small.wide.length ? small.wide : undefined,
        write: change.write && (() => change.write!(cookie, small)),
        bare,
        opened: page => expectTotal(page, 3),
        choose: async page => {
            await setSection(page, 'score', 'true');
            await setSection(page, 'note', 'false');
            return { note: 'false', score: 'true' };
        },
    };
}

/** Rule 1: within one poll of the counting run's end (`since`, read from the API) the page shows the field as the
 * server does, its section open (`expanded`) or closed. */
export async function expectFollowed(page: Page, started: Started, field: string, since: number, expanded: boolean, server: string, rule = 'rule 1') {
    const { seen, from, save } = started;
    try {
        await expectCountedSection(page, field, expanded, Math.max(1_000, since + POLL + FOLLOW - Date.now()), `${rule}: ${field}`);
    } catch (error) {
        throw new Error(`${rule}: one poll after the run that counted ${field} ended, the page does not show it counted `
            + `(the server: ${server}); its askings since the change: ${describeAskings(account(seen, from, Date.now(), save))}\n${error}`);
    }
    const last = sidebarAsked(seen, from).filter(one => one.entries).at(-1);
    expect(stateOf(entryOf(last?.entries, field)), `${rule}: the page's last answer gives ${field} as the server does`).toBe(server);
}

/** Rule 4: the page's fields requests are those the rules allow. At least one marker asking when `due` (the counting
 * run ended while the page showed the field pending, and nothing else made it follow); none unexplained under the
 * production build, so no more marker askings than allowances (one per polled marker while pending is shown): an
 * asking again for a marker already asked for, or with nothing pending, has no reason. An allowance the page did not
 * need (a fields answer already in flight brought the new marker) is not owed. */
export function expectAllowed(accounting: Accounting, field: string, due = true) {
    console.log(`G32SPEC accounting ${field}: ${describeAskings(accounting)}`);
    test.info().annotations.push({ type: 'askings', description: describeAskings(accounting) });
    if (due) {
        expect(accounting.markerAskings, `rule 4: the run that counted ${field} ended while the page showed it pending, and `
            + `the page did not ask for its marker; the polls carried ${JSON.stringify(accounting.polled)}: ${describeAskings(accounting)}`)
            .toBeGreaterThanOrEqual(1);
    }
    if (PRODUCTION_BUILD) {
        expect(accounting.reasons.unexplained ?? 0, `rule 4: field requests no rule allows: ${describeAskings(accounting)}`).toBe(0);
    }
}

/** Rule 4's "none after": three polls after the answer that showed the field counted, no sidebar fields request (but
 * after a load of the page by `next dev`'s router). */
export async function expectNoneAfter(seen: Seen, from: number, field: string) {
    const followed = sidebarAsked(seen, from).find(one => one.entries && stateOf(entryOf(one.entries, field)).includes('..'));
    expect(followed, `the page never received ${field} counted`).toBeTruthy();
    const after = followed!.answeredAt!;
    await polls(seen, after, 3);
    const more = sidebarAsked(seen, after).filter(one => !seen.loads.some(at => at > after && at < one.at));
    expect(more.map(one => new Date(one.at).toISOString()), `rule 4: field requests after the page followed ${field}`).toEqual([]);
}

/** A section's toggle, after the person clicked it to `expanded`. */
export async function setSection(page: Page, name: string, expanded: 'true' | 'false') {
    const toggle = fieldToggle(page, name);
    await expect(toggle).toBeVisible({ timeout: 20_000 });
    if (await toggle.getAttribute('aria-expanded') !== expanded) await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', expanded);
}

// --- (D3) A field pending before the dataset's first-ever statistics run ---

// The first write brings WIDE number fields beside score, note and FIRST_FIELD, so that the first run, which publishes
// every field one by one, is not over before the test has asked the page's question, right after the write
// (openBeforeFirstRun); FIRST_FIELD sorts after them, so it is published last.
export const WIDE = 1_200;
export const FIRST_FIELD = 'zz_fresh';

export interface FirstEver { seen: Seen; answer: Asked }

/**
 * A new dataset whose first write (update mode) leaves FIRST_FIELD pending, and the page opened on it, told the dataset
 * is large (asLargeDataset: its thousand sections start collapsed). `made` is told the dataset's id at once, so the
 * caller removes it whatever happens. Returns what a trial goes on from, or the precondition it missed: the page's
 * first fields answer shows FIRST_FIELD pending, and no statistics run of the dataset had finished when the server gave
 * that answer (from the job history; a run that finished while the answer was on its way counts as before it, so a miss
 * is never taken for a hit). The answer is the server's to the page's question asked right after the write
 * (changeAndTell), so it does not hang on how long the page takes to open. The run itself is not held (the spec's note
 * says why a browser test cannot), so a trial whose first run finished before that answer is a miss.
 */
export async function openBeforeFirstRun(page: Page, cookie: string, label: string, made: (id: number) => void): Promise<FirstEver | string> {
    // The page's question, read where it asks the same one: on the shared fixture dataset, under the same filter.
    const shared = watch(page, readState().datasetId);
    await page.goto(`/datasets/${shared.id}?q=${encodeURIComponent(FILTER)}`);
    if (!await firstSidebarAnswer(shared, 0)) return 'the page made no sidebar fields request on the shared dataset';
    const question = lastQuestion(shared);

    const stamp = `${label}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const created = Date.now();
    const id = await newDataset(cookie, `g32-spec-${stamp}`);
    made(id);
    const wide = Object.fromEntries(Array.from({ length: WIDE }, (_, k) => [`w${String(k).padStart(4, '0')}`, k]));
    const samples = Array.from({ length: 10 }, (_, index) => ({
        filepath: `g32-spec-${stamp}-${index}.jpg`,
        metadata: { score: index + 1, note: 'alpha', [FIRST_FIELD]: 3 + index, ...wide },
    }));
    const told = await changeAndTell(page, id, FIRST_FIELD, question, () => write(cookie, id, { samples, on_duplicate: 'update' }));
    await asLargeDataset(page, id);
    const seen = watch(page, id);
    await page.goto(`/datasets/${id}?q=${encodeURIComponent(FILTER)}`);
    await expect(page.getByTestId(IDS.sidebar)).toBeVisible({ timeout: 60_000 });
    const answer = await firstSidebarAnswer(seen, 0);
    const runs = await statisticsRuns(cookie, id);
    const since = (at?: string | null) => (at ? `+${Date.parse(at) - created}` : '-');
    console.log(`G32SPEC first-ever ${stamp}: written and asked +${told.at - created} ms, the page answered `
        + `${answer?.answeredAt ? `+${answer.answeredAt - created}` : 'none'} ms, statistics runs (started, finished, `
        + `state) ${JSON.stringify(runs.map(run => [since(run.started_at), since(run.finished_at), run.state]))}`);
    if (!answer) return 'the page made no sidebar fields request';
    const shown = stateOf(entryOf(answer.entries, FIRST_FIELD));
    if (shown !== 'pending') return `the page's first answer showed ${FIRST_FIELD} ${shown}`;
    const before = runs.filter(run => run.state === 'succeeded' && run.finished_at
        && Date.parse(run.finished_at) < told.at).length;
    if (before > 0) return `${before} run(s) had finished before the answer the page was given first`;
    return { seen, answer };
}

// --- The large spec's one dataset ---

/** Every dataset whose name starts with `prefix` but not with `keep`, removed: what a run that was stopped, or whose last
 * test never began, left (the dataset of an earlier Playwright run against the same server). */
export async function removeLeftovers(cookie: string, prefix: string, keep: string) {
    const listed = await apiFetch(cookie, '/datasets') as Array<{ id: number; name: string }>;
    for (const dataset of listed.filter(each => each.name.startsWith(prefix) && !each.name.startsWith(keep))) {
        console.log(`G32SPEC removing a leftover large dataset: ${dataset.name} (${dataset.id})`);
        await removeDataset(cookie, dataset.id, 600_000).catch(error => {
            // One listed while its deletion was ending is gone by the time it is deleted again.
            if (!String(error).includes(`DELETE /datasets/${dataset.id} -> 404`)) throw error;
        });
    }
}
