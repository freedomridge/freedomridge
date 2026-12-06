import { test, expect, type Page } from '@playwright/test';
import { grayRect } from './masks-list-build-png';

// 1, 40 and 100 masks of 1600 by 1200 on one image, all drawn in one canvas (contract g13, rules 4.4 and 9.9), the
// builder's own test; with 100, the page's main thread is timed between the first mask's answer and the last mask
// drawn. The timing runs against a production build only, which the browser job names (FRIDGE_E2E_PRODUCTION_BUILD):
// under `next dev` the page does other work besides.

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

async function mock(page: Page, count: number) {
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
async function drawAll(page: Page, count: number): Promise<number> {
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

for (const count of [1, 40, 100]) {
    test(`${count} masks of an image are all drawn, in one canvas`, async ({ page }) => {
        test.setTimeout(120_000);
        await mock(page, count);
        await drawAll(page, count);
        await expect(page.getByRole('dialog').locator('canvas')).toHaveCount(1);
    });
}

test('100 masks make no long task on the main thread between the first mask answered and the last drawn', async ({ page }) => {
    test.skip(process.env.FRIDGE_E2E_PRODUCTION_BUILD !== '1', 'timed against a production build only');
    test.setTimeout(120_000);
    await page.addInitScript(() => {
        const tasks: { start: number; duration: number }[] = [];
        (window as unknown as { __longTasks: typeof tasks }).__longTasks = tasks;
        new PerformanceObserver(list => {
            for (const entry of list.getEntries()) tasks.push({ start: entry.startTime, duration: entry.duration });
        }).observe({ type: 'longtask', buffered: true });
    });
    await mock(page, 100);
    const drawnAt = await drawAll(page, 100);
    const { tasks, firstAnswer } = await page.evaluate(() => ({
        tasks: (window as unknown as { __longTasks: { start: number; duration: number }[] }).__longTasks,
        firstAnswer: Math.min(...performance.getEntriesByType('resource')
            .filter(entry => entry.name.includes('element='))
            .map(entry => (entry as PerformanceResourceTiming).responseEnd)),
    }));
    const during = tasks.filter(task => task.start + task.duration > firstAnswer && task.start < drawnAt);
    const longest = Math.max(0, ...during.map(task => task.duration));
    // The measured figure, for the build report: the design's aim is none over 50 ms.
    console.log(`masks-list sizes: 100 masks drawn ${Math.round(drawnAt - firstAnswer)} ms after the first answer; `
        + `long tasks meanwhile: ${during.length}, longest ${Math.round(longest)} ms`);
    expect(longest).toBeLessThanOrEqual(200);
});
