import { test, expect, type APIResponse, type Page, type Route } from '@playwright/test';
import { AUTH_STATE, expectTotal } from './helpers';
import { adminLogin } from './api';
import {
    CHANGES, FILTER, FIRST_FIELD, HEADER_MARKER, IDS, POLL, POLL_MARKER,
    account, allSettled, changeAndTell, counted, entryOf, expectAllowed, expectFollowed, expectKept, expectNoneAfter,
    firstSidebarAnswer, lastQuestion, openBeforeFirstRun, patchSample, polls, removeAfterTrial, rounds, runEndedAfter,
    runsEnded, serverCounted, sidebarAsked, smallDataset, smallFor, smallTrial, start, stateOf, watch, withAttempts,
    write, type Small, type Started,
} from './statistics-pending-follows-helpers';

// Piece g32: "Statistics pending" does not stick on an open page. Written from the contract (DRAFT 3), not from the
// code. The contract's browser tests (section 4), on datasets of three samples (the large ones are in
// statistics-pending-follows-large.spec.ts):
// - rule 1: a field the page shows as "Statistics pending" shows what the server says of it within one poll after the
//   statistics run that counted it ended, without a reload, and the person's filter, sections, selection and open
//   sample stay; for the page's own type change (text to number, text to datetime), a PATCH and a bulk set from the
//   API, and an update-mode write bringing a new field;
// - rule 4: from the change to the settled page the page's marker askings are exactly those the rule allows (one per
//   polled marker that differs from its fields' while it shows a field pending), and none after; its other reasons to
//   ask (the type change's own asking at Save, a kind change through the digest, a refreshing job's end) are counted
//   apart and named (statistics-pending-follows-helpers.ts, `account`);
// - rule 5: a page with nothing pending makes no field request while writes and runs go on (a pin: today's
//   behaviour);
// - rule 5: without a marker to compare (the poll's key removed, with or without the header) the page behaves as today,
//   and nothing loops (pins); (D3) the header stripped while the poll carries the key: a page showing a pending field
//   follows, asking once per polled marker, and one showing none asks nothing; a field pending before the dataset's
//   first-ever run (no header, a null marker) follows that run.
//
// The page is always opened with a filter applied (FILTER, every sample), so that its sidebar's fields requests are
// told apart from the settings' field list by the `filters` they send.
//
// Each trial proves that the page was told the field is pending: it reads the fields answer the page received after the
// change and gives the trial up when that did not say pending; another trial on a fresh dataset follows, ATTEMPTS in
// all, and the test fails with "precondition" when none had it. The statistics run on the server's own schedule; the
// test waits for its end through the API, and for the page's own requests. After a write from the API the test itself
// asks the page's question at once, and the page's next asking is given that answer (changeAndTell in
// statistics-pending-follows-helpers.ts), so it does not hang on how soon the page asks; Playwright's clock brings the
// page's 5 s poll forward once, so that it asks without waiting.
// The page's own type change is placed, not raced: its dataset's runs publish wide fields for seconds before they
// reach the changed field (statistics-pending-follows-helpers.ts, WIDE_SMALL), so the Save's own asking sees it
// pending, and the page's jobs poll is held from that answer until the sample is open (holdPolls), so the page cannot
// follow before it.
// No fixed sleep. Under `next dev` (Strict Mode) a request the page gave up itself before any answer came is not
// counted, and a load of the page by its router names the askings after it "load".
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'parallel' });

const ATTEMPTS = 5;

for (const change of CHANGES) {
    for (const title of rounds(`rule 1: ${change.title}: the page follows the run that counted the field, and what the person set stays`)) {
        test(title, async ({ page }) => {
            test.setTimeout(ATTEMPTS * 160_000);
            const cookie = await adminLogin();
            await page.clock.install();
            await withAttempts(`the page was told ${change.field} is pending (${change.title})`, ATTEMPTS, async attempt => {
                const small = await smallFor(cookie, `${change.field}-${attempt}`, change);
                try {
                    const started = await start(page, cookie, smallTrial(cookie, small, change));
                    if (typeof started === 'string') return started;
                    const server = await serverCounted(cookie, small.id, change.field);
                    await expectFollowed(page, started, change.field, server.at, true, stateOf(server.entry));
                    await expectKept(page, started.kept);
                    await expectNoneAfter(started.seen, started.from, change.field);
                    expectAllowed(account(started.seen, started.from, Date.now(), started.save), change.field);
                    return null;
                } finally {
                    await removeAfterTrial(cookie, small.id);
                }
            });
        });
    }
}

