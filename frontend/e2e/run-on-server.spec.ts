import { test, expect, type Locator, type Page } from '@playwright/test';
import { adminLogin, apiFetch, createFixtureDataset, deleteDatasetAndWait } from './api';
import { allSteps, createUser, openDataset, share, signIn, stamp, type TestUser } from './access-helpers';

// Jobs panel → Schedules when nothing can run a map re-fit, and an administrator's "Run on this server" (contract g25,
// rules 5, 6 and 11): test 14 of the contract's section 2, written from the contract. The test backend's own runner
// takes compute work, so the list's three fields (refit_warning, can_run_on_server, run_on_server_refusal) are stood
// in for the deployment: the real answer is fetched and those fields changed. Run now's and "Run on this server"'s
// requests are answered here too, without reaching the server (this project runs no fit: test 15, in the fits project,
// sends the request for real); each request's body is kept to check what the page sent.

const S = stamp();
const MAP = 'e2e_clip'; // createFixtureDataset's map: the one with a schedule
const OTHER_MAP = 'e2e_second'; // a map without a schedule, so the add form opens on a map re-fit
const SENTENCE = 'Nothing can run a map re-fit now: no compute worker is connected and on-demand workers are off. '
    + 'A re-fit queued now waits for a compute worker, and is cancelled if none starts it within 12 hours.';
const ADMIN_ENDING = 'As an administrator you can run it on this server.';
const QUESTION = [
    'Run this re-fit on this server?',
    'The fit runs in the server\'s job runner, beside its other work and within the memory the runner may use; a large map can take hours.',
    'A map too large for that memory is not run, and says why.',
    'A re-fit of this map that is waiting for a compute worker and has not started is cancelled.',
];
const QUEUED = 'Queued; it shows under Running.';
const QUEUED_ON_SERVER = 'Queued on this server; it shows under Running.';
const REPLACED = 'The re-fit that waited for a compute worker was cancelled.';
const ALREADY = 'A re-fit of this map is already queued or running.';
const REFUSAL = 'This server cannot run a map re-fit: its job runner does not say whether it can contain a fit';
const TOO_LARGE = 'This map needs at least 3.2 GB to fit; this server\'s job runner can use 1.6 GB at most.';
const JOB = '00000000-0000-4000-8000-0000000000a1';
const OLD_JOB = '00000000-0000-4000-8000-0000000000a0';

let cookie = '';
let datasetId = 0;
const users: Record<string, TestUser> = {};

const escaped = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

type Deployment = { refit_warning: string | null; can_run_on_server: boolean; run_on_server_refusal: string | null };
type RunAnswer = { status: number; body: Record<string, unknown> };

/**
 * Every test that stands these in ends with `page.unrouteAll({ behavior: 'ignoreErrors' })` in its `finally`, before its
 * context closes: the tab keeps asking for its list (it polls, and asks again after each run request), and a handler
 * still fetching when the context closes would otherwise fail the test.
 *
 * The page's schedules list, its three fields set from `deployment` (read when each request comes, so a test may change
 * it), and its run requests answered with `answer.next` without reaching the server. `sent` has each run request's
 * body (null without one), in order; `lists()` how many lists were answered.
 */
async function standIn(page: Page, deployment: Deployment) {
    const sent: Array<Record<string, unknown> | null> = [];
    const answer: { next: RunAnswer } = {
        next: { status: 202, body: { job_id: JOB, state: 'queued', created: true, warning: null, replaced_job_id: null } },
    };
    let lists = 0;
    await page.route(url => url.pathname === `/api/datasets/${datasetId}/schedules`, async route => {
        if (route.request().method() !== 'GET') return route.fallback();
        const response = await route.fetch();
        const body = await response.json();
        lists += 1;
        await route.fulfill({ response, json: { ...body, ...deployment } });
    });
    await page.route(url => /^\/api\/datasets\/\d+\/schedules\/\d+\/run$/.test(url.pathname), async route => {
        const raw = route.request().postData();
        sent.push(raw ? JSON.parse(raw) : null);
        await route.fulfill({
            status: answer.next.status,
            contentType: 'application/json',
            body: JSON.stringify(answer.next.body),
        });
    });
    return { sent, answer, lists: () => lists };
}

