import { randomUUID } from 'node:crypto';
import { test as base, expect, type Locator, type Page } from '@playwright/test';
import { adminLogin, apiFetch } from './api';
import { createUser, share, signIn, stamp } from './access-helpers';
import { AUTH_STATE, retryOnReset, postDataset } from './helpers';

// Contract g29: the job lists do not call steps attempts, and say when a job is retrying. A job that runs in resumable
// steps is picked up once a step, so its `attempt` counts steps, not trouble. `failures` counts the failed tries in a
// row: only a step that publishes a new, different checkpoint sets it back to 0, and one that publishes none leaves it,
// so a job can end succeeded with `failures` above 0. `max_failures`, which differs by kind, is how many in a row the
// job is allowed before it fails. The rows are drawn from stubbed answers of the job lists: in a dataset's Job history
// dialog, and the same rows once in Settings > Status.

const test = base.extend<{ datasetId: number }>({
    datasetId: async ({ request }, provide) => {
        const response = await postDataset(request, { name: `e2e-job-retrying-${randomUUID()}` });
        expect(response.ok()).toBeTruthy();
        const dataset = await response.json();
        try {
            await provide(dataset.id);
        } finally {
            const deleted = await retryOnReset(() => request.delete(`/api/datasets/${dataset.id}`));
            expect(deleted.ok()).toBeTruthy();
        }
    },
});

/** A job as the job lists answer it (backend/routers/jobs.py, JobStatus): a running image metrics run, with `changes`. */
function job(id: string, datasetId: number | null, changes: Record<string, unknown>) {
    return {
        id, kind: 'image_metrics', dataset_id: datasetId, placement: 'server', lane: datasetId == null ? 'maintenance' : 'user',
        resources: {}, field: null, state: 'running', progress: { done: 0, total: null, message: null }, result: null, error: null,
        created_by: 1, created_at: '2026-12-18T10:00:00Z', updated_at: '2026-12-18T10:20:00Z', started_at: '2026-12-18T10:00:05Z',
        finished_at: null, heartbeat_at: '2026-12-18T10:20:00Z', attempt: 1, failures: 0, max_failures: 6,
        available_at: '2026-12-18T10:00:00Z', cancel_requested: false, started_by: 'Alex', waiting_for: null,
        waiting_for_kind: null, can_control: true, ...changes,
    };
}

const FINISHED = { finished_at: '2026-12-18T10:40:00Z' };
// The error a failed step leaves on the job until the next step commits; sent to admins and the job's submitter.
const STEP_ERROR = { type: 'OperationalError', message: 'e2e: the connection to the database was lost' };
const STEP_ERROR_TEXT = 'OperationalError: e2e: the connection to the database was lost';

/** Rules 1 and 4: jobs with no failed try, picked up many times (once a step). */
const noFailures = (datasetId: number | null) => [
    job('steps-running', datasetId, { attempt: 6, failures: 0, progress: { done: 400, total: 900, message: null } }),
    job('steps-succeeded', datasetId, { state: 'succeeded', attempt: 49, failures: 0, progress: { done: 900, total: 900, message: null }, ...FINISHED }),
    job('steps-queued', datasetId, { kind: 'statistics', state: 'queued', attempt: 12, failures: 0, max_failures: 3 }),
];

/** Rule 2: running or queued with failed tries, each with the error its last failed step left. */
const retrying = (datasetId: number | null) => [
    job('retry-running', datasetId, { attempt: 9, failures: 2, max_failures: 6, error: STEP_ERROR, progress: { done: 400, total: 900, message: null } }),
    job('retry-queued', datasetId, { state: 'queued', attempt: 3, failures: 1, max_failures: 6, error: STEP_ERROR }),
];

/** Rule 3: ended jobs, some with failed tries left on them (a cancel keeps them, as does a last step with no new checkpoint). */
const ended = (datasetId: number | null) => [
    job('ended-failed', datasetId, { state: 'failed', attempt: 31, failures: 6, max_failures: 6, error: STEP_ERROR, ...FINISHED }),
    job('ended-cancelled', datasetId, {
        state: 'cancelled', attempt: 7, failures: 2, max_failures: 6, error: STEP_ERROR, cancel_requested: true, ...FINISHED,
    }),
    job('ended-succeeded', datasetId, { kind: 'statistics', state: 'succeeded', attempt: 2, failures: 1, max_failures: 3, ...FINISHED }),
];

