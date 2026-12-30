import { execFileSync } from 'node:child_process';
import { test, expect, type APIResponse, type Page, type Request, type Route } from '@playwright/test';
import { AUTH_STATE, asLargeDataset, expandField, expectTotal, fieldToggle } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait, promoteField } from './api';
import { openSettings } from './access-helpers';
import { ROOT, backendPython, e2eDatabaseUrl } from './regions-fixture';

// Piece g26: an open page follows when a field's kind changes. Written from the contract, not from the code.
//
// The server's fields digest comes with every active-jobs poll (`fields_digest`, every 5 s while the page is visible)
// and with every fields answer (the X-Fields-Digest header of POST /field-stats). When the poll's differs from the
// digest of the sidebar's own fields answer, the page asks again for the sidebar's fields, the opened sections' facets
// and, when it is open, the dataset settings' field list, and nothing else (rule 6), at most once for each new digest
// (rule 9); while nothing changes it asks for nothing new (rule 10), and what the user has open stays (rule 11).
//
// Two kinds of tests:
// - The trials of the first round (A, B, C), rule 10's quiet ingest and rule 11, on real data: the server's own
//   digests, the page watched through its requests and what it shows. The page has to follow within FOLLOW of the
//   moment the server's own fields answer holds the new kind (one poll and the fields answer, with room). Trial B
//   makes its overlay records short itself.
// - Rules 6 and 9 with digests the test chooses (the "page" unit tests of the contract's section 4, held here because
//   a unit test would have to name how the page keeps its reference digest, which is the builder's choice): the test
//   answers the poll's `fields_digest` and the fields answers' X-Fields-Digest itself, over the real answers.
//
// The chosen-digest tests also hold rule 6's missing digest (an answer without one is not compared) and rule 9's
// forgetting when a sidebar answer agrees with the poll, with the polls' answers held so no agreeing poll comes first.
//
// Nothing here needs the map or a Mapbox token. Requests are counted exactly under the production build
// (FRIDGE_E2E_PRODUCTION_BUILD=1); under `next dev`, whose Strict Mode mounts twice, a request the page gave up itself
// before any answer came is not counted. The one fixed wait is rule 10's 20 s.
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'parallel' });

const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';
const POLL = 5_000;  // the active-jobs poll's interval
const FOLLOW = 15_000;  // the bound on a follow (section 4)
const QUIET = 20_000;  // rule 10's one fixed wait

type Entry = { name: string; type: string };
/** A field's expected kind in a fields answer: its type(s) joined with '+', or LISTED for "listed, of any type". */
const LISTED = 'listed';
type Kinds = Record<string, string | null>;

interface Asked {
    at: number;
    request: Request;
    facet: boolean;  // a facet request (it names `fields`)
    filtered: boolean;  // it sends filters: the sidebar's under a filter (the settings' list sends none)
    fields: string[];
    settled: boolean;
    givenUp: boolean;
    answeredAt?: number;
    answer?: Entry[];
}

interface Seen {
    asked: Asked[];
    polls: number[];  // when each active-jobs answer came
    reads: { at: number; what: string }[];  // the grid's samples and counts, the map, the embeddings
}

