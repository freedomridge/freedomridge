import { test, expect, type Page, type Route } from '@playwright/test';
import { AUTH_STATE, expectTotal, gotoDataset } from './helpers';
import { adminLogin, deleteDatasetAndWait } from './api';
import {
    TOTAL, addIdxStage, asksFor, atStart, chips, createDataset, expectAddress, historyLength, hold, parameters, recordAtStart,
    releaseAll, reloadWithStateDropped, shown,
} from './reload-keeps-filters-helpers';

// A reload keeps the filters just applied (e2e/reload-keeps-filters.spec.ts): what must NOT change. The tab remembers
// its current entry so that the fault's reload can open on it; these tests pin that this record is never used where
// the page would open otherwise today: a link opened in the tab, an arrival from another page of the app, a record
// that could not be written. They pass before the mend and after it.
test.use({ storageState: AUTH_STATE });
test.describe.configure({ timeout: 120_000 });

let cookie = '';
let datasetId = 0;  // TOTAL samples, idx 0 to 11

test.beforeAll(async () => {
    test.setTimeout(120_000);
    cookie = await adminLogin();
    datasetId = await createDataset(cookie, `e2e-reload-keeps-filters-pins-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`);
});
test.afterAll(async () => {
    if (datasetId) await deleteDatasetAndWait(cookie, datasetId, 120_000);
});
test.afterEach(async ({ page }) => {
    releaseAll();
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

const bare = () => `/datasets/${datasetId}`;

// The dataset opened bare and idx >= 6 applied, its address arrived: the tab now holds the entry (6 samples) as its
// record, and the filters saved for the dataset are idx >= 6.
async function applyIdx6(page: Page) {
    await gotoDataset(page, datasetId);
    await expectTotal(page, TOTAL);
    await expectAddress(page, { q: '' });
    await addIdxStage(page, '>=', '6');
    await expectTotal(page, 6);
    await expectAddress(page, { q: 'idx >= 6' });
}

// Another tab on the dataset opens on the saved filters (idx >= 6) and adds idx >= 9: the saved filters are then
// idx >= 6 AND idx >= 9 (3 samples, two chips), as a third tab opened after it shows.
async function saveIdx6And9InAnotherTab(page: Page) {
    const other = await page.context().newPage();
    const third = await page.context().newPage();
    try {
        await gotoDataset(other, datasetId);
        await expectTotal(other, 6);
        await addIdxStage(other, '>=', '9');
        await expectTotal(other, 3);
        await expectAddress(other, { q: 'idx >= 6 AND idx >= 9' });
        await gotoDataset(third, datasetId);
        await expectTotal(third, 3);
        await expect(chips(third)).toHaveCount(2);
    } finally {
        await other.close();
        await third.close();
    }
    await page.bringToFront();
}

// The setting FRIDGE_LIVE_ADDRESS off, as the frontend server answers with it (its real answer, liveAddress false).
async function liveAddressOff(page: Page) {
    await page.route('**/runtime-config', async (route) => {
        const response = await route.fetch();
        await route.fulfill({ response, json: { ...(await response.json()), liveAddress: false } });
    });
}

// Contract section 2, test 5 (rules 4 and 6): a link opened in a tab that holds a record for the dataset, reloaded
// before the page has given its entry a state, opens the link. The means: the app's settings request (/runtime-config)
// held, so the reload comes after the router's own write and before the page's decision.
test.describe('the link still opens', () => {
    async function openLinkThenReloadBeforeThePageDecides(page: Page, link: string) {
        await recordAtStart(page);
        await applyIdx6(page);
        const keyOfTheRecord = await page.evaluate(() => (window as unknown as { navigation?: { currentEntry?: { key?: string } } }).navigation?.currentEntry?.key);
        const config = await hold(page, '**/runtime-config');
        await page.goto(link, { waitUntil: 'domcontentloaded' });
        await expect.poll(config.asked).toBeGreaterThan(0);
        // The router has written its own state on the entry; the page has not decided how it opens.
        await expect.poll(() => page.evaluate(() => window.history.state !== null)).toBe(true);
        await expect(page.getByTestId('total-samples')).toHaveCount(0);
        const opened = await atStart(page);
        expect(opened.type).toBe('navigate');
        if (opened.navKey !== undefined) expect(opened.navKey, 'the link is a new entry').not.toBe(keyOfTheRecord);
        const address = await shown(page);

        await page.reload({ waitUntil: 'domcontentloaded' });
        const start = await atStart(page);
        expect(start.type).toBe('reload');
        expect(start.shown).toBe(address);
        expect(start.stateNull, 'the router had written its state').toBe(false);
        expect(start.ownState, 'the page had not given its entry a state').toBe(false);
        await expect(page.getByTestId('total-samples')).toHaveCount(0);
        config.release();
    }

    test('a link reloaded before the page gave its entry a state opens the link', async ({ page }) => {
        await openLinkThenReloadBeforeThePageDecides(page, `${bare()}?q=${encodeURIComponent('idx < 3')}`);
        await expectTotal(page, 3);
        await expect(chips(page)).toHaveText([/idx/]);
        await expectAddress(page, { q: 'idx < 3' });
    });

    // Rule 6: the link's address is the record's OLDER address (the one the entry recorded before its last address
    // write: "no filters"), which a new entry holds. The newest would only reuse the entry, as the browser does today.
    test('a link to the address the record held before its last write opens the link, never the record', async ({ page }) => {
        await openLinkThenReloadBeforeThePageDecides(page, `${bare()}?q=`);
        await expectTotal(page, TOTAL);
        await expect(chips(page)).toHaveCount(0);
        await expectAddress(page, { q: '' });
    });
});

// Contract section 2, test 7: pins that pass before and after.
test.describe('pins', () => {
    test('an ordinary reload, the state there, reopens its entry', async ({ page }) => {
        await recordAtStart(page);
        await applyIdx6(page);
        const address = page.url();
        await page.reload();
        const start = await atStart(page);
        expect(start.type).toBe('reload');
        expect(start.ownState).toBe(true);
        await expectTotal(page, 6);
        await expect(chips(page)).toHaveCount(1);
        expect(page.url()).toBe(address);
    });

    test('a reload of a link just opened opens the link\'s filters', async ({ page }) => {
        await applyIdx6(page);
        await page.goto(`${bare()}?q=${encodeURIComponent('idx < 3')}`);
        await expectTotal(page, 3);
        await page.reload();
        await expectTotal(page, 3);
        await expect(chips(page)).toHaveText([/idx/]);
        await expectAddress(page, { q: 'idx < 3' });
    });

    test('Back and Forward step across the entries; a reload in the middle stays there', async ({ page }) => {
        await applyIdx6(page);
        await addIdxStage(page, '>=', '9');
        await expectTotal(page, 3);
        await expectAddress(page, { q: 'idx >= 6 AND idx >= 9' });
        await page.goBack();
        await expectTotal(page, 6);
        await expect(chips(page)).toHaveCount(1);
        await expectAddress(page, { q: 'idx >= 6' });
        await page.goBack();
        await expectTotal(page, TOTAL);
        await expect(chips(page)).toHaveCount(0);
        await expectAddress(page, { q: '' });
        await page.goForward();
        await expectTotal(page, 6);
        await expectAddress(page, { q: 'idx >= 6' });
        await page.reload();
        await expectTotal(page, 6);
        await expect(chips(page)).toHaveCount(1);
        await page.goForward();
        await expectTotal(page, 3);
        await expect(chips(page)).toHaveCount(2);
        await expectAddress(page, { q: 'idx >= 6 AND idx >= 9' });
    });

    // Rule 4: a typed address (here the dataset's own, bare) in a tab that holds a record opens on the saved filters.
    test('a first open of the dataset, typed in a tab that holds a record, opens on the saved filters', async ({ page }) => {
        await recordAtStart(page);
        await applyIdx6(page);
        await saveIdx6And9InAnotherTab(page);
        await page.goto(bare());
        expect((await atStart(page)).type).toBe('navigate');
        await expectTotal(page, 3);
        await expect(chips(page)).toHaveCount(2);
    });

    test('with the address off, a reload reopens the entry as before', async ({ page }) => {
        await liveAddressOff(page);
        await gotoDataset(page, datasetId);
        await expectTotal(page, TOTAL);
        const length = await historyLength(page);
        await addIdxStage(page, '>=', '6');
        await expectTotal(page, 6);
        await expect.poll(() => historyLength(page)).toBeGreaterThan(length);  // the filter's entry
        expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(bare());
        await page.reload();
        await expectTotal(page, 6);
        await expect(chips(page)).toHaveCount(1);
        expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(bare());
    });
});

// Contract section 2, test 8 (rule 3's first condition): an arrival from another page of the app never uses the record,
// though a document loaded by a reload reads `reload` for its whole life. The record is idx >= 6; the saved filters are
// idx >= 6 AND idx >= 9 (another tab's): the dataset opens on them, as today.
test.describe('an arrival inside the app never uses the record', () => {
    const card = (page: Page) => page.locator(`a[href="${bare()}"]`).first();

    // The home page, reloaded, then the dataset's card clicked: a client-side arrival in a document loaded by a reload.
    async function fromTheReloadedHomePage(page: Page, beforeTheClick: () => Promise<void> = async () => undefined) {
        await page.goto('/');
        await expect(card(page)).toBeVisible({ timeout: 20_000 });
        await beforeTheClick();
        await page.reload();
        await expect(card(page)).toBeVisible({ timeout: 20_000 });
        await page.evaluate(() => { (window as unknown as { reloadSpecSameDocument: boolean }).reloadSpecSameDocument = true; });
        await card(page).click();
        await expect.poll(() => new URL(page.url()).pathname).toBe(bare());
    }
    // The arrival was client-side, in the reloaded home page's document.
    async function expectTheSameDocument(page: Page) {
        expect(await page.evaluate(() => ({
            same: (window as unknown as { reloadSpecSameDocument?: boolean }).reloadSpecSameDocument,
            type: (performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined)?.type,
            name: (performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined)?.name,
        }))).toEqual({ same: true, type: 'reload', name: new URL('/', page.url()).href });
    }

    test('the dataset opened from the reloaded home page opens on the saved filters', async ({ page }) => {
        await applyIdx6(page);
        await saveIdx6And9InAnotherTab(page);
        await fromTheReloadedHomePage(page);
        await expectTotal(page, 3);
        await expect(chips(page)).toHaveCount(2);
        await expectTheSameDocument(page);
    });

    // Its hardest shape (review 2): the app's settings request held, so the page decides after the router has pushed
    // the dataset's entry (the address shown is then the address opened), and no Navigation API (window.navigation
    // removed at each document's start), so no entry key tells the entries apart. With the address off every entry
    // records the bare address, which is the card's: only the document's own address (the home page's) is left to
    // tell this arrival from the fault's reload.
    for (const liveAddress of [true, false]) {
        test(`the same with the settings held and no Navigation API (address ${liveAddress ? 'on' : 'off'})`, async ({ page }) => {
            await page.addInitScript(() => {
                for (let o: object | null = window; o; o = Object.getPrototypeOf(o)) {
                    if (Object.getOwnPropertyDescriptor(o, 'navigation')?.configurable) delete (o as { navigation?: unknown }).navigation;
                }
            });
            let holding = false;
            let release: () => void = () => undefined;
            const held = new Promise<void>((resolve) => { release = resolve; });
            let asked = 0;
            await page.route('**/runtime-config', async (route: Route) => {
                if (holding) {
                    asked++;
                    await held;
                }
                const response = await route.fetch().catch(() => null);
                if (!response) return;
                await route.fulfill({ response, json: { ...(await response.json()), liveAddress } }).catch(() => undefined);
            });
            try {
                await gotoDataset(page, datasetId);
                expect(await page.evaluate(() => 'navigation' in window), 'window.navigation is removed').toBe(false);
                await expectTotal(page, TOTAL);
                const length = await historyLength(page);
                await addIdxStage(page, '>=', '6');
                await expectTotal(page, 6);
                await expect.poll(() => historyLength(page)).toBeGreaterThan(length);  // the filter's entry
                if (liveAddress) await expectAddress(page, { q: 'idx >= 6' });
                else expect(await shown(page)).toBe(bare());
                await saveIdx6And9InAnotherTab(page);

                await fromTheReloadedHomePage(page, async () => {
                    holding = true;
                });
                expect(asked, 'the settings request is held').toBeGreaterThan(0);
                // The router has pushed the dataset's entry; the page waits for the settings to decide.
                expect(await shown(page)).toBe(bare());
                await expect(page.getByTestId('total-samples')).toHaveCount(0);
                release();
                await expectTotal(page, 3);
                await expect(chips(page)).toHaveCount(2);
                await expectTheSameDocument(page);
                expect(await page.evaluate(() => 'navigation' in window)).toBe(false);
            } finally {
                release();
            }
        });
    }
});

// Contract section 2, test 9 (rule 2): a record that cannot be written is gone, never left to stand for a newer entry.
// The tab's storage is filled (keys of the test's own) until it refuses a write, between two entries whose addresses
// never arrive: the first (idx >= 6) is recorded, the second (idx >= 9 added) cannot be. The fault's reload then opens
// as today (the address before both: no filters), and never on the first entry's state.
test('a record that cannot be written is gone: the fault\'s reload opens as today, never on an older entry', async ({ page }) => {
    await recordAtStart(page);
    await gotoDataset(page, datasetId);
    await expectTotal(page, TOTAL);
    await expectAddress(page, { q: '' });
    const format = await hold(page, '**/filter_query/format');
    await addIdxStage(page, '>=', '6');
    await expectTotal(page, 6);
    await expect.poll(format.asked).toBeGreaterThan(0);  // the first entry is written

    const refused = await page.evaluate(() => {
        let n = 0;
        for (const size of [1 << 20, 1 << 18, 1 << 16, 1 << 14, 1 << 12, 1 << 10, 256, 64, 16, 4, 1]) {
            const value = 'x'.repeat(size);
            for (;;) {
                try {
                    sessionStorage.setItem(`reload-spec-fill-${n}`, value);
                    n++;
                } catch {
                    break;
                }
            }
        }
        try {
            sessionStorage.setItem('reload-spec-one-more', 'x');
            return false;
        } catch {
            return true;
        }
    });
    expect(refused, 'the tab\'s storage refuses a write').toBe(true);

    await addIdxStage(page, '>=', '9');
    await expectTotal(page, 3);
    await expect.poll(() => format.asked((route) => asksFor(route, '>=', 9))).toBeGreaterThan(0);  // the second entry is written
    expect(parameters(page)).toEqual({ q: '' });

    await reloadWithStateDropped(page);
    await expectTotal(page, TOTAL);
    await expect(chips(page)).toHaveCount(0);
    await expectAddress(page, { q: '' });
});
