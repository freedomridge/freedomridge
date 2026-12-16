import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE, expectTotal, gotoDataset } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import {
    TOTAL, addIdxStage, asksFor, atStart, chips, createDataset, createView, drawSquare, expectAddress, expectEntry,
    historyLength, hold, holdReload, parameters, recordAtStart, recordHistoryWrites, releaseAll, reloadWithStateDropped,
    shown, showMap, writesQuery,
} from './reload-keeps-filters-helpers';

// A reload keeps the filters just applied. The dataset page keeps its filters in the browser's history entry and
// writes the entry's address after it: two requests to the server (filter_query/format, then parse) make the
// address's text. A reload that begins in that window, the browser giving the page none of the entry's state, used to
// open the address before the change as a link: without the filter just applied, in the tab and in the filters saved
// for the dataset. Each test here makes that reload by construction (the browser's own replaceState puts another
// address on the entry as the reload begins, in beforeunload, after which the browser reloads the address from before
// with no state; or the reload's own response is held while the page's own address write lands) and
// checks first that the fault did happen, then that the page opened on the entry. The address's text is held for as
// long as a test needs the address to lag its entry.
test.use({ storageState: AUTH_STATE });
test.describe.configure({ timeout: 120_000 });

let cookie = '';
let plainId = 0;  // TOTAL samples, idx 0 to 11; a public view of idx < 3
let firstThree = { id: 0, slug: '', name: '' };
let viewsId = 0;  // the same samples, with a default view (idx >= 6) and a public view of idx >= 2 and idx < 8
let middle = { id: 0, slug: '', name: '' };

