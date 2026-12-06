import { expect, type Page } from '@playwright/test';
import { grayRect } from './masks-list-build-png';

// One image of 1600 by 1200 on the version page, with up to 100 masks drawn in one canvas (contract g13, rules 4.4
// and 9.9): the builder's mock and the opening of the sample, shared by masks-list-build-sizes.spec.ts and the timing
// in masks-build-long-tasks.fits.spec.ts.

const W = 1600;
const H = 1200;
// Each mask a rectangle in a cell of its own of a 10 by 10 layout, of a size that varies from mask to mask: about 1 to
// 4% of the picture, as instance masks are. Apart, so each mask's own pixel shows it was drawn.
const RECTS = Array.from({ length: 100 }, (_, i) => {
    const cx = (i % 10) * 160, cy = Math.floor(i / 10) * 120;
    const w = 60 + ((i * 37) % 90), h = 50 + ((i * 53) % 60);
    return { x0: cx + 5, y0: cy + 5, x1: cx + 4 + w, y1: cy + 4 + h };
});
const IMAGE = grayRect(W, H, { x0: 0, y0: 0, x1: W - 1, y1: H - 1 }, 80);
const FILES = RECTS.map(r => grayRect(W, H, r));

export async function mock(page: Page, count: number) {
    const instances = RECTS.slice(0, count).map((_, i) => ({ maskPath: `m${i}.png`, label: `thing ${i % 7}`, id: i }));
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({
                json: {
                    id: 41, name: 'sizes', sample_count: 1, include_metadata: true, snapshot_format: 3, created_at: '2026-12-03T12:00:00Z',
                    dataset_snapshot: { name: 'Sizes', media_fields: ['filepath'], grid_media_field: 'filepath', modal_media_field: 'filepath', segmentation_config: {}, fields: [] },
                },
            });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            await route.fulfill({ json: { items: [{ id: 7, version_id: 41, filepath: 'big.png', media_type: 'image', tags: [], metadata: { instances } }], total: 1 } });
        } else if (url.pathname === '/api/samples/7/media') {
            const element = url.searchParams.get('element');
            await route.fulfill({ contentType: 'image/png', body: element === null ? IMAGE : FILES[Number(element)] });
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
}

/** Opens the sample and waits until every mask's own pixel is drawn; answers the page's clock then. */
export async function drawAll(page: Page, count: number): Promise<number> {
    await page.goto('/datasets/1/versions/41');
    await page.getByRole('button', { name: 'Open saved sample 7' }).click();
    const canvas = page.getByRole('dialog').getByTestId('masks-canvas-instances');
    await expect(canvas).toHaveCount(1);
    const centres = RECTS.slice(0, count).map(r => [Math.floor((r.x0 + r.x1) / 2), Math.floor((r.y0 + r.y1) / 2)]);
    let drawnAt = 0;
    await expect.poll(async () => {
        const [missing, now] = await canvas.evaluate((c: HTMLCanvasElement, points) => {
            const context = c.getContext('2d')!;
            const left = points.filter(([x, y]) => context.getImageData(x, y, 1, 1).data[3] === 0).length;
            return [left, performance.now()];
        }, centres);
        drawnAt = now;
        return missing;
    }, { timeout: 60_000 }).toBe(0);
    // All drawn, and each only where its own rectangle is: the canvas holds their pixels and no other.
    const painted = await canvas.evaluate((c: HTMLCanvasElement) => {
        const data = c.getContext('2d')!.getImageData(0, 0, c.width, c.height).data;
        let n = 0;
        for (let p = 3; p < data.length; p += 4) if (data[p] > 0) n++;
        return [c.width, c.height, n];
    });
    expect(painted).toEqual([W, H, RECTS.slice(0, count).reduce((sum, r) => sum + (r.x1 - r.x0 + 1) * (r.y1 - r.y0 + 1), 0)]);
    return drawnAt;
}

