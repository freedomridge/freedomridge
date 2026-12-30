import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { adminLogin, apiFetch, readState } from './api';
import {
    IDS, POLL, ROUNDS,
    account, bulkSet, entryOf, expectAllowed, expectFollowed, expectKept, expectNoneAfter, newDataset, patchSample,
    quiet, removeDataset, removeLeftovers, rounds, serverCounted, setSection, sidebarAsked, start, stateOf, withAttempts,
    write, type Trial,
} from './statistics-pending-follows-helpers';

// Piece g32 on a dataset above 100,000 samples: rule 1 holds there too, and the field shows the section the decided
// sidebar gives it there (an unindexed field: collapsed, its toggle shown, no "Statistics pending"). Written from the
// contract (DRAFT 2), not from the code; the machinery is statistics-pending-follows-helpers.ts. One dataset of 120,000
// samples serves the file (made once, its tests one after another in one worker); each attempt takes a fresh field of
// it instead of a fresh dataset. Here also the contract's run-under-way case seen from the page (rule 6): a statistics
// run that measures the whole dataset is under way when a field's first write lands; the page ends on the field's
// range, never on "No compatible range available".
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'default' });

const SAMPLES = 120_000;
const BATCH = 5_000;
const ATTEMPTS = 5;
const CODES = ROUNDS * ATTEMPTS;  // text fields of numbers on ten samples, one for each type change trial
// Number fields on the same ten samples, so that each statistics run of the dataset, which publishes every field one
// by one, lasts several seconds (as the first round's large dataset did), and is not over before the page's question
// after a trial's change has its answer and its sample is open; every trial's own field (zcode_, zfresh_, zbulk_,
// zraced_) sorts after them, so a run counts it last.
const WIDE = 1_200;
// One dataset for the whole file in one Playwright run, found again by its name: a test that fails ends its worker,
// and the next worker runs beforeAll again. Its description, written once it is complete, holds ten of its samples.
// The name is the run's own: the id of the shared fixture dataset its global setup made (e2e/api.ts, readState), new
// for every Playwright run against a server. A run that was stopped, or whose last test never began, leaves its
// dataset under another name, and the next run's first beforeAll removes it (removeLeftovers), as global setup removes
// a crashed run's fixture; it is never taken for this run's. (scripts/ci_local.sh gives each run a new database.) Its
// last part is the repeat's number: with --repeat-each several workers run this file at once, each repeat on a dataset
// of its own, which no other repeat removes.
const PREFIX = 'g32-spec-large-';
const COMPLETE = 'g32 large, complete: ';

let cookie = '';
let large: { id: number; ids: number[] } | undefined;
let lastStarted = false;  // the file's last test began: its worker removes the dataset when it ends

test.beforeAll(async () => {
    test.setTimeout(1_800_000);
    cookie = await adminLogin();
    const run = `${PREFIX}${readState().datasetId}-`;
    const name = `${run}${test.info().repeatEachIndex}`;
    await removeLeftovers(cookie, PREFIX, run);
    const listed = await apiFetch(cookie, '/datasets') as Array<{ id: number; name: string; description?: string | null }>;
    const found = listed.find(dataset => dataset.name === name);
    const description = found?.description ?? '';
    if (found && description.startsWith(COMPLETE)) {
        console.log(`G32SPEC large dataset ${name} (${found.id}) found again by a new worker`);
        large = { id: found.id, ids: description.slice(COMPLETE.length).split(',').map(Number) };
        await quiet(cookie, found.id);
        return;
    }
    if (found) await removeDataset(cookie, found.id, 600_000);  // a worker that ended while it made it
    const id = await newDataset(cookie, name);
    console.log(`G32SPEC large dataset ${name} (${id}) being made`);
    const ids: number[] = [];
    for (let first = 0; first < SAMPLES; first += BATCH) {
        const samples = Array.from({ length: BATCH }, (_, offset) => ({
            filepath: `g32-large-${first + offset}.jpg`,
            metadata: { score: (first + offset) % 1_000, note: ['alpha', 'beta', 'gamma'][(first + offset) % 3] },
        }));
        const written = await write(cookie, id, { samples });
        if (first === 0) ids.push(...written.slice(0, 10));
    }
    const codes = (k: number) => Object.fromEntries(Array.from({ length: CODES }, (_, c) => [`zcode_${c + 1}`, String(4 + k)]));
    const wide = (k: number) => Object.fromEntries(Array.from({ length: WIDE }, (_, w) => [`w${String(w).padStart(4, '0')}`, w + k]));
    const updates = ids.map((sampleId, k) => ({ sample_id: sampleId, metadata: { ...wide(k), ...codes(k) } }));
    await apiFetch(cookie, `/datasets/${id}/samples/bulk-set`, { method: 'POST', body: JSON.stringify({ updates }) });
    await apiFetch(cookie, `/datasets/${id}/refresh-stats?wait=false`, { method: 'POST' });
    await quiet(cookie, id);
    await apiFetch(cookie, `/datasets/${id}`, { method: 'PATCH', body: JSON.stringify({ description: COMPLETE + ids.join(',') }) });
    large = { id, ids };
});

test.afterAll(async () => {
    test.setTimeout(900_000);
    if (large && lastStarted) {
        await removeDataset(cookie, large.id, 600_000);
        console.log(`G32SPEC large dataset ${large.id} removed by the worker that ran the file's last test`);
    }
});