for (const title of rounds('rule 4: one asking per finished run while pending is shown, nothing else, and none after')) {
    test(title, async ({ page }) => {
        test.setTimeout(ATTEMPTS * 160_000);
        const cookie = await adminLogin();
        await page.clock.install();
        const change = CHANGES[2];  // a PATCH from the API: the page's only other reason to ask is the new field's kind
        await withAttempts(`the page was told ${change.field} is pending (rule 4)`, ATTEMPTS, async attempt => {
            const small = await smallDataset(cookie, `count-${attempt}`);
            try {
                // The filter only (its opened sections' facets are what a kind change asks for too): no selection, no
                // open sample, so that nothing else the page does reads the grid meanwhile.
                const started = await start(page, cookie, smallTrial(cookie, small, change, true));
                if (typeof started === 'string') return started;
                const { seen, from } = started;
                const server = await serverCounted(cookie, small.id, change.field);
                // The page followed, then three polls with no asking: settled, so every asking it made is in.
                await expectFollowed(page, started, change.field, server.at, true, stateOf(server.entry), 'rule 4');
                await expectNoneAfter(seen, from, change.field);
                const accounting = account(seen, from, Date.now());
                expectAllowed(accounting, change.field);
                expect(await runsEnded(cookie, small.id, from), 'rule 4: more marker askings than runs that ended')
                    .toBeGreaterThanOrEqual(accounting.markerAskings);
                const marked = accounting.asks.find(ask => ask.reason === 'marker');
                const reads = seen.reads.filter(read => read.at >= (marked?.at ?? from));
                expect(reads.map(read => read.what), 'rule 4: the marker asking asked for more than the fields').toEqual([]);
                return null;
            } finally {
                await removeAfterTrial(cookie, small.id);
            }
        });
    });
}

/** `steps` writes into a fixed set of fields (append and update mode, a number, a datetime, nulls only) on a page that
 * shows nothing pending, each followed by a statistics run of the dataset that ended after it (on the server's own
 * schedule; waited for in the job history) and by a poll of the page after that: the page asks for no fields.
 * `strip`: its answers without a marker (stripMarkers) while it watches. */
async function quietPage(page: Page, steps: number, strip?: { header: boolean; poll: boolean }) {
    const cookie = await adminLogin();
    const fixed = (index: number) => ({ taken: `2026-0${1 + (index % 9)}-01T00:00:00Z`, empty: null });
    const small = await smallDataset(cookie, 'quiet', { extra: fixed });
    try {
        if (strip) await stripMarkers(page, small.id, strip);
        const seen = watch(page, small.id);
        await page.goto(`/datasets/${small.id}?q=${encodeURIComponent(FILTER)}`);
        await expect(page.getByTestId(IDS.sidebar)).toBeVisible({ timeout: 60_000 });
        await expectTotal(page, 3);
        await allSettled(seen);
        await polls(seen, Date.now(), 1);
        const from = Date.now();
        for (let step = 0; step < steps; step++) {
            const before = Date.now();
            if (step % 2 === 0) {
                const samples = [0, 1].map(index => ({
                    filepath: `g32-quiet-${from}-${step}-${index}.jpg`,
                    metadata: { score: 10 + step, note: 'alpha', code: '9', when: '2024-04-01T00:00:00Z', ...fixed(step + index) },
                }));
                await write(cookie, small.id, { samples });
            } else {
                const again = small.samples.map((sample, index) => ({
                    ...sample, metadata: { ...sample.metadata, score: 20 + step + index, ...fixed(step + index) },
                }));
                await write(cookie, small.id, { samples: again, on_duplicate: 'update' });
            }
            // A run ended since the write began (the scheduler's, which this write gave work), then a poll after it.
            await runEndedAfter(cookie, small.id, before, `write ${step + 1} began`);
            await polls(seen, Date.now(), 1);
        }
        const runs = await runsEnded(cookie, small.id, from);
        const asked = counted(seen.asked.filter(one => one.at > from)).map(one => `${one.kind} ${new Date(one.at).toISOString()}`);
        expect(asked, `rule 5: field requests with nothing pending (${runs} runs ended meanwhile)`).toEqual([]);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
        await removeAfterTrial(cookie, small.id);
    }
}

for (const title of rounds('rule 5 (pin): a page with nothing pending asks for no fields while writes and runs go on for six polls')) {
    test(title, async ({ page }) => {
        test.setTimeout(300_000);
        await quietPage(page, 6);
    });
}