/** The dataset's Jobs panel on its Schedules tab, once the list is shown: the tab, and the one schedule's row. */
async function openSchedules(page: Page): Promise<{ schedules: Locator; row: Locator }> {
    await openDataset(page, datasetId);
    await page.getByTestId('open-job-history').click();
    const dialog = page.getByTestId('job-history-dialog');
    await dialog.getByTestId('jobs-schedules-tab').click();
    const schedules = dialog.getByTestId('dataset-schedules');
    const row = schedules.getByTestId('schedule-row');
    await expect(row).toHaveCount(1);
    await expect(row).toContainText(`Map re-fit · ${MAP}`);
    return { schedules, row };
}

/** "Run on this server", then its confirmation in the row: the request is sent. */
async function runOnServer(row: Locator) {
    const action = row.getByTestId('schedule-run-on-server');
    await expect(action).toBeVisible(); // a missing action fails here, not at the test's time limit
    await action.click();
    const confirm = row.getByTestId('schedule-run-on-server-confirm');
    await expect(confirm).toBeVisible();
    await confirm.click();
}

test.beforeAll(async () => {
    test.setTimeout(120_000);
    cookie = await adminLogin();
    datasetId = await createFixtureDataset(cookie, `e2e-run-on-server-${S}`);
    const { items } = await apiFetch(cookie, `/datasets/${datasetId}/samples/query`, {
        method: 'POST', body: JSON.stringify({ limit: 12 }),
    });
    const ids = (items as Array<{ id: number }>).map(item => item.id);
    await apiFetch(cookie, `/datasets/${datasetId}/embeddings`, {
        method: 'POST',
        body: JSON.stringify(ids.map((sampleId, i) => ({
            sample_id: sampleId,
            vector: Array.from({ length: 8 }, (_, d) => Math.cos(i * 0.7 + d)),
            field_name: OTHER_MAP,
        }))),
    });
    await apiFetch(cookie, `/datasets/${datasetId}/embeddings/coordinates?field_name=${OTHER_MAP}`, {
        method: 'POST', body: JSON.stringify(ids.map((sampleId, i) => ({ sample_id: sampleId, x: i * 3, y: -i }))),
    });
    await apiFetch(cookie, `/datasets/${datasetId}/embeddings/recompute-viz-rank?field_name=${OTHER_MAP}`, { method: 'POST' });
    // Off, so it never runs on a schedule.
    await apiFetch(cookie, `/datasets/${datasetId}/schedules`, {
        method: 'POST', body: JSON.stringify({ job_type: 'map_refit', target: MAP, enabled: false }),
    });
    users.edit = await createUser(cookie, `e2e_ros_edit_${S}`);
    users.view = await createUser(cookie, `e2e_ros_view_${S}`);
    await share(cookie, datasetId, { user_id: users.edit.id }, 'edit');
    await share(cookie, datasetId, { user_id: users.view.id }, 'view');
});

test.afterAll(async () => {
    test.setTimeout(180_000);
    await allSteps([
        async () => { if (datasetId) await deleteDatasetAndWait(cookie, datasetId, 120_000); },
        ...Object.values(users).map(user => () => apiFetch(cookie, `/users/${user.id}`, { method: 'DELETE' })),
    ]);
});