/** What the page asks of dataset `id`: its fields requests (with the sidebar's answers), its polls, and its reads. */
function watch(page: Page, id: number): Seen {
    const seen: Seen = { asked: [], polls: [], reads: [] };
    const prefix = `/api/datasets/${id}/`;
    const own = (request: Request) => new URL(request.url()).pathname.startsWith(prefix);
    const rest = (request: Request) => new URL(request.url()).pathname.slice(prefix.length);
    page.on('request', request => {
        if (!own(request)) return;
        if (request.method() === 'POST' && rest(request) === 'field-stats') {
            const body = (request.postDataJSON() ?? {}) as { fields?: unknown; filters?: unknown };
            const fields = Array.isArray(body.fields) ? body.fields.map(String) : [];
            seen.asked.push({
                at: Date.now(), request, facet: Array.isArray(body.fields), filtered: body.filters != null, fields, settled: false, givenUp: false,
            });
        } else if (/^(samples\/query|map_|embeddings)/.test(rest(request))) {
            seen.reads.push({ at: Date.now(), what: `${request.method()} ${rest(request)}` });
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
        if (!own(request)) return;
        if (request.method() === 'GET' && rest(request) === 'jobs/active') seen.polls.push(Date.now());
        const one = seen.asked.find(each => each.request === request);
        if (!one) return;
        one.answeredAt = Date.now();
        try {
            if (!one.facet && response.ok()) one.answer = await response.json() as Entry[];
        } catch {
            // The page gave the request up while its answer was read.
        }
        one.settled = true;
    });
    return seen;
}

/** The page's askings: under `next dev`, not the ones it gave up itself before any answer came (Strict Mode). */
function counted(asked: Asked[]): Asked[] {
    return asked.filter(one => PRODUCTION_BUILD || !one.givenUp);
}
/** The page's requests for a list of fields (the sidebar's, or the settings') asked after `since`. */
function fieldsAsked(seen: Seen, since: number, which: (one: Asked) => boolean = () => true): Asked[] {
    return counted(seen.asked.filter(one => !one.facet && one.at > since && which(one)));
}
const sidebar = (one: Asked) => one.filtered;
const settings = (one: Asked) => !one.filtered;

function kindsOf(entries: Entry[] | undefined, expected: Kinds): Kinds {
    const kinds: Kinds = {};
    for (const [name, want] of Object.entries(expected)) {
        const types = (entries ?? []).filter(entry => entry.name === name).map(entry => entry.type).sort();
        kinds[name] = types.length === 0 ? null : want === LISTED ? LISTED : types.join('+');
    }
    return kinds;
}

async function serverKinds(cookie: string, id: number, expected: Kinds): Promise<Kinds> {
    const entries = await apiFetch(cookie, `/datasets/${id}/field-stats`, { method: 'POST', body: JSON.stringify({ lightning_mode: true }) });
    return kindsOf(entries as Entry[], expected);
}

async function activeKinds(cookie: string, id: number): Promise<string[]> {
    const active = await apiFetch(cookie, `/datasets/${id}/jobs/active`);
    return [...active.running, ...active.resuming, ...active.waiting].map((job: { kind: string }) => job.kind);
}

/** Until the server's own fields answer holds `expected` and no statistics run is queued or running. Returns then. */
async function serverHolds(cookie: string, id: number, expected: Kinds): Promise<number> {
    await expect.poll(async () => {
        if ((await activeKinds(cookie, id)).includes('statistics')) return 'statistics still running';
        return serverKinds(cookie, id, expected);
    }, { timeout: 120_000, intervals: [500], message: "the server's own fields answer never held the new kinds" }).toEqual(expected);
    return Date.now();
}

/** The page followed: a fields answer it asked for itself after `since` holds `expected`, within FOLLOW of `from`. */
async function pageFollows(seen: Seen, since: number, from: number, expected: Kinds) {
    await expect.poll(() => {
        const last = fieldsAsked(seen, since).filter(one => one.answer).at(-1);
        return last ? kindsOf(last.answer, expected) : 'the page has not asked for its fields since';
    }, {
        timeout: Math.max(1_000, from + FOLLOW - Date.now()),
        message: `the page did not follow within ${FOLLOW / 1000} s of the server's change`,
    }).toEqual(expected);
}

/** Until every fields request the page made has its answer (or was given up). */
async function allSettled(seen: Seen) {
    await expect.poll(() => seen.asked.filter(one => !one.settled).length, { timeout: 30_000 }).toBe(0);
}

/** Until `count` more polls have been answered after `since`. */
async function polls(seen: Seen, since: number, count: number) {
    await expect.poll(() => seen.polls.filter(at => at > since).length, { timeout: count * POLL + 15_000 }).toBeGreaterThanOrEqual(count);
}

/** The page's first fields answer: when it was asked for. */
async function opened(page: Page, seen: Seen, path: string): Promise<Asked> {
    await page.goto(path);
    await expect(page.getByTestId('panel-filters')).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => fieldsAsked(seen, 0).filter(one => one.answer).length, { timeout: 30_000 }).toBeGreaterThan(0);
    return fieldsAsked(seen, 0).filter(one => one.answer)[0];
}

async function quiet(cookie: string, id: number) {
    await expect.poll(() => activeKinds(cookie, id), { timeout: 120_000, intervals: [250] }).toEqual([]);
}

async function newDataset(cookie: string, name: string): Promise<number> {
    return (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name }) })).id;
}