/** Rule 2, for a reader who is sent no error: what the lists answer a viewer about a job someone else submitted. */
const unseenError = (datasetId: number | null) => [
    job('retry-no-error', datasetId, {
        kind: 'statistics', attempt: 3, failures: 2, max_failures: 3, error: null, result: null, created_by: 2, can_control: false,
    }),
];

/**
 * Rule 2, once the job's cancellation is asked for (contract D4): it will not try again. A running one says Cancelling;
 * a queued one carries the flag until the next claim pass cancels it. Each still has the error its failed step left.
 */
const cancelling = (datasetId: number | null) => [
    job('cancelling-running', datasetId, {
        attempt: 8, failures: 2, max_failures: 6, error: STEP_ERROR, cancel_requested: true, progress: { done: 400, total: 900, message: null },
    }),
    job('cancelling-queued', datasetId, {
        kind: 'statistics', state: 'queued', attempt: 1, failures: 1, max_failures: 3, error: STEP_ERROR, cancel_requested: true,
    }),
];

/** Rule 2's last sentence: a job that failed a step, then was put back because something it needs is busy. */
const contended = (datasetId: number | null) => [
    job('contended', datasetId, {
        kind: 'statistics', state: 'queued', attempt: 4, failures: 1, max_failures: 3,
        error: { type: 'QueueContended', message: 'Statistics publication is waiting for a field operation' },
    }),
];

const row = (scope: Locator, id: string) => scope.locator(`[data-testid="job-history-item"][data-job-id="${id}"]`);

/** Rule 1: nothing in the row counts how often the job was picked up. */
async function expectNoAttempts(item: Locator) {
    await expect(item).not.toContainText(/attempt/i);
}

/** Rules 3 and 4: no count of tries of any kind in the row, and no retrying line. */
async function expectNoTries(item: Locator) {
    await expectNoAttempts(item);
    await expect(item).not.toContainText(/failed tr/i);
    await expect(item).not.toContainText(/trying again/i);
}

/** Rule 2: the retrying line, exactly, once. */
async function expectRetryingLine(item: Locator, line: string) {
    await expect(item.getByText(line, { exact: true })).toBeVisible();
}

async function expectNoFailuresRows(scope: Locator) {
    const running = row(scope, 'steps-running');
    await expect(running).toContainText('Image metrics');
    await expect(running).toContainText('Running');
    await expect(running).toContainText('400 / 900');
    await expectNoTries(running);
    const succeeded = row(scope, 'steps-succeeded');
    await expect(succeeded).toContainText('Succeeded');
    await expect(succeeded).toContainText('took 39 min 55 s');
    await expectNoTries(succeeded);
    const queued = row(scope, 'steps-queued');
    await expect(queued).toContainText('Updating statistics');
    await expect(queued).toContainText('Waiting');
    await expectNoTries(queued);
}

async function expectRetryingRows(scope: Locator) {
    const running = row(scope, 'retry-running');
    await expect(running).toContainText('Running');
    await expectRetryingLine(running, '2 failed tries, trying again (gives up after 6 in a row)');
    await expectNoAttempts(running);
    // Rule 5: the error is shown as today to those who are sent it.
    await expect(running.getByText(STEP_ERROR_TEXT, { exact: true })).toBeVisible();
    const queued = row(scope, 'retry-queued');
    await expect(queued).toContainText('Waiting');
    await expectRetryingLine(queued, '1 failed try, trying again (gives up after 6 in a row)');
    await expectNoAttempts(queued);
    await expect(queued.getByText(STEP_ERROR_TEXT, { exact: true })).toBeVisible();
}

async function expectEndedRows(scope: Locator) {
    const failed = row(scope, 'ended-failed');
    await expect(failed).toContainText('Failed');
    await expect(failed.getByText(STEP_ERROR_TEXT, { exact: true })).toBeVisible();
    await expect(failed).not.toContainText(/trying again/i);
    await expect(failed).not.toContainText(/failed tr/i);
    await expectNoAttempts(failed);
    const cancelled = row(scope, 'ended-cancelled');
    await expect(cancelled).toContainText('Cancelled');
    await expect(cancelled.getByText(STEP_ERROR_TEXT, { exact: true })).toBeVisible();
    await expectNoTries(cancelled);
    const succeeded = row(scope, 'ended-succeeded');
    await expect(succeeded).toContainText('Succeeded');
    await expectNoTries(succeeded);
}