test('a user with edit sees the sentence at the top of the tab, in the add and edit forms, and after Run now', async ({ browser }) => {
    test.setTimeout(120_000);
    const { context, page } = await signIn(browser, users.edit);
    try {
        const stand = await standIn(page, { refit_warning: SENTENCE, can_run_on_server: false, run_on_server_refusal: null });
        const { schedules, row } = await openSchedules(page);
        const standing = schedules.getByTestId('refit-warning');
        await expect(standing).toHaveCount(1);
        await expect(standing).toContainText(SENTENCE);
        await expect(standing).not.toContainText(ADMIN_ENDING);
        await expect(row.getByTestId('schedule-run-on-server')).toHaveCount(0);

        // In the edit form of the map re-fit schedule, and in the add form (on the map without a schedule): the form's
        // own copy, the plain sentence; the one at the top stays, the only one with its id.
        await row.getByTestId('schedule-edit').click();
        const edit = row.getByTestId('schedule-form');
        await expect(edit.getByTestId('refit-warning-form')).toHaveText(SENTENCE);
        await expect(standing).toHaveCount(1);
        await expect(edit.getByTestId('refit-warning')).toHaveCount(0);
        await edit.getByRole('button', { name: 'Cancel', exact: true }).click();
        await expect(edit).toHaveCount(0);
        await schedules.getByTestId('add-schedule').click();
        const add = schedules.getByTestId('schedule-form');
        await expect(add.getByTestId('schedule-target')).toHaveValue(OTHER_MAP);
        await expect(add.getByTestId('refit-warning-form')).toHaveText(SENTENCE);
        await expect(standing).toHaveCount(1);
        await expect(add.getByTestId('refit-warning')).toHaveCount(0);
        await add.getByRole('button', { name: 'Cancel', exact: true }).click();
        await expect(add).toHaveCount(0);

        // Run now, its answer with a warning: the result line, followed by the sentence.
        stand.answer.next = {
            status: 202,
            body: { job_id: JOB, state: 'queued', created: true, warning: SENTENCE, replaced_job_id: null },
        };
        await row.getByTestId('schedule-run-now').click();
        await expect(row).toContainText(QUEUED);
        const warning = row.getByTestId('schedule-run-warning');
        await expect(warning).toContainText(SENTENCE);
        const text = await row.innerText();
        expect(text.indexOf(QUEUED)).toBeGreaterThanOrEqual(0);
        expect(text.indexOf(QUEUED)).toBeLessThan(text.indexOf(SENTENCE));
        expect(stand.sent).toHaveLength(1);
        expect(stand.sent[0]?.on_server ?? false).toBe(false); // today's Run now
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' }); // a list asked for as the test ends: never its failure
        await context.close();
    }
});

test('a viewer who cannot edit sees neither sentence', async ({ browser }) => {
    const { context, page } = await signIn(browser, users.view);
    try {
        // As the server answers a user who is not an administrator: the warning, and no offer.
        const stand = await standIn(page, { refit_warning: SENTENCE, can_run_on_server: false, run_on_server_refusal: null });
        const { schedules, row } = await openSchedules(page);
        expect(stand.lists()).toBeGreaterThan(0); // the row shown is the stood-in list's
        await expect(schedules.getByTestId('refit-warning')).toHaveCount(0);
        await expect(schedules).not.toContainText(SENTENCE);
        await expect(row.getByTestId('schedule-run-warning')).toHaveCount(0);
        await expect(row.getByTestId('schedule-run-on-server')).toHaveCount(0);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' }); // a list asked for as the test ends: never its failure
        await context.close();
    }
});