async function write(cookie: string, id: number, body: Record<string, unknown>) {
    return apiFetch(cookie, `/datasets/${id}/samples`, { method: 'POST', body: JSON.stringify(body) });
}

const overlayRow = (page: Page, name: string) => page.getByTestId('panel-filters').locator(`label[title="${name}"]`);

// The fields of the first round's trials: class probabilities, a list of boxes, a list of masks, a text, a number.
function overlaySamples(trial: string, stamp: number, changes: Record<string, unknown> = {}) {
    const common = (letter: string) => ({
        weeds: { type: 'class_probabilities', probPath: `g26-probs-${trial}-${letter}-${stamp}.png`, classes: 2 },
        boxes: [{ label: 'car', bbox: [0.1, 0.1, 0.3, 0.3] }],
        segs: [{ label: 'leaf', maskPath: `g26-mask-${trial}-${letter}-${stamp}.png` }],
    });
    return [
        { filepath: `g26-${trial}-a-${stamp}.jpg`, metadata: { ...common('a'), note: 'alpha', score: 1.5, ...changes } },
        { filepath: `g26-${trial}-b-${stamp}.jpg`, metadata: { ...common('b'), note: 'beta', score: 3, ...changes } },
    ];
}
const OVERLAYS: Kinds = { weeds: 'class_probabilities', boxes: 'detections', segs: 'masks' };

