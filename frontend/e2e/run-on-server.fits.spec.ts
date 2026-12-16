import { test, expect } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';

// Through the page to a re-fitted map (contract g25, rules 6 to 8): test 15 of the contract's section 2, written from
// the contract. An administrator runs a map's re-fit on this server from the Schedules tab and the map is re-fitted,
// by the backend's own runner, for real. Only the list's answer is stood in, so that the page offers the choice (the
// test backend's runner takes compute work, where the list does not offer it); the request and the re-fit are real.
test.use({ storageState: AUTH_STATE });

const FIELD = 'e2e_map';
let cookie = '';
let dsId = 0;

test.beforeAll(async () => {
    cookie = await adminLogin();
    dsId = (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-run-on-server-${Date.now()}` }) })).id;
    const samples = Array.from({ length: 60 }, (_, i) => ({
        filepath: `s3://e2e-run-on-server/s${i}.jpg`,
        metadata: { n: i },
        embeddings: { [FIELD]: Array.from({ length: 8 }, (_, d) => Math.sin(i * 0.37 + d) + (i % 3) * 2) },
    }));
    const { ids } = await apiFetch(cookie, `/datasets/${dsId}/samples`, { method: 'POST', body: JSON.stringify({ samples }) });
    // An existing map, as a legacy fit leaves it: every point placed, ranks built.
    const coordinates = (ids as number[]).map((sampleId, i) => ({ sample_id: sampleId, x: -100 - i, y: i % 7 }));
    await apiFetch(cookie, `/datasets/${dsId}/embeddings/coordinates?field_name=${FIELD}`, {
        method: 'POST', body: JSON.stringify(coordinates),
    });
    await apiFetch(cookie, `/datasets/${dsId}/embeddings/recompute-viz-rank?field_name=${FIELD}&full=true`, { method: 'POST' });
    // Off, so it never runs on a schedule.
    await apiFetch(cookie, `/datasets/${dsId}/schedules`, {
        method: 'POST', body: JSON.stringify({ job_type: 'map_refit', target: FIELD, enabled: false }),
    });
});

test.afterAll(async () => {
    if (dsId) await deleteDatasetAndWait(cookie, dsId, 120_000);
});

test('an administrator runs a map re-fit on this server from the Schedules tab, and the map is re-fitted', async ({ page }) => {
    test.setTimeout(240_000);
    try {
        await page.route(url => url.pathname === `/api/datasets/${dsId}/schedules`, async route => {
            if (route.request().method() !== 'GET') return route.fallback();
            const response = await route.fetch();
            const body = await response.json();
            await route.fulfill({
                response,
                json: { ...body, refit_warning: null, can_run_on_server: true, run_on_server_refusal: null },
            });
        });
        await page.goto(`/datasets/${dsId}`);
        await page.getByTestId('open-job-history').click();
        const dialog = page.getByTestId('job-history-dialog');
        await dialog.getByTestId('jobs-schedules-tab').click();
        const row = dialog.getByTestId('dataset-schedules').getByTestId('schedule-row');
        await expect(row).toHaveCount(1);
        await expect(row).toContainText(`Map re-fit · ${FIELD}`);

        const action = row.getByTestId('schedule-run-on-server');
        await expect(action).toBeVisible(); // a missing action fails here, not at the test's time limit
        await action.click();
        await expect(row.getByTestId('schedule-run-on-server-confirm')).toBeVisible();
        const sent = page.waitForRequest(request => request.method() === 'POST'
            && /^\/api\/datasets\/\d+\/schedules\/\d+\/run$/.test(new URL(request.url()).pathname));
        await row.getByTestId('schedule-run-on-server-confirm').click();
        expect((await sent).postDataJSON()).toEqual({ on_server: true });
        await expect(row).toContainText('Queued on this server; it shows under Running.');

        // The schedule's last job is the on-server re-fit; the backend's runner runs it to the end.
        let jobId = '';
        await expect.poll(async () => {
            const item = (await apiFetch(cookie, `/datasets/${dsId}/schedules`)).items[0];
            jobId = item?.last_job?.id ?? '';
            return item?.last_job?.state;
        }, { timeout: 180_000, intervals: [1_000] }).toBe('succeeded');
        const job = await apiFetch(cookie, `/jobs/${jobId}`);
        expect(job.placement).toBe('server');
        const state = await apiFetch(cookie, `/datasets/${dsId}/embeddings/map-state?field_name=${FIELD}`);
        expect(state.managed).toBe(true);
        expect(state.points_at_refit).toBe(60);
        expect(state.refitted_at).toBeTruthy();
    } finally {
        // The tab keeps asking for its list: one still in flight as the test ends is never its failure.
        await page.unrouteAll({ behavior: 'ignoreErrors' });
    }
});
