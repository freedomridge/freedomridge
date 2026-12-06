import { test, expect, type Page } from '@playwright/test';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { openDataset } from './access-helpers';
import { AUTH_STATE } from './helpers';
import { gray, png } from './masks-list-build-png';

// With an overlay on, a grid cell's image stays the grid's own tile image (contract g13, rule 5.2): it loads lazily
// and is asked for again when a load fails, for a box field as for a masks list. It was a plain image that loaded at
// once whether its cell was on screen or not, and stayed blank after one failed load. A real dataset; its pictures
// are made here and served for its media requests.
test.use({ storageState: AUTH_STATE });

const IMAGE = png({ width: 40, height: 30, colorType: 2, samples: () => [90, 90, 90] });
const MASK = gray(40, 30, x => (x < 20 ? 255 : 0));

/** Each cell's image: its loading attribute, the retry it shows, and whether it loaded. */
async function cellImages(page: Page) {
    return page.evaluate(() => [...document.querySelectorAll<HTMLImageElement>('[data-testid="grid-cell"] img')]
        .map(img => ({ loading: img.getAttribute('loading'), retried: img.dataset.retryAttempt ?? null, loaded: img.complete && img.naturalWidth > 0 })));
}

test('with a box field or a masks list on, a cell image loads lazily and is asked for again when it fails', async ({ page }) => {
    const cookie = await adminLogin();
    const stamp = Date.now();
    const dataset = await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-cell-image-${stamp}` }) });
    try {
        await apiFetch(cookie, `/datasets/${dataset.id}/samples`, {
            method: 'POST',
            body: JSON.stringify({
                samples: [
                    { filepath: `boxes-${stamp}.jpg`, metadata: { boxes: [{ label: 'car', bbox: [0.1, 0.1, 0.3, 0.3], id: 'b' }] } },
                    { filepath: `masks-${stamp}.jpg`, metadata: { instances: [{ maskPath: `m-${stamp}.png`, label: 'cup', id: 'a' }] } },
                ],
            }),
        });
        await expect.poll(async () => {
            const fields = await apiFetch(cookie, `/datasets/${dataset.id}/field-stats`);
            return fields.filter((f: { name: string; type: string }) => ['boxes', 'instances'].includes(f.name)).map((f: { type: string }) => f.type).sort();
        }, { timeout: 30_000 }).toEqual(['detections', 'masks']);
        // A cell image's first load fails, as a cancelled or dropped load does; asked for again (retry=N), it is answered.
        await page.route('**/api/samples/*/media**', route => {
            const url = new URL(route.request().url());
            if (url.searchParams.get('field')?.endsWith('.maskPath')) return route.fulfill({ contentType: 'image/png', body: MASK });
            return url.searchParams.has('retry') ? route.fulfill({ contentType: 'image/png', body: IMAGE }) : route.abort('failed');
        });
        await openDataset(page, dataset.id);
        const sidebar = page.getByTestId('panel-filters');
        for (const field of ['boxes', 'instances']) {
            await sidebar.getByTestId(`overlay-toggle-${field}`).click();
            await expect(sidebar.getByTestId(`overlay-toggle-${field}`)).toHaveAttribute('aria-pressed', 'true');
        }
        await expect(page.getByTestId('grid-cell')).toHaveCount(2);
        await expect.poll(async () => (await cellImages(page)).filter(img => img.loaded).length, { timeout: 20_000 }).toBe(2);
        expect(await cellImages(page)).toEqual([
            { loading: 'lazy', retried: '1', loaded: true },
            { loading: 'lazy', retried: '1', loaded: true },
        ]);
        // The box is drawn on its cell's image, as before.
        await expect(page.getByTestId('grid-cell').locator('rect[fill="none"][stroke]')).toHaveCount(1);
    } finally {
        await deleteDatasetAndWait(cookie, dataset.id);
    }
});