test('trial A: samples with new fields written from elsewhere are listed on an open page without a reload', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await newDataset(cookie, `g26-spec-a-${stamp}`);
    try {
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}`);
        const cells = page.getByTestId('grid-cell');
        const total = page.getByTestId('total-samples');
        const gridBefore = { cells: await cells.count(), total: await total.count() ? await total.textContent() : null };

        const since = Date.now();
        await write(cookie, id, { samples: overlaySamples('a', stamp) });
        const expected: Kinds = { ...OVERLAYS, note: LISTED, score: LISTED };
        const from = await serverHolds(cookie, id, expected);
        await pageFollows(seen, since, from, expected);
        for (const name of ['note', 'score']) await expect(page.getByTestId(`field-section-${name}`)).toBeVisible();
        for (const name of Object.keys(OVERLAYS)) await expect(overlayRow(page, name)).toBeVisible();

        // Recorded, not asserted: an open page does not follow samples written elsewhere (section 3).
        const gridAfter = { cells: await cells.count(), total: await total.count() ? await total.textContent() : null };
        const grid = { before: gridBefore, after: gridAfter, readsSinceWrite: seen.reads.filter(read => read.at > since).map(read => read.what) };
        test.info().annotations.push({ type: 'grid', description: JSON.stringify(grid) });
        console.log(`G26SPEC trial A grid ${JSON.stringify(grid)}`);
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

// The record each of these fields is in once counted (backend/label_fields.py).
const IN_RECORD = { __probability_fields__: 'weeds', __detection_fields__: 'boxes', __mask_overlay_fields__: 'segs' };

// Takes the fields out of their overlay records, in one transaction: unless each was in its own, it writes nothing. No
// write and no route leaves a record short, so, like stored-values.ts, it runs the backend's own Python with the e2e
// database, and writes only after finding the spec's dataset by its name and id there, so never elsewhere.
// stdin: {"dataset": id, "name": its name, "records": {record: field}}.
const TAKE_OUT = `
import asyncio, json, sys
import asyncpg
from backend.database import DATABASE_URL

async def main():
    request = json.load(sys.stdin)
    connection = await asyncpg.connect(DATABASE_URL, timeout=5)
    try:
        async with connection.transaction():
            if await connection.fetchval('SELECT id FROM datasets WHERE name = $1', request['name']) != request['dataset']:
                sys.exit("The backend command's database is not the one the e2e API serves: set DATABASE_URL to it")
            status = await connection.execute(
                """UPDATE dataset_field_stats SET unique_values = array_remove(unique_values, held.field)
                   FROM jsonb_each_text($2::jsonb) AS held(record, field)
                   WHERE dataset_id = $1 AND field_name = held.record AND held.field = ANY(unique_values)""",
                request['dataset'],
                json.dumps(request['records']),
            )
            if int(status.split()[-1]) != len(request['records']):
                sys.exit(f"{status.split()[-1]} of {len(request['records'])} overlay records held their field")
    finally:
        await connection.close()

asyncio.run(main())
`;

function takeOutOfRecords(id: number, name: string) {
    const python = backendPython();
    if (!python) throw new Error('No Python environment with the backend found (VIRTUAL_ENV, .venv-e2e or .venv at the repository root)');
    const databaseUrl = e2eDatabaseUrl();
    try {
        execFileSync(python, ['-c', TAKE_OUT], {
            cwd: ROOT,
            env: databaseUrl ? { ...process.env, DATABASE_URL: databaseUrl } : process.env,
            input: JSON.stringify({ dataset: id, name, records: IN_RECORD }),
            encoding: 'utf8',
            stdio: 'pipe',
            timeout: 30_000,
        });
    } catch (error) {
        throw new Error(`Could not make the overlay records short: ${(error as { stderr?: string }).stderr || error}`);
    }
}

test('trial B: a page opened while the overlay records lack its fields gets their Overlays rows when they are counted', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const name = `g26-spec-b-${stamp}`;
    const id = await newDataset(cookie, name);
    try {
        await write(cookie, id, { samples: overlaySamples('b', stamp) });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await quiet(cookie, id);  // everything is counted: the next run is the one asked for below
        takeOutOfRecords(id, name);

        const seen = watch(page, id);
        const start = await opened(page, seen, `/datasets/${id}`);
        const told = kindsOf(start.answer, OVERLAYS);
        expect(told, 'the page is told of no overlay').toEqual({ weeds: 'object', boxes: 'list', segs: 'list' });
        await expect(page.getByTestId('field-section-note')).toBeVisible();
        for (const field of Object.keys(OVERLAYS)) await expect(overlayRow(page, field)).toHaveCount(0);
        console.log(`G26SPEC trial B opened ${JSON.stringify({ told })}`);

        const since = Date.now();
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        const from = await serverHolds(cookie, id, OVERLAYS);
        await pageFollows(seen, since, from, OVERLAYS);
        for (const field of Object.keys(OVERLAYS)) await expect(overlayRow(page, field)).toBeVisible();
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('trial C: a kind the statistics take away reaches an open page without a reload', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await newDataset(cookie, `g26-spec-c-${stamp}`);
    try {
        await write(cookie, id, { samples: overlaySamples('c', stamp) });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await quiet(cookie, id);
        const seen = watch(page, id);
        const start = await opened(page, seen, `/datasets/${id}`);
        expect(kindsOf(start.answer, { weeds: 'class_probabilities' })).toEqual({ weeds: 'class_probabilities' });
        await expect(overlayRow(page, 'weeds')).toBeVisible();

        const since = Date.now();
        await write(cookie, id, { samples: overlaySamples('c', stamp, { weeds: { label: 'weed' } }), on_duplicate: 'update' });
        const expected: Kinds = { weeds: 'classification' };
        const from = await serverHolds(cookie, id, expected);
        await pageFollows(seen, since, from, expected);
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('rule 10: values-only and update-mode writes and the statistics ends after them ask for no fields', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await newDataset(cookie, `g26-spec-quiet-${stamp}`);
    // Every list kind: a list kept in a column of its own, a list of texts, a list of boxes; and tags.
    const listed = (prefix: string, index: number, version: number) => ({
        filepath: `g26-quiet-${prefix}-${index}-${stamp}.jpg`,
        tags: version ? ['checked'] : ['seen', `t${index}`],
        array_fields: { keywords: [version ? 'muddy' : `k${index}`] },
        metadata: {
            note: ['alpha', 'beta', 'gamma'][(index + version) % 3],
            score: index + version * 10,
            kw: [version ? 'green' : `w${index}`],
            boxes: [{ label: version ? 'truck' : 'car', bbox: [0.1, 0.1, 0.3, 0.3] }],
        },
    });
    try {
        await apiFetch(cookie, `/datasets/${id}/array-fields`, { method: 'POST', body: JSON.stringify({ field_name: 'keywords' }) });
        await write(cookie, id, { samples: [0, 1, 2].map(index => listed('first', index, 0)) });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await quiet(cookie, id);
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}`);
        await allSettled(seen);
        const from = Date.now();

        await write(cookie, id, { samples: [3, 4].map(index => listed('more', index, 0)) });
        await write(cookie, id, { samples: [0, 1, 2].map(index => listed('first', index, 1)), on_duplicate: 'update', replace_tags: true });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await page.waitForTimeout(QUIET);
        const asked = counted(seen.asked.filter(one => one.at > from));
        expect(asked.map(one => `${one.facet ? 'facet' : 'fields'} ${one.fields.join(',')}`)).toEqual([]);
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('rule 11: an opened section and an active filter are still there after the page followed', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await newDataset(cookie, `g26-spec-kept-${stamp}`);
    try {
        const samples = [1, 2, 3].map(score => ({ filepath: `g26-kept-${score}-${stamp}.jpg`, metadata: { note: `n${score}`, score } }));
        await write(cookie, id, { samples });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await quiet(cookie, id);
        await asLargeDataset(page, id);  // sections start collapsed: the one open is the one the user opened
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}?q=${encodeURIComponent('score >= 2')}`);
        await expectTotal(page, 2);
        const chips = page.getByTestId('query-stage-chip');
        await expect(chips).toHaveCount(1);
        await expandField(page, 'note');
        await expect(page.getByTestId('field-section-extra')).toHaveCount(0);

        const since = Date.now();
        // A sample the filter leaves out, with a new field: the grid's count is the same whether it is asked or not.
        await write(cookie, id, { samples: [{ filepath: `g26-kept-new-${stamp}.jpg`, metadata: { note: 'n0', score: 0, extra: 7 } }] });
        const expected: Kinds = { extra: LISTED };
        const from = await serverHolds(cookie, id, expected);
        await pageFollows(seen, since, from, expected);
        await expect(page.getByTestId('field-section-extra')).toBeVisible();

        await expect(fieldToggle(page, 'note')).toHaveAttribute('aria-expanded', 'true');
        await expect(chips).toHaveCount(1);
        await expect(chips.first()).toContainText('score');
        await expect(page.getByTestId('field-section-score')).toHaveAttribute('data-filtered', 'true');
        await expectTotal(page, 2);
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

// --- Rules 6 and 9 with digests the test chooses ---

/** A digest the test gives, or null: the answer carries none (no `fields_digest` key, no X-Fields-Digest header). */
interface Digests { poll: string | null; sidebar: string | null; other: string | null }

/** The poll's `fields_digest` and every fields answer's X-Fields-Digest, as `digests` says now: the sidebar's own
 * answer (it sends filters here) carries `sidebar`, a facet's and the settings' carry `other`. The answers are the
 * server's own otherwise. */
async function chooseDigests(page: Page, id: number, digests: Digests) {
    await page.route(new RegExp(`/api/datasets/${id}/jobs/active(\\?|$)`), async (route: Route) => {
        let response: APIResponse;
        try {
            response = await route.fetch();
        } catch {
            return route.abort().catch(() => undefined);  // the page gave the request up, or went
        }
        if (!response.ok()) return route.fulfill({ response }).catch(() => undefined);
        const json = { ...(await response.json()) };
        if (digests.poll === null) delete json.fields_digest;
        else json.fields_digest = digests.poll;
        await route.fulfill({ response, json }).catch(() => undefined);
    });
    await page.route(new RegExp(`/api/datasets/${id}/field-stats$`), async (route: Route) => {
        if (route.request().method() !== 'POST') return route.continue();
        const body = (route.request().postDataJSON() ?? {}) as { fields?: unknown; filters?: unknown };
        const digest = !Array.isArray(body.fields) && body.filters != null ? digests.sidebar : digests.other;
        let response: APIResponse;
        try {
            response = await route.fetch();
        } catch {
            return route.abort().catch(() => undefined);  // the page gave the request up, or went
        }
        const headers: Record<string, string> = Object.fromEntries(Object.entries(response.headers())
            .filter(([name]) => !['content-encoding', 'content-length', 'transfer-encoding', 'x-fields-digest'].includes(name.toLowerCase())));
        if (digest !== null) headers['x-fields-digest'] = digest;
        await route.fulfill({ status: response.status(), headers, body: await response.body() }).catch(() => undefined);
    });
}

/** A dataset of three samples, its statistics counted, nothing running; `score` indexed when `indexed`. */
async function smallDataset(cookie: string, name: string, indexed: boolean): Promise<number> {
    const id = await newDataset(cookie, name);
    const samples = [1, 2, 3].map(score => ({ filepath: `${name}-${score}.jpg`, metadata: { note: `n${score}`, score } }));
    await write(cookie, id, { samples });
    if (indexed) await promoteField(cookie, id, 'score');
    await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
    await quiet(cookie, id);
    return id;
}

const FILTERED = `?q=${encodeURIComponent('score >= 1')}`;

test("rule 6: a polled digest equal to the sidebar's asks for nothing; a facet's or the settings' digest is no reference", async ({ page }) => {
    test.setTimeout(240_000);
    const cookie = await adminLogin();
    const id = await smallDataset(cookie, `g26-spec-same-${Date.now()}`, true);
    try {
        await chooseDigests(page, id, { poll: 'g26-S', sidebar: 'g26-S', other: 'g26-F' });
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}${FILTERED}`);
        // An opened section's facet (score is indexed, so its range is asked for under a filter), then the settings.
        await expect.poll(() => seen.asked.some(one => one.facet && one.fields.includes('score') && one.settled)).toBe(true);
        await openSettings(page);
        await expect.poll(() => fieldsAsked(seen, 0, settings).some(one => one.settled)).toBe(true);
        // From the settings' request on: an asking its answer's digest caused would come after it.
        const from = fieldsAsked(seen, 0, settings)[0].at;
        await allSettled(seen);
        await polls(seen, Date.now(), 3);
        expect(counted(seen.asked.filter(one => one.at > from)).map(one => `${one.facet ? 'facet' : 'fields'} ${one.fields.join(',')}`)).toEqual([]);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('rule 6: a polled digest that differs asks once for the sidebar, its opened facets and the settings, and nothing else', async ({ page }) => {
    test.setTimeout(240_000);
    const cookie = await adminLogin();
    const id = await smallDataset(cookie, `g26-spec-differ-${Date.now()}`, true);
    try {
        const digests = { poll: 'g26-S', sidebar: 'g26-S', other: 'g26-S' };
        await chooseDigests(page, id, digests);
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}${FILTERED}`);
        await expect.poll(() => seen.asked.some(one => one.facet && one.fields.includes('score') && one.settled)).toBe(true);
        await openSettings(page);
        await expect.poll(() => fieldsAsked(seen, 0, settings).some(one => one.settled)).toBe(true);
        await allSettled(seen);
        await polls(seen, Date.now(), 1);

        // The server's digest changes: the poll and the answers after it carry the new one.
        const from = Date.now();
        Object.assign(digests, { poll: 'g26-T', sidebar: 'g26-T', other: 'g26-T' });
        await expect.poll(() => fieldsAsked(seen, from, sidebar).length, {
            timeout: POLL + FOLLOW, message: "the page did not ask again for the sidebar's fields",
        }).toBe(1);
        await expect.poll(() => fieldsAsked(seen, from, settings).length, { message: "the settings' field list" }).toBe(1);
        await expect.poll(() => counted(seen.asked.filter(one => one.facet && one.at > from && one.fields.includes('score'))).length, {
            message: "the opened section's facet",
        }).toBeGreaterThan(0);
        await allSettled(seen);
        await polls(seen, Date.now(), 2);
        expect(fieldsAsked(seen, from, sidebar).length).toBe(1);
        expect(fieldsAsked(seen, from, settings).length).toBe(1);
        expect(seen.reads.filter(read => read.at > from).map(read => read.what)).toEqual([]);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('rule 9: a disagreement that never ends costs one asking; a third digest one more; one acted on none; leaving forgets', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const id = await smallDataset(cookie, `g26-spec-once-${Date.now()}`, false);
    try {
        // Every fields answer carries S for good; the poll goes to P, to Q, back to P.
        const digests = { poll: 'g26-S', sidebar: 'g26-S', other: 'g26-S' };
        await chooseDigests(page, id, digests);
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}`);  // no filter: no facets, every fields request the sidebar's
        await allSettled(seen);
        await polls(seen, Date.now(), 1);

        const toP = Date.now();
        digests.poll = 'g26-P';
        await expect.poll(() => fieldsAsked(seen, toP).length, {
            timeout: POLL + FOLLOW, message: 'the page did not ask for its fields when the poll differed',
        }).toBe(1);
        await polls(seen, toP, 10);
        expect(fieldsAsked(seen, toP).length, 'ten polls of P against answers of S').toBe(1);

        const toQ = Date.now();
        digests.poll = 'g26-Q';
        await expect.poll(() => fieldsAsked(seen, toQ).length, {
            timeout: POLL + FOLLOW, message: 'the page did not ask for a digest it had not acted on',
        }).toBe(1);
        await polls(seen, toQ, 3);
        expect(fieldsAsked(seen, toQ).length, 'polls of Q against answers of S').toBe(1);

        const backToP = Date.now();
        digests.poll = 'g26-P';
        await polls(seen, backToP, 3);
        expect(fieldsAsked(seen, backToP).length, 'P again: already acted on').toBe(0);

        // Leaving the page forgets what it acted on: opened again, P against S is asked for once.
        const left = Date.now();
        await page.reload();
        await expect.poll(() => fieldsAsked(seen, left).filter(one => one.answer).length, { timeout: 30_000 }).toBeGreaterThan(0);
        const back = fieldsAsked(seen, left).filter(one => one.answer)[0];
        await expect.poll(() => fieldsAsked(seen, back.at).length, {
            timeout: POLL + FOLLOW, message: 'opened again, the page did not ask for P',
        }).toBe(1);
        await polls(seen, Date.now(), 2);
        expect(fieldsAsked(seen, back.at).length).toBe(1);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('rule 7 with rule 9: a digest that comes back after the answers agreed with another is followed each time', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const id = await smallDataset(cookie, `g26-spec-back-${Date.now()}`, false);
    try {
        // A field's kind changes, changes back, and changes again (promoted, demoted, promoted): the server's digest goes
        // S, T, S, T, and each answer agrees with the poll. Each change reaches the page (rule 7).
        const digests = { poll: 'g26-S', sidebar: 'g26-S', other: 'g26-S' };
        await chooseDigests(page, id, digests);
        const seen = watch(page, id);
        await opened(page, seen, `/datasets/${id}`);
        await allSettled(seen);
        await polls(seen, Date.now(), 1);
        const from = Date.now();
        for (const [step, digest] of ['g26-T', 'g26-S', 'g26-T'].entries()) {
            const asked = fieldsAsked(seen, from).length;
            Object.assign(digests, { poll: digest, sidebar: digest, other: digest });
            await expect.poll(() => fieldsAsked(seen, from).length, {
                timeout: POLL + FOLLOW, message: `change ${step + 1} (to ${digest}) did not reach the page`,
            }).toBe(asked + 1);
            await allSettled(seen);
            await polls(seen, Date.now(), 2);
            expect(fieldsAsked(seen, from).length, `change ${step + 1} (to ${digest}) was asked for more than once`).toBe(asked + 1);
        }
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

for (const [what, given] of [
    ['a poll answer without fields_digest against fields answers that carry one', { poll: null, sidebar: 'g26-S', other: 'g26-S' }],
    ['fields answers without X-Fields-Digest against a poll that carries one', { poll: 'g26-P', sidebar: null, other: null }],
] as const) {
    test(`rule 6: ${what} asks for nothing over three polls`, async ({ page }) => {
        test.setTimeout(240_000);
        const cookie = await adminLogin();
        const id = await smallDataset(cookie, `g26-spec-missing-${Date.now()}`, false);
        try {
            await chooseDigests(page, id, { ...given });
            const seen = watch(page, id);
            const start = await opened(page, seen, `/datasets/${id}`);
            await allSettled(seen);
            await polls(seen, Date.now(), 3);
            expect(counted(seen.asked.filter(one => one.at > start.at)).map(one => `${one.facet ? 'facet' : 'fields'} ${one.fields.join(',')}`)).toEqual([]);
        } finally {
            await page.unrouteAll({ behavior: 'ignoreErrors' });
            await deleteDatasetAndWait(cookie, id, 60_000);
        }
    });
}

/** A gate for the polls' answers: while it is shut, an answer waits at `pass()` until it is opened. */
interface PollGate { shut: boolean; close(): void; open(): void; pass(): Promise<void> }
function pollGate(): PollGate {
    let waiting: Array<() => void> = [];
    const gate: PollGate = {
        shut: false,
        close() {
            gate.shut = true;
        },
        open() {
            gate.shut = false;
            const go = waiting;
            waiting = [];
            go.forEach(resolve => resolve());
        },
        async pass() {
            while (gate.shut) await new Promise<void>(resolve => waiting.push(resolve));
        },
    };
    return gate;
}

test('rule 9: what the page remembers is forgotten when a sidebar answer agrees with the poll, before any poll does', async ({ page }) => {
    test.setTimeout(300_000);
    const cookie = await adminLogin();
    const id = await smallDataset(cookie, `g26-spec-forget-${Date.now()}`, false);
    // The test answers every poll and every fields answer itself, over the server's own: their digests; the `note`
    // field's description, as a mark of which answer the sidebar shows; and the polls, held from the page's asking until
    // the next change, so that no poll is answered between a sidebar answer and the change after it. Each change is
    // made as soon as the asking before it is answered and shown: agreement can only be noticed at the sidebar answer.
    const control = { poll: 'g26-S', answer: 'g26-S', note: 'g26 answer 0', shutOnAsking: false, gate: pollGate() };
    const answered: { at: number; digest: string }[] = [];
    try {
        await page.route(new RegExp(`/api/datasets/${id}/jobs/active(\\?|$)`), async (route: Route) => {
            let response: APIResponse;
            try {
                response = await route.fetch();
            } catch {
                return route.abort().catch(() => undefined);
            }
            const json = response.ok() ? { ...(await response.json()) } : null;
            await control.gate.pass();
            // Read and sent at once once through the gate: nothing comes between.
            const digest = control.poll;
            answered.push({ at: Date.now(), digest });
            const sent = json ? route.fulfill({ response, json: { ...json, fields_digest: digest } }) : route.fulfill({ response });
            await sent.catch(() => undefined);
        });
        await page.route(new RegExp(`/api/datasets/${id}/field-stats$`), async (route: Route) => {
            if (route.request().method() !== 'POST') return route.continue();
            if (control.shutOnAsking) {  // the page's asking: every poll is held from now until the next change
                control.shutOnAsking = false;
                control.gate.close();
            }
            const { answer, note } = control;
            let response: APIResponse;
            try {
                response = await route.fetch();
            } catch {
                return route.abort().catch(() => undefined);
            }
            const headers: Record<string, string> = Object.fromEntries(Object.entries(response.headers())
                .filter(([name]) => !['content-encoding', 'content-length', 'transfer-encoding', 'x-fields-digest'].includes(name.toLowerCase())));
            headers['x-fields-digest'] = answer;
            const entries = response.ok() ? (await response.json() as Entry[]).map(entry => (entry.name === 'note' ? { ...entry, description: note } : entry)) : null;
            await route.fulfill({ status: response.status(), headers, body: entries ? JSON.stringify(entries) : await response.body() })
                .catch(() => undefined);
        });
        const seen = watch(page, id);
        const shown = fieldToggle(page, 'note');
        await opened(page, seen, `/datasets/${id}`);
        await expect(shown).toHaveAttribute('aria-description', 'g26 answer 0');
        await allSettled(seen);
        await polls(seen, Date.now(), 1);

        const from = Date.now();
        let lastAnswer = from;
        for (const [step, digest] of ['g26-T', 'g26-S', 'g26-T'].entries()) {
            const asked = fieldsAsked(seen, from).length;
            const mark = `g26 answer ${step + 1}`;
            Object.assign(control, { poll: digest, answer: digest, note: mark, shutOnAsking: true });
            expect(answered.filter(one => one.at > lastAnswer), 'a poll was answered between the sidebar answer and this change').toEqual([]);
            control.gate.open();
            await expect.poll(() => fieldsAsked(seen, from).length, {
                timeout: POLL + FOLLOW, message: `change ${step + 1} (to ${digest}) did not reach the page`,
            }).toBe(asked + 1);
            // The asking's answer shown, and the page's work after it done; the polls are held meanwhile.
            await expect(shown).toHaveAttribute('aria-description', mark);
            await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => setTimeout(resolve, 0))));
            lastAnswer = fieldsAsked(seen, from).at(-1)?.answeredAt ?? Date.now();
            expect(control.gate.shut, 'the polls were not held from the asking on').toBe(true);
            expect(fieldsAsked(seen, from).length, `change ${step + 1} (to ${digest}) was asked for more than once`).toBe(asked + 1);
        }
        control.gate.open();
        await polls(seen, Date.now(), 2);
        expect(fieldsAsked(seen, from).length, 'polls that agree with the answer were asked for').toBe(3);
    } finally {
        control.gate.open();
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});
