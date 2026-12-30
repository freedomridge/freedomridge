import { test, expect } from '@playwright/test';
import { API, adminLogin, apiFetch } from './api';
import { AUTH_STATE } from './helpers';
import { openDataset, openSettings, stamp } from './access-helpers';

// The layouts setting on a mirror: a mirror's maps are as they were before under every value, and the setting is the
// primary's. The numbers are the rules of the panel's contract. Nothing here fits a map: the file is a *.fits spec
// because the instance follows itself (as field-descriptions-mirror.fits.spec.ts does), and one instance may follow a
// given primary once, so it runs one file at a time.
test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 }, launchOptions: { args: ['--enable-unsafe-swiftshader'] } });

const MAP = 'e2e_mirror_map';

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

// Rules 3 and 21.
test('under each value a mirror\'s maps say and offer what they did before, and its setting cannot be changed there', async ({ page }) => {
    test.setTimeout(900_000);
    // The long limit is for the waits on the sync. A click or a choice that finds nothing must fail in half a minute,
    // not hold a turn of the machine to the test's end.
    page.setDefaultTimeout(30_000);
    const cookie = await adminLogin();
    const S = stamp();
    const post = (path: string, body?: unknown) => apiFetch(cookie, path, { method: 'POST', ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
    const source = (await post('/datasets', { name: `e2e-layouts-primary-${S}` })).id as number;
    let followerId: number | undefined;
    let linkId: number | undefined;
    let mirrorId: number | undefined;
    try {
        const { ids } = await post(`/datasets/${source}/samples`, {
            samples: [0, 1, 2, 3, 4, 5, 6, 7].map(i => ({
                filepath: `s3://e2e-layouts-mirror/${S}-${i}.jpg`,
                embeddings: { [MAP]: Array.from({ length: 4 }, (_, d) => Math.sin(i + d)) },
            })),
        });
        await post(`/datasets/${source}/embeddings/coordinates?field_name=${MAP}`, (ids as number[]).map((sampleId, i) => ({ sample_id: sampleId, x: i % 3, y: Math.floor(i / 3) })));
        await post(`/datasets/${source}/embeddings/recompute-viz-rank?field_name=${MAP}&full=true`);
        const follower = await post('/followers', { name: `e2e-layouts-${S}` });
        followerId = follower.id;
        await apiFetch(cookie, `/followers/${follower.id}/datasets/${source}`, { method: 'PUT', body: JSON.stringify({ tags: 'both', views: 'primary' }) });
        linkId = (await post('/primaries', { url: API, token: follower.token })).id;
        // The job runner syncs about once a minute.
        await expect.poll(async () => {
            const listed = await apiFetch(cookie, '/primaries');
            const link = listed.primaries.find((entry: { id: number }) => entry.id === linkId);
            mirrorId = link?.mirrors?.find((entry: { origin_dataset_id: number; samples: number }) => entry.origin_dataset_id === source && entry.samples >= 8)?.dataset_id;
            return mirrorId !== undefined;
        }, { timeout: 240_000, intervals: [3_000] }).toBe(true);

        for (const dims of ['2d', '3d', 'both'] as const) {
            await apiFetch(cookie, `/datasets/${source}`, { method: 'PATCH', body: JSON.stringify({ map_dims: dims }) });
            await expect.poll(async () => (await apiFetch(cookie, `/datasets/${mirrorId}`)).map_dims, { timeout: 200_000, intervals: [3_000] }).toBe(dims);

            await openDataset(page, mirrorId!);
            const select = page.getByTestId('panel-embeddings').locator(`select:has(option[value="${MAP}"])`);
            await select.selectOption(MAP);
            await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/, { timeout: 60_000 });
            await page.getByTestId('embeddings-view-2d').click();
            await expect(page.getByTestId('embeddings-flat-label')).toHaveCount(0);
            await page.getByTestId('embeddings-view-3d').click();
            const none = page.getByTestId('embeddings-3d-none');
            await expect(none).toContainText('has no 3D layout yet');
            await expect(none).toContainText('Making it leaves the 2D map as it is');
            await expect(none).toContainText(`compute_visualization(field_name="${MAP}", dims=3)`);
            await expect(none).not.toContainText('maps are 2D only');
            await expect(page.getByTestId('embeddings-make-3d')).toHaveText('Make 3D layout');
            await expect(page.getByTestId('embeddings-allow-3d')).toHaveCount(0);


            const dialog = await openSettings(page);
            const group = dialog.getByTestId('dataset-map-dims');
            await expect(group.getByRole('radio')).toHaveCount(3);
            for (const radio of [0, 1, 2]) await expect(group.getByRole('radio').nth(radio)).toBeDisabled();
            await expect(group).toContainText('primary');
            await expect(dialog.getByTestId('map-dims-will-remove')).toHaveCount(0);
            await page.keyboard.press('Escape');
        }
    } finally {
        if (linkId !== undefined) await apiFetch(cookie, `/primaries/${linkId}`, { method: 'DELETE' });
        if (mirrorId !== undefined) await apiFetch(cookie, `/datasets/${mirrorId}`, { method: 'DELETE' });
        if (followerId !== undefined) await apiFetch(cookie, `/followers/${followerId}`, { method: 'DELETE' });
        await apiFetch(cookie, `/datasets/${source}`, { method: 'DELETE' });
    }
});