test('an administrator: Run on this server only where offered; it asks first, sends on_server, and says what happened', async ({ browser }) => {
    test.setTimeout(120_000);
    const { context, page } = await signIn(browser);
    try {
        const deployment: Deployment = { refit_warning: SENTENCE, can_run_on_server: false, run_on_server_refusal: null };
        const stand = await standIn(page, deployment);
        let { schedules, row } = await openSchedules(page);
        await expect(schedules.getByTestId('refit-warning')).toContainText(SENTENCE);
        await expect(schedules.getByTestId('refit-warning')).not.toContainText(ADMIN_ENDING);
        await expect(row.getByTestId('schedule-run-now')).toBeEnabled();
        await expect(row.getByTestId('schedule-run-on-server')).toHaveCount(0);

        // Offered: the action beside Run now, and the standing sentence ends with the administrator's way out.
        deployment.can_run_on_server = true;
        ({ schedules, row } = await openSchedules(page));
        const action = row.getByTestId('schedule-run-on-server');
        await expect(action).toHaveText('Run on this server');
        await expect(schedules.getByTestId('refit-warning')).toContainText(
            new RegExp(`${escaped(SENTENCE)}\\s*${escaped(ADMIN_ENDING)}`),
        );

        // The form's copy is the plain sentence, without the administrator's ending; the top one stays the only one.
        await row.getByTestId('schedule-edit').click();
        const edit = row.getByTestId('schedule-form');
        await expect(edit.getByTestId('refit-warning-form')).toHaveText(SENTENCE);
        await expect(schedules.getByTestId('refit-warning')).toHaveCount(1);
        await edit.getByRole('button', { name: 'Cancel', exact: true }).click();
        await expect(edit).toHaveCount(0);

        // It asks once, in the row, before it queues; Cancel sends nothing.
        await action.click();
        for (const sentence of QUESTION) await expect(row).toContainText(sentence);
        const confirm = row.getByTestId('schedule-run-on-server-confirm');
        await expect(confirm).toHaveText('Run on this server');
        expect(stand.sent).toHaveLength(0);
        await row.getByRole('button', { name: 'Cancel', exact: true }).click();
        await expect(confirm).toHaveCount(0);
        await expect(row).not.toContainText(QUESTION[0]);
        expect(stand.sent).toHaveLength(0);

        // Queued on this server, a waiting re-fit replaced.
        stand.answer.next = {
            status: 202,
            body: { job_id: JOB, state: 'queued', created: true, replaced_job_id: OLD_JOB, warning: null },
        };
        await runOnServer(row);
        await expect(row).toContainText(QUEUED_ON_SERVER);
        await expect(row).toContainText(REPLACED);
        expect(stand.sent).toEqual([{ on_server: true }]);

        // Queued on this server, nothing replaced.
        stand.answer.next = {
            status: 202,
            body: { job_id: JOB, state: 'queued', created: true, replaced_job_id: null, warning: null },
        };
        await runOnServer(row);
        await expect.poll(() => stand.sent.length).toBe(2);
        await expect(row).toContainText(QUEUED_ON_SERVER);
        await expect(row).not.toContainText(REPLACED);

        // A re-fit of the map already queued or running: today's line.
        stand.answer.next = {
            status: 202,
            body: { job_id: JOB, state: 'running', created: false, replaced_job_id: null, warning: null },
        };
        await runOnServer(row);
        await expect.poll(() => stand.sent.length).toBe(3);
        await expect(row).toContainText(ALREADY);
        await expect(row).not.toContainText(QUEUED_ON_SERVER);
        expect(stand.sent).toEqual([{ on_server: true }, { on_server: true }, { on_server: true }]);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' }); // a list asked for as the test ends: never its failure
        await context.close();
    }
});

test('an administrator where the server cannot contain a fit sees the refusal in place of the action', async ({ browser }) => {
    const { context, page } = await signIn(browser);
    try {
        await standIn(page, { refit_warning: SENTENCE, can_run_on_server: false, run_on_server_refusal: REFUSAL });
        const { schedules, row } = await openSchedules(page);
        await expect(row.getByTestId('schedule-run-on-server-refusal')).toContainText(REFUSAL);
        await expect(row.getByTestId('schedule-run-on-server')).toHaveCount(0);
        const standing = schedules.getByTestId('refit-warning');
        await expect(standing).toContainText(SENTENCE);
        await expect(standing).not.toContainText(ADMIN_ENDING);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' }); // a list asked for as the test ends: never its failure
        await context.close();
    }
});

test('a 409 from Run on this server shows its message at the row', async ({ browser }) => {
    const { context, page } = await signIn(browser);
    try {
        const stand = await standIn(page, { refit_warning: null, can_run_on_server: true, run_on_server_refusal: null });
        const { schedules, row } = await openSchedules(page);
        await expect(schedules.getByTestId('refit-warning')).toHaveCount(0); // the list has no warning
        stand.answer.next = { status: 409, body: { detail: TOO_LARGE, code: 'map_too_large_for_server' } };
        await runOnServer(row);
        await expect(row).toContainText(TOO_LARGE);
        expect(stand.sent).toEqual([{ on_server: true }]);
        await expect(row).not.toContainText(QUEUED_ON_SERVER);
    } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' }); // a list asked for as the test ends: never its failure
        await context.close();
    }
});
