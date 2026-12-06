// A version's grid (contract g13, pull request (b), rule 5.5 with 9.13): the version page's own grid (60 cells, all
// in the page, whole images, every overlay on) draws the version's lists by section 5's rules: each cell's masks in
// one canvas of its picture's size, asked with the version (`version_id`), whole, within the page's bound of 16 at
// once. Written from the contract, not from the code. The version's API is answered by the test (as
// snapshot-browser.spec.ts and mask-overlay.spec.ts answer it); the media route by masks-grid-helpers.ts.
import { test, expect } from '@playwright/test';
import { centre, image, maskFile, type Metadata, type Rect, type Size } from './masks-list-helpers';
import { heldNow, letGoOfGrid, mostInFlight, releaseUntil, routeGrid, undrawn } from './masks-grid-helpers';

test.afterEach(async ({ page }) => {
    await letGoOfGrid();
    await page.unrouteAll({ behavior: 'wait' });
});

const RED = '#ff0000', GREEN = '#00ff00';
const FULL: Size = { width: 64, height: 48 };
const LEFT: Rect = { x: 4, y: 4, w: 24, h: 40 }, RIGHT: Rect = { x: 36, y: 4, w: 24, h: 40 };

test("a version's own grid draws each cell's masks from the version, asked with it, whole, at most 16 at once", async ({ page }) => {
    test.setTimeout(180_000);
    const ids = Array.from({ length: 60 }, (_, k) => 1000 + k);
    const metadata: Metadata = { masks: [{ maskPath: 'm/left.png', label: 'cake', id: 'l' }, { maskPath: 'm/right.png', label: 'cup', id: 'r' }] };
    const items = ids.map(id => ({ id, version_id: 41, filepath: `saved-${id}.png`, media_type: 'image', tags: [], metadata }));
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({ json: {
                id: 41, name: 'v1', sample_count: 60, include_metadata: true, snapshot_format: 3, created_at: '2026-12-01T12:00:00Z',
                dataset_snapshot: {
                    name: 'Masks', media_fields: ['filepath'], grid_media_field: 'filepath', modal_media_field: 'filepath',
                    segmentation_config: { color_scheme: { fields: { masks: { valueColors: { cake: RED, cup: GREEN } } } } },
                    fields: [{ field_name: 'masks', field_type: 'list' }],
                },
            } });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            await route.fulfill({ json: { items, total: items.length } });
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
    const media = await routeGrid(page, {
        metadata: Object.fromEntries(ids.map(id => [id, metadata])),
        picture: () => image(FULL),
        files: { 'm/left.png': maskFile(FULL, LEFT), 'm/right.png': maskFile(FULL, RIGHT) },
        hold: true,
    });
    await page.goto('/datasets/1/versions/41');
    await expect(page.getByText('60 matching samples')).toBeVisible({ timeout: 20_000 });
    await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(16);
    const cells = '[aria-label^="Open saved sample "]';
    const expected: [number, number, string][] = [[...centre(LEFT), RED], [...centre(RIGHT), GREEN]];
    await releaseUntil(media, async () => (await undrawn(page, ids, 'masks', FULL, expected, cells)).length === 0, 30_000);
    expect(mostInFlight(media), 'mask requests in flight at once').toBe(16);
    for (const ask of media.masks) {
        expect(ask.versionId, 'asked with the version').toBe('41');
        expect(ask.w, 'asked whole').toBeNull();
    }
    expect(new Set(media.masks.map(ask => `${ask.sampleId} ${ask.element}`)).size).toBe(120);
    // Each cell's canvas has the size of its picture, the whole image here.
    const sizes = await page.locator(cells).evaluateAll(nodes => nodes.map(node => {
        const canvas = node.querySelector('[data-testid="masks-canvas-masks"]') as HTMLCanvasElement | null;
        return canvas ? `${canvas.width}x${canvas.height}` : 'none';
    }));
    expect(new Set(sizes)).toEqual(new Set([`${FULL.width}x${FULL.height}`]));
});