/** The page's answers without a marker: the fields answers' header, the poll's field, or both. */
async function stripMarkers(page: Page, id: number, strip: { header: boolean; poll: boolean }) {
    if (strip.poll) {
        await page.route(new RegExp(`/api/datasets/${id}/jobs/active(\\?|$)`), async (route: Route) => {
            let response: APIResponse;
            try {
                response = await route.fetch();
            } catch {
                return route.abort().catch(() => undefined);  // the page gave the request up, or went
            }
            if (!response.ok()) return route.fulfill({ response }).catch(() => undefined);
            const json = { ...(await response.json()) };
            delete json[POLL_MARKER];
            await route.fulfill({ response, json }).catch(() => undefined);
        });
    }
    if (strip.header) {
        await page.route(new RegExp(`/api/datasets/${id}/field-stats$`), async (route: Route) => {
            if (route.request().method() !== 'POST') return route.continue();
            let response: APIResponse;
            try {
                response = await route.fetch();
            } catch {
                return route.abort().catch(() => undefined);
            }
            const headers: Record<string, string> = Object.fromEntries(Object.entries(response.headers())
                .filter(([name]) => !['content-encoding', 'content-length', 'transfer-encoding', HEADER_MARKER].includes(name.toLowerCase())));
            await route.fulfill({ status: response.status(), headers, body: await response.body() }).catch(() => undefined);
        });
    }
}

/** A page with `strip` in place, then a PATCH of a new number field from the API and the poll brought forward: what
 * it goes on from, or the precondition it missed (the page was not told that fresh is pending). */
async function pendingWithout(page: Page, cookie: string, small: Small, strip: { header: boolean; poll: boolean }): Promise<Started | string> {
    await stripMarkers(page, small.id, strip);
    const seen = watch(page, small.id);
    await page.goto(`/datasets/${small.id}?q=${encodeURIComponent(FILTER)}`);
    await expect(page.getByTestId(IDS.sidebar)).toBeVisible({ timeout: 60_000 });
    await expectTotal(page, 3);
    await allSettled(seen);
    await polls(seen, Date.now(), 1);
    const from = Date.now();
    const told = await changeAndTell(page, small.id, 'fresh', lastQuestion(seen),
        () => patchSample(cookie, small.id, small.ids[0], { fresh: 3.5 }), strip.header ? [HEADER_MARKER] : []);
    if (told.state !== 'pending') return `the server's answer right after the write showed fresh ${told.state}`;
    await page.clock.runFor(POLL);
    const answer = await firstSidebarAnswer(seen, from);
    if (!answer) return 'the page made no sidebar fields request after the write';
    const shown = stateOf(entryOf(answer.entries, 'fresh'));
    if (shown !== 'pending') return `the page's first answer after the write showed fresh ${shown}`;
    return { seen, from, kept: { sampleHeading: '', expanded: {} } };
}

// An older server (a poll without the key): not compared, so the page behaves as today and nothing loops.
const NOT_COMPARED: Array<[string, { header: boolean; poll: boolean }]> = [
    ["the header stripped and the poll's key removed", { header: true, poll: true }],
    ["only the poll's key removed", { header: false, poll: true }],
];

for (const [what, strip] of NOT_COMPARED) {
    for (const title of rounds(`rule 5 (pin): without a marker to compare (${what}) the page behaves as today and nothing loops`)) {
        test(title, async ({ page }) => {
            test.setTimeout(ATTEMPTS * 150_000);
            const cookie = await adminLogin();
            await page.clock.install();
            await withAttempts(`the page was told fresh is pending (${what})`, ATTEMPTS, async attempt => {
                const small = await smallDataset(cookie, `nomarker-${attempt}`);
                try {
                    const started = await pendingWithout(page, cookie, small, strip);
                    if (typeof started === 'string') return started;
                    const { seen } = started;
                    const answer = sidebarAsked(seen, started.from).find(one => one.entries)!;
                    const server = await serverCounted(cookie, small.id, 'fresh');
                    await polls(seen, server.at, 4);
                    const loaded = seen.loads.some(at => at > answer.at);
                    const more = sidebarAsked(seen, answer.at).filter(one => !seen.loads.some(at => at > answer.at && at < one.at));
                    expect(more.map(one => new Date(one.at).toISOString()), `rule 5: field requests with no marker to compare (${what})`).toEqual([]);
                    if (!loaded) {
                        // As today: nothing told the page that the run counted it.
                        const section = page.getByTestId(IDS.sidebar).getByTestId(IDS.section('fresh'));
                        await expect(section.getByTestId(IDS.pending), 'without a marker the page shows what it was told').toHaveCount(1);
                    }
                    return null;
                } finally {
                    await page.unrouteAll({ behavior: 'ignoreErrors' });
                    await removeAfterTrial(cookie, small.id);
                }
            });
        });
    }
}

