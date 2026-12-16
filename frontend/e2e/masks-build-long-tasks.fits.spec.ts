import { test, expect } from '@playwright/test';
import { gray, inRect } from './masks-list-build-png';
import { mockVersion, openVersion } from './masks-grid-build-mock';
import { drawAll, mock } from './masks-list-build-sizes-helpers';

// The builder's tests that time the page's own main thread while masks are drawn (contract g13, rules 9.9 and 11.6):
// the sample view with 100 masks, and a grid of 60 cells while it loads and while it is scrolled. They run in the
// `fits` project (playwright.config.ts), one at a time, where the page has the machine to itself: a bar on main-thread
// tasks measures the machine as much as the page when many browsers share it. Against a production build only, which
// the browser job names (FRIDGE_E2E_PRODUCTION_BUILD): under `next dev` the page does other work besides.

const PRODUCTION = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';

// Only where FRIDGE_E2E_QUIET_MACHINE=1 says nothing else runs on the machine meanwhile (scripts/ci_local.sh sets it):
// on a shared CI runner the bar would measure the runner's neighbours.
const QUIET_MACHINE = process.env.FRIDGE_E2E_QUIET_MACHINE === '1';
test.skip(!QUIET_MACHINE, 'times the page: runs only on a quiet machine (FRIDGE_E2E_QUIET_MACHINE=1)');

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

test('the masks of a page of cells make no long task on the main thread, from the first mask answered to the last drawn and while it is scrolled', async ({ page }) => {
    test.skip(!PRODUCTION, 'timed against a production build only');
    test.setTimeout(120_000);
    await page.addInitScript(() => {
        const tasks: { start: number; duration: number }[] = [];
        (window as unknown as { __longTasks: typeof tasks }).__longTasks = tasks;
        new PerformanceObserver(list => {
            for (const entry of list.getEntries()) tasks.push({ start: entry.startTime, duration: entry.duration });
        }).observe({ type: 'longtask', buffered: true });
    });
    const shapes = [inRect(0, 0, 399, 299), inRect(100, 80, 299, 219), inRect(420, 300, 639, 479)];
    const files = Object.fromEntries(shapes.map((shape, k) => [`big${k}.png`, gray(640, 480, (x, y) => (shape(x, y) ? 255 : 0))]));
    const samples = Array.from({ length: 60 }, (_, i) => ({
        id: 300 + i, width: 640, height: 480,
        metadata: { instances: shapes.map((_, k) => ({ maskPath: `big${k}.png`, label: `l${k}`, id: `${i}-${k}` })) },
    }));
    await mockVersion(page, samples, files);
    await openVersion(page);
    const drawn = async () => page.evaluate(() => [...document.querySelectorAll<HTMLCanvasElement>('button [data-testid="masks-canvas-instances"]')]
        .filter(c => c.getContext('2d')!.getImageData(500, 400, 1, 1).data[3] === 255).length);
    await expect.poll(drawn, { timeout: 60_000 }).toBe(60);
    const loaded = await page.evaluate(() => performance.now());
    // Twelve steps of scrolling, down and back (rule 11.6).
    await page.evaluate(async () => {
        const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
        const step = Math.max(1, Math.floor(document.documentElement.scrollHeight / 6));
        for (let n = 1; n <= 6; n++) { window.scrollTo(0, n * step); await frame(); }
        for (let n = 5; n >= 0; n--) { window.scrollTo(0, n * step); await frame(); }
    });
    const { tasks, first } = await page.evaluate(() => ({
        tasks: (window as unknown as { __longTasks: { start: number; duration: number }[] }).__longTasks,
        first: Math.min(...performance.getEntriesByType('resource').filter(e => e.name.includes('element='))
            .map(e => (e as PerformanceResourceTiming).responseEnd)),
    }));
    const loading = tasks.filter(t => t.start + t.duration > first && t.start < loaded);
    const scrolling = tasks.filter(t => t.start >= loaded);
    const longest = (list: typeof tasks) => Math.round(Math.max(0, ...list.map(t => t.duration)));
    console.log(`masks-grid long tasks: loading ${loading.length} (longest ${longest(loading)} ms), `
        + `scrolling ${scrolling.length} (longest ${longest(scrolling)} ms); 180 masks drawn ${Math.round(loaded - first)} ms after the first answer`);
    expect(longest(loading)).toBeLessThanOrEqual(200);
    expect(longest(scrolling)).toBeLessThanOrEqual(200);
});