function the(): { id: number; ids: number[] } {
    expect(large, 'the large dataset was not made').toBeTruthy();
    return large!;
}

/** A trial on the large dataset: the person opens the note section (above 100,000 samples only the fields that
 * filter the view start open) and leaves score as the page opens it (it filters the view). */
function trialOf(field: string, changes: Partial<Trial>): Trial {
    return {
        id: the().id,
        field,
        opened: async page => {
            await expect(page.getByTestId('total-samples')).toBeVisible({ timeout: 60_000 });
        },
        choose: async (page: Page) => {
            await setSection(page, 'note', 'true');
            const score = await page.getByTestId(IDS.sidebar).getByTestId(IDS.toggle('score')).getAttribute('aria-expanded');
            return { note: 'true', score: score ?? 'missing' };
        },
        ...changes,
    };
}

interface LargeChange {
    title: string;
    field: (trial: number) => string;
    ui?: 'number';
    write?: (field: string) => Promise<unknown>;
}

const LARGE: LargeChange[] = [
    {
        title: "the page's own type change, text to number (a job there)",
        field: trial => `zcode_${trial}`,
        ui: 'number',
    },
    {
        title: 'a PATCH of a new number field from the API',
        field: trial => `zfresh_${trial}`,
        write: field => patchSample(cookie, the().id, the().ids[0], { [field]: 3.5 }),
    },
    {
        title: 'a bulk set of a new number field from the API',
        field: trial => `zbulk_${trial}`,
        write: field => bulkSet(cookie, the().id, the().ids, { [field]: 2 }),
    },
];

for (const change of LARGE) {
    rounds(`rule 1, above 100,000 samples: ${change.title}: the page follows, the field's section collapsed, what the person set stays`)
        .forEach((title, round) => {
            test(title, async ({ page }) => {
                test.setTimeout(ATTEMPTS * 300_000);
                await page.clock.install();
                await withAttempts(`the page was told the field is pending (${change.title}, large)`, ATTEMPTS, async attempt => {
                    await quiet(cookie, the().id);
                    const field = change.field(round * ATTEMPTS + attempt);
                    // A type change here is a job: its end's asking is placed before the run (Trial.jobEnd), so the
                    // marker is the page's only way left to follow, as after a write from the API.
                    const trial = trialOf(field, { ui: change.ui, jobEnd: !!change.ui, write: change.write && (() => change.write!(field)) });
                    const started = await start(page, cookie, trial);
                    if (typeof started === 'string') return started;
                    const server = await serverCounted(cookie, the().id, field);
                    await expectFollowed(page, started, field, server.at, false, stateOf(server.entry));
                    await expectKept(page, started.kept);
                    await expectNoneAfter(started.seen, started.from, field);
                    expectAllowed(account(started.seen, started.from, Date.now(), started.save), field);
                    return null;
                });
            });
        });
}

const RACED = rounds('rule 6, above 100,000 samples: a first write landing while a run measures the dataset: the page ends on the range');
RACED.forEach((title, round) => {
    test(title, async ({ page }) => {
        test.setTimeout(ATTEMPTS * 300_000);
        lastStarted ||= round === RACED.length - 1;
        await page.clock.install();
        await withAttempts('a first write landed while a run was under way, and the page was told its field is pending', ATTEMPTS, async attempt => {
            const field = `zraced_${round * ATTEMPTS + attempt}`;
            await quiet(cookie, the().id);
            const timing: { job?: string; before?: string; after?: string } = {};
            const trial = trialOf(field, {
                bare: true,
                write: async () => {
                    // A run measuring every block of the dataset; the write once it is running.
                    const asked = await apiFetch(cookie, `/datasets/${the().id}/refresh-stats?wait=false&force=true`, { method: 'POST' });
                    timing.job = asked.job_id;
                    await expect.poll(async () => (await apiFetch(cookie, `/jobs/${asked.job_id}`)).state, { timeout: 120_000, intervals: [100] })
                        .toMatch(/^(running|succeeded|failed|cancelled)$/);
                    timing.before = (await apiFetch(cookie, `/jobs/${asked.job_id}`)).state;
                    await patchSample(cookie, the().id, the().ids[0], { [field]: 8 });
                    timing.after = (await apiFetch(cookie, `/jobs/${asked.job_id}`)).state;
                },
            });
            const started = await start(page, cookie, trial);
            if (typeof started === 'string') return started;
            if (timing.before !== 'running' || timing.after !== 'running') {
                return `the run was not under way at the write (before it ${timing.before}, after it ${timing.after})`;
            }
            const server = await serverCounted(cookie, the().id, field);
            await expectFollowed(page, started, field, server.at, false, stateOf(server.entry), 'rule 6');
            const told = sidebarAsked(started.seen, started.from).filter(one => one.entries)
                .map(one => stateOf(entryOf(one.entries, field)));
            expect(told, `rule 6: the page was told ${field} was counted with no range`).not.toContain('no range');
            const section = page.getByTestId(IDS.sidebar).getByTestId(IDS.section(field));
            await expect(section.getByTestId(IDS.pending)).toHaveCount(0);
            await expectNoneAfter(started.seen, started.from, field);
            // The run under way and the one that counted: the page may ask once for each.
            expectAllowed(account(started.seen, started.from, Date.now()), field);
            console.log(`G32SPEC run under way: job ${timing.job}, the page was told ${JSON.stringify(told)}; poll ${POLL} ms`);
            return null;
        });
    });
});