// (D3) A proxy that drops only the header, the poll carrying the key: a missing header reads as "no run had finished".
for (const title of rounds('rule 5 (D3): the header stripped while the poll carries the key: a page showing a pending field follows, once per polled marker')) {
    test(title, async ({ page }) => {
        test.setTimeout(ATTEMPTS * 160_000);
        const cookie = await adminLogin();
        await page.clock.install();
        await withAttempts('the page was told fresh is pending (the header stripped)', ATTEMPTS, async attempt => {
            const small = await smallDataset(cookie, `proxy-${attempt}`);
            try {
                const started = await pendingWithout(page, cookie, small, { header: true, poll: false });
                if (typeof started === 'string') return started;
                const server = await serverCounted(cookie, small.id, 'fresh');
                await expectFollowed(page, started, 'fresh', server.at, true, stateOf(server.entry), 'rule 5');
                await expectNoneAfter(started.seen, started.from, 'fresh');
                expectAllowed(account(started.seen, started.from, Date.now()), 'fresh');
                return null;
            } finally {
                await page.unrouteAll({ behavior: 'ignoreErrors' });
                await removeAfterTrial(cookie, small.id);
            }
        });
    });
}

for (const title of rounds('rule 5 (pin, D3): the header stripped while the poll carries the key: a page showing no pending field asks nothing')) {
    test(title, async ({ page }) => {
        test.setTimeout(300_000);
        await quietPage(page, 4, { header: true, poll: false });
    });
}

// (D3) A field pending before the dataset's first-ever run: its fields answer has no header (no run had finished) and
// the poll's marker is null; the run's end makes them differ (statistics-pending-follows-helpers.ts,
// openBeforeFirstRun: the dataset, its first write and the precondition).
//
// The run is not held, and why: the page's fields answer must be of before the dataset's first run ends, and a browser
// test has nothing that holds that run. The server's statistics schedule (every 5 s) queues a run for every dataset whose
// statistics were never counted, a new one included, and a free worker runs it at once. No API call pauses the
// schedule; a cancelled run is queued again at the next tick (only a failed run makes the schedule pass a dataset by
// for 5 minutes, and no API call makes a run fail); a run waits only behind another running job of its dataset's
// lane, which lasts as long as its own work, not until the test lets it go. The backend tests hold the run inside the
// server process (test_statistics_pending_follows_spec.py, its internals header); a browser test reaches the served
// backend only through its API. So the first write is made wide, so that the run lasts, the test asks the page's question
// right after it, whose answer the page is given as it opens, and a trial whose first run finished before that answer is
// a precondition miss: another trial follows on a new dataset, FIRST_ATTEMPTS in all, and the test fails "precondition"
// when none had it, never at a rule.
const FIRST_ATTEMPTS = 5;

for (const title of rounds("rule 5 (D3): a field pending before the dataset's first-ever run: the page follows that run")) {
    test(title, async ({ page }) => {
        test.setTimeout(FIRST_ATTEMPTS * 180_000);
        const cookie = await adminLogin();
        const what = `the page was told ${FIRST_FIELD} is pending, before any run had finished`;
        await withAttempts(what, FIRST_ATTEMPTS, async attempt => {
            let id: number | undefined;
            try {
                const opened = await openBeforeFirstRun(page, cookie, `first-${attempt}`, made => { id = made; });
                if (typeof opened === 'string') return opened;
                const { seen, answer } = opened;
                const server = await serverCounted(cookie, id!, FIRST_FIELD);
                // From the page's first asking (it loaded then: `account` names it so).
                const started: Started = { seen, from: answer.at - 1, kept: { sampleHeading: '', expanded: {} } };
                await expectFollowed(page, started, FIRST_FIELD, server.at, false, stateOf(server.entry), 'rule 5');
                await expectNoneAfter(seen, started.from, FIRST_FIELD);
                expectAllowed(account(seen, started.from, Date.now()), FIRST_FIELD);
                return null;
            } finally {
                await page.unrouteAll({ behavior: 'ignoreErrors' });
                if (id !== undefined) await removeAfterTrial(cookie, id);
            }
        });
    });
}