test.beforeAll(async () => {
    test.setTimeout(120_000);
    cookie = await adminLogin();
    const tag = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    plainId = await createDataset(cookie, `e2e-reload-keeps-filters-${tag}`);
    firstThree = await createView(cookie, plainId, `e2e-first-three-${tag}`, [['<', 3]]);
    viewsId = await createDataset(cookie, `e2e-reload-keeps-filters-views-${tag}`);
    const laterHalf = await createView(cookie, viewsId, `e2e-later-half-${tag}`, [['>=', 6]]);
    middle = await createView(cookie, viewsId, `e2e-middle-${tag}`, [['>=', 2], ['<', 8]]);
    await apiFetch(cookie, `/datasets/${viewsId}`, { method: 'PATCH', body: JSON.stringify({ default_view_id: laterHalf.id }) });
});
test.afterAll(async () => {
    if (viewsId) {
        // A default view's row deleted with its dataset would update the sealed dataset row: cleared first.
        await apiFetch(cookie, `/datasets/${viewsId}`, { method: 'PATCH', body: JSON.stringify({ default_view_id: null }) });
        await deleteDatasetAndWait(cookie, viewsId, 120_000);
    }
    if (plainId) await deleteDatasetAndWait(cookie, plainId, 120_000);
});
test.afterEach(async ({ page }) => {
    releaseAll();
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

// Contract section 2, test 1 (rules 1 to 3 and 5): the fault, by construction.
test('a reload as a filter\'s entry is written, before its address, opens on the filter; a new tab opens on it too', async ({ page, context }) => {
    await recordAtStart(page);
    await gotoDataset(page, plainId);
    await expectTotal(page, TOTAL);
    await expectAddress(page, { q: '' });
    // The address's text is held: the entry is written with the filter while the address still says "no filters".
    const format = await hold(page, '**/filter_query/format');
    await addIdxStage(page, '>=', '6');
    await expectTotal(page, 6);
    await expectEntry(page, { stages: ['idx >= 6'] });  // the entry is written
    await expect.poll(() => format.asked((route) => asksFor(route, '>=', 6))).toBeGreaterThan(0);  // its address is being made
    expect(parameters(page)).toEqual({ q: '' });

    await reloadWithStateDropped(page);
    // Today this opens the address before the change as a link: no filters, 12.
    await expectTotal(page, 6);
    await expect(chips(page)).toHaveCount(1);
    // The entry is the page's own: its address is made again.
    format.release();
    await expectAddress(page, { q: 'idx >= 6' });

    // The filters saved for the dataset were not replaced: a new tab, without a link, opens on the filter too.
    const other = await context.newPage();
    try {
        await gotoDataset(other, plainId);
        await expectTotal(other, 6);
        await expect(chips(other)).toHaveCount(1);
    } finally {
        await other.close();
    }
});

// Contract section 2, test 2 (rule 1's second address), the fault's natural shape: the reload's own response is held;
// meanwhile the page's own address write (its parse answer let go) lands in the page that is leaving; then the
// response goes. The reload loads the address it began with, the one the entry recorded before that write.
test('an address written after the reload began: the reload opens on the entry\'s filters', async ({ page }) => {
    await recordAtStart(page);
    const log: string[] = [];
    await recordHistoryWrites(page, log);
    await gotoDataset(page, plainId);
    await expectTotal(page, TOTAL);
    await expectAddress(page, { q: '' });
    const parse = await hold(page, '**/filter_query/parse');
    await addIdxStage(page, '>=', '6');
    await expectTotal(page, 6);
    await expectEntry(page, { stages: ['idx >= 6'] });  // the entry is written
    await expect.poll(() => parse.asked((route) => asksFor(route, '>=', 6))).toBeGreaterThan(0);  // its address's text asked for
    expect(parameters(page)).toEqual({ q: '' });
    const before = await shown(page);

    const reload = await holdReload(page, plainId, log);
    reload.arm();
    const reloading = page.reload();
    await expect.poll(() => log.includes('reload request')).toBe(true);
    parse.release();
    // The page's own address write, made while the reload's response is held: in the page that is leaving. A pass must
    // not be a write that never came.
    await expect.poll(() => log.findIndex((line) => writesQuery(line, 'idx >= 6')), { timeout: 15_000 }).toBeGreaterThan(-1);
    const written = log.findIndex((line) => writesQuery(line, 'idx >= 6'));
    expect(written, `the address write came after the reload began: ${JSON.stringify(log)}`).toBeGreaterThan(log.indexOf('reload request'));
    expect(log.indexOf('beforeunload'), `the page saw the reload begin before it wrote: ${JSON.stringify(log)}`).toBeGreaterThan(-1);
    expect(written).toBeGreaterThan(log.indexOf('beforeunload'));
    reload.release();
    await reloading;

    const start = await atStart(page);
    expect(start.type).toBe('reload');
    expect(start.shown, 'the reload loaded the address it began with').toBe(before);
    expect(start.stateNull, 'the browser gave the reloaded page no state').toBe(true);
    // Today this opens the address before the write as a link: no filters, 12.
    await expectTotal(page, 6);
    await expect(chips(page)).toHaveCount(1);
    await expectAddress(page, { q: 'idx >= 6' });
});

// Contract section 2, test 3 (rule 2: an arrival by Back rewrites the record): Back, then the fault.
test('Back, then the fault: the reload opens the entry Back went to', async ({ page }) => {
    await recordAtStart(page);
    await gotoDataset(page, plainId);
    await expectTotal(page, TOTAL);
    await expectAddress(page, { q: '' });
    // idx >= 6's text is held for the whole test: its entry keeps the address it was written with ("no filters").
    const format = await hold(page, '**/filter_query/format', (route) => asksFor(route, '>=', 6));
    await addIdxStage(page, '>=', '6');
    await expectTotal(page, 6);
    await expect.poll(format.asked).toBeGreaterThan(0);  // the first entry is written
    expect(parameters(page)).toEqual({ q: '' });
    // The second entry, another address: a saved view, whose address arrives.
    await page.getByRole('button', { name: 'Saved Views' }).click();
    await page.getByRole('button', { name: new RegExp(`^${firstThree.name}`) }).click();
    await expectTotal(page, 3);
    await expectAddress(page, { view: firstThree.slug });
    await page.getByRole('button', { name: 'Close Views' }).click();

    await page.goBack();
    await expectTotal(page, 6);
    await expect(chips(page)).toHaveCount(1);
    expect(parameters(page)).toEqual({ q: '' });  // the first entry's address: its own never arrived

    await reloadWithStateDropped(page);
    // Today this opens "no filters" (12); the second entry's state would be 3.
    await expectTotal(page, 6);
    await expect(chips(page)).toHaveCount(1);
    format.release();
    await expectAddress(page, { q: 'idx >= 6' });
});

// Contract section 2, test 4 (rule 5): what opens is this tab's entry, not the filters another tab saved since.
test('another tab\'s filters do not leak into the fault\'s reload', async ({ page, context }) => {
    await recordAtStart(page);
    await gotoDataset(page, plainId);
    await expectTotal(page, TOTAL);
    await expectAddress(page, { q: '' });
    const format = await hold(page, '**/filter_query/format');
    await addIdxStage(page, '>=', '6');
    await expectTotal(page, 6);
    await expectEntry(page, { stages: ['idx >= 6'] });
    await expect.poll(() => format.asked((route) => asksFor(route, '>=', 6))).toBeGreaterThan(0);
    expect(parameters(page)).toEqual({ q: '' });

    // Tab B, the same dataset, opens on the saved filters (idx >= 6) and adds idx >= 9: the saved filters are B's now,
    // as a third tab shows.
    const b = await context.newPage();
    const c = await context.newPage();
    try {
        await gotoDataset(b, plainId);
        await expectTotal(b, 6);
        await addIdxStage(b, '>=', '9');
        await expectTotal(b, 3);
        await expectAddress(b, { q: 'idx >= 6 AND idx >= 9' });
        await gotoDataset(c, plainId);
        await expectTotal(c, 3);
        await expect(chips(c)).toHaveCount(2);
    } finally {
        await b.close();
        await c.close();
    }

    await page.bringToFront();
    await reloadWithStateDropped(page);
    // Today this opens "no filters" (12); the saved filters would be 3, with two chips. Compared by the applied
    // filters: the draft is the saved state's on any reload.
    await expectTotal(page, 6);
    await expect(chips(page)).toHaveCount(1);
    format.release();
    await expectAddress(page, { q: 'idx >= 6' });
});

// Contract section 2, test 6 (rule 3: the page opens as if the browser had given the entry back): everything the
// entry holds comes back, and the dataset's default view is not put on top. Opened from a saved view's link, a filter
// added (its text held, so the address stays the view's), then what each part adds.
test.describe('everything the entry holds comes back', () => {
    // The view's stages and idx != 4, as the entry holds them.
    const stages = ['idx >= 2', 'idx < 8', 'idx != 4'];
    // The view of idx 2 to 7 opened, and idx != 4 added: 5 samples, three chips, the view's link still the address.
    async function openTheViewAndAddAFilter(page: Page) {
        await recordAtStart(page);
        await page.goto(`/datasets/${viewsId}?view=${middle.slug}`);
        await expectTotal(page, 6);
        await expectAddress(page, { view: middle.slug });
        const format = await hold(page, '**/filter_query/format');
        await addIdxStage(page, '!=', '4');
        await expectTotal(page, 5);
        await expectEntry(page, { stages });  // its entry is written
        await expect.poll(() => format.asked((route) => asksFor(route, '!=', 4))).toBeGreaterThan(0);  // its address is being made
        await expect(page.getByTestId('panel-grid').getByTestId('grid-cell')).toHaveCount(5, { timeout: 15_000 });
        return format;
    }
    async function expectTheFilters(page: Page) {
        // Today the reload opens the view's link: 6, two chips.
        await expectTotal(page, 5);
        await expect(chips(page)).toHaveCount(3);
        await expect(page.getByTestId('default-view-label')).toHaveCount(0);
    }

    test('a selection, and the saved view the filters came from', async ({ page }) => {
        await openTheViewAndAddAFilter(page);
        await page.getByTestId('panel-grid').getByTestId('grid-cell').first().click({ modifiers: ['ControlOrMeta'] });
        await expect(page.getByTestId('grid-selection-count')).toContainText('1 selected');
        await expectEntry(page, { stages, selected: 1 });  // the selection's entry
        expect(parameters(page)).toEqual({ view: middle.slug });

        await reloadWithStateDropped(page);
        await expectTheFilters(page);
        await expect(page.getByTestId('grid-selection-count')).toContainText('1 selected');
        await page.getByRole('button', { name: 'Saved Views' }).click();
        await expect(page.getByTestId('view-source')).toContainText(`“${middle.name}”`);
    });

    test('an open sample', async ({ page }) => {
        await openTheViewAndAddAFilter(page);
        const length = await historyLength(page);
        await page.getByTestId('panel-grid').getByTestId('grid-cell').first().click();
        const heading = page.getByRole('heading', { name: /^Sample \d+$/ });
        await expect(heading).toBeVisible({ timeout: 10_000 });
        const name = (await heading.textContent())!.trim();
        await expect.poll(() => historyLength(page)).toBeGreaterThan(length);  // opening it wrote its entry
        expect(parameters(page)).toEqual({ view: middle.slug });

        await reloadWithStateDropped(page);
        await expectTheFilters(page);
        await expect(page.getByRole('heading', { name, exact: true })).toBeVisible({ timeout: 20_000 });
    });

    test('a drawn polygon', async ({ page }) => {
        await recordAtStart(page);
        await page.goto(`/datasets/${viewsId}?view=${middle.slug}`);
        await expectTotal(page, 6);
        await expectAddress(page, { view: middle.slug });
        const map = await showMap(page);
        test.skip(!map, 'No Mapbox token configured');
        const format = await hold(page, '**/filter_query/format');
        await addIdxStage(page, '!=', '4');
        await expectTotal(page, 5);
        await expectEntry(page, { stages });
        await expect.poll(() => format.asked((route) => asksFor(route, '!=', 4))).toBeGreaterThan(0);
        await drawSquare(page, map!);
        const region = page.getByTestId('draft-filters').getByText('Map region', { exact: true });
        await expect(region).toBeVisible();
        await expectEntry(page, { stages, polygon: true });  // the polygon's entry
        expect(parameters(page)).toEqual({ view: middle.slug });

        await reloadWithStateDropped(page);
        await expectTheFilters(page);
        await expect(region).toBeVisible();
    });
});