async function expectUnseenErrorRow(scope: Locator) {
    const running = row(scope, 'retry-no-error');
    await expect(running).toContainText('Updating statistics');
    await expect(running).toContainText('Running');
    await expect(running).toContainText('by Alex');
    // max_failures is read from the job: 3 for this kind, not the 6 of the other rows.
    await expectRetryingLine(running, '2 failed tries, trying again (gives up after 3 in a row)');
    await expectNoAttempts(running);
}

async function expectContendedRow(scope: Locator) {
    const queued = row(scope, 'contended');
    await expect(queued.getByText(/^Waiting .+: Statistics publication is waiting for a field operation$/)).toBeVisible();
    await expectNoTries(queued);
    await expect(queued).not.toContainText('QueueContended');
}

async function expectCancellingRows(scope: Locator) {
    const running = row(scope, 'cancelling-running');
    await expect(running).toContainText('Cancelling');
    const queued = row(scope, 'cancelling-queued');
    await expect(queued).toContainText('Updating statistics');
    for (const item of [running, queued]) {
        await expect(item).not.toContainText(/trying again/i);
        await expect(item).not.toContainText(/failed tr/i);
    }
    for (const item of [running, queued]) await expectNoAttempts(item);
}

/** The dataset's Job history dialog, its list answered with `items`. */
async function openHistory(page: Page, datasetId: number, items: object[]): Promise<Locator> {
    await page.route(url => url.pathname === `/api/datasets/${datasetId}/jobs`, route => route.fulfill({ json: { items, next_cursor: null } }));
    await page.goto(`/datasets/${datasetId}`);
    await page.getByTestId('open-job-history').click();
    const dialog = page.getByTestId('job-history-dialog');
    await expect(dialog.getByTestId('job-history-item')).toHaveCount(items.length);
    return dialog;
}

test.describe('job rows: no attempts, and a job that is retrying says so', () => {
    test.use({ storageState: AUTH_STATE });

    test('rules 1 and 4: no row says "attempts"; a job with no failed try shows nothing there, however often it was picked up', async ({ page, datasetId }) => {
        const dialog = await openHistory(page, datasetId, noFailures(datasetId));
        await expectNoFailuresRows(dialog);
    });

    test('rule 2: a running or queued job with failed tries says so, with how many in a row it gives up after', async ({ page, datasetId }) => {
        const dialog = await openHistory(page, datasetId, retrying(datasetId));
        await expectRetryingRows(dialog);
    });

    test('rule 3: a job that has ended shows no retrying line, and a failed one its error as today', async ({ page, datasetId }) => {
        const dialog = await openHistory(page, datasetId, ended(datasetId));
        await expectEndedRows(dialog);
    });

    test('rule 2: the retrying line needs no part of the error: a viewer who did not submit the job sees it', async ({ browser, datasetId }) => {
        const cookie = await adminLogin();
        const viewer = await createUser(cookie, `e2e_retrying_viewer_${stamp()}`);
        try {
            await share(cookie, datasetId, { user_id: viewer.id }, 'view');
            const { context, page } = await signIn(browser, viewer);
            try {
                const dialog = await openHistory(page, datasetId, unseenError(datasetId));
                await expectUnseenErrorRow(dialog);
            } finally {
                await context.close();
            }
        } finally {
            await apiFetch(cookie, `/users/${viewer.id}`, { method: 'DELETE' });
        }
    });

    test('rule 2: a job put back because what it needs is busy shows its waiting note and no retrying line', async ({ page, datasetId }) => {
        const dialog = await openHistory(page, datasetId, contended(datasetId));
        await expectContendedRow(dialog);
    });

    test('rule 2: once its cancellation is asked for, a job shows no retrying line: running, it says Cancelling', async ({ page, datasetId }) => {
        const dialog = await openHistory(page, datasetId, cancelling(datasetId));
        await expectCancellingRows(dialog);
    });

    test('Settings > Status draws the same rows by the same rules', async ({ page }) => {
        const items = [
            ...noFailures(null), ...retrying(null), ...ended(null), ...unseenError(null), ...contended(null), ...cancelling(null),
        ];
        await page.route(url => url.pathname === '/api/admin/jobs', route => route.fulfill({ json: { items, next_cursor: null } }));
        await page.goto('/settings/status');
        const section = page.getByTestId('status-global-jobs');
        await expect(section.getByTestId('job-history-item')).toHaveCount(items.length);
        await expectNoFailuresRows(section);
        await expectRetryingRows(section);
        await expectEndedRows(section);
        await expectUnseenErrorRow(section);
        await expectContendedRow(section);
        await expectCancellingRows(section);
    });
});
