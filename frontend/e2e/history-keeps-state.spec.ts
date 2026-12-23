import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { PRODUCTION_BUILD, traverse } from './history-helpers';
import { drawSquare, showMap } from './reload-keeps-filters-helpers';
import {
    Recorder, RscGate, SNAP_BANNER, SNAP_COMPARE, SNAP_PATH, TOTAL, addIdxStage, anotherDataset, backLink, datasetPath, dsScreen,
    entryKey, entryNow, fixtureId, hasPageKeys, homeCard, humanPause, keepsAddress, keysBack, landed, lassoLeftHalf,
    liveAddressOff, move, pageIdle, routerSettled, stepTo, rscNow, searchSnapshot, settleStep, snapScreen, snapshotRoutes, soft, tickFirst,
    type DsScreen, type InPage, type Rec,
} from './history-keeps-state-helpers';

// A history step keeps the page's saved state (g35, rules 1, 2 and 4). After a new document (a reload), the first Back
// or Forward to an older step whose stored router tree does not match its address makes Next's router ask again and
// rewrite that entry with its own two keys alone: the page's state on it is gone. Each test here places that by
// events and checks, by a recorder below every wrapper of the history methods, that no write leaves an entry of the
// page without the page's keys, and, on the screen and in history.state, that each step shows its own state; with the
// router's answers fast and late (held until a person's pause on the step is over). On main these fail at their rule.
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'parallel', timeout: 120_000 });
test.afterEach(async ({ page }) => {
    RscGate.releaseAll();
    await page.evaluate(() => (window as unknown as { __g35?: InPage }).__g35?.releaseAddress()).catch(() => undefined);
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

type Speed = 'fast' | 'late';
const LATE = 'the router\'s request is held while a person stays on the step: longer than the page\'s 300 ms save, 400 ms '
    + 'history timer and 600 ms after a Back or Forward, so its answer comes after them';

/**
 * A Back or Forward to the entry `key`, the router's requests answered at once (fast) or held until a person's pause on
 * the step is over (late); then until the router has done what they lead to. The move must ask the server: that is
 * the condition these tests are about.
 */
async function arrive(page: Page, rec: Recorder, gate: RscGate, direction: 'back' | 'forward', key: string, speed: Speed): Promise<Rec> {
    const since = await rscNow(page);
    const from = rec.recs.length;
    const length = await page.evaluate(() => history.length);
    if (speed === 'late') gate.hold(() => true);
    await traverse(page, direction);
    const arrival = await rec.arrived(key, from);
    if (speed === 'late') {
        await expect.poll(() => gate.asked.length, { message: 'precondition: the move asked the server (its request held)' }).toBeGreaterThan(0);
        await humanPause(page, 1_000, LATE);
        gate.release();
    }
    await routerSettled(page, since, 1);
    // The router's rewrite of the entry arrived at, as an event: its retry asked (the second request since the arrival),
    // then its write on that entry. (A new document of the page, which the development server may load, ends it.)
    const rewrote = () => {
        const after = rec.recs.slice(rec.recs.indexOf(arrival) + 1);
        if (after.some((r) => r.kind === 'doc')) return true;
        const asked = after.filter((r) => r.kind === 'rsc' && r.phase === 'asked' && !r.prefetch);
        if (asked.length < 2) return false;
        return after.slice(after.indexOf(asked[1]) + 1).some((r) => landed(r) && r.key === key && r.url != null);
    };
    await expect.poll(rewrote, { message: `precondition: the router asked again and rewrote the entry arrived at\n${rec.told(arrival, 30)}`, timeout: 20_000 }).toBe(true);
    await pageIdle(page);
    soft(await page.evaluate(() => history.length), 'the tab has the entries it had (nothing pushed)').toBe(length);
    return arrival;
}

/** Rule 1's first check: no write left an entry of the page without the page's keys. */
function expectNoLoss(rec: Recorder) {
    const losses = rec.losses().map((r) => `${r.doc}#${r.seq} ${r.name} on ${r.key} data=[${(r.dataKeys ?? []).join(',')}]`);
    soft(losses, `rule 1: no write by the router left an entry of the page without the page's keys\n${rec.told()}`).toEqual([]);
}

const shown = (s: DsScreen | null) => s && { total: s.total, chips: s.chips, selected: s.selected };
const addressQ = (page: Page) => new URL(page.url()).searchParams.get('q');

test.describe('rule 1: the dataset page', () => {
    for (const speed of ['fast', 'late'] as const) {
        test(`live address off, opened from a q= link: after a reload, Back to an older step shows and keeps its filters (answers ${speed})`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            await liveAddressOff(page);
            // Opened from a link: the router's tree keeps the link's search while the address becomes the bare path,
            // so after a reload the older steps' trees don't match.
            await page.goto(`${datasetPath(fixtureId())}?q=${encodeURIComponent('idx >= 3')}`);
            await settleStep(page, false, { total: 9, stages: ['idx >= 3'], q: '' });
            await addIdxStage(page, '>=', '6');
            await settleStep(page, false, { total: 6, stages: ['idx >= 3', 'idx >= 6'], q: '' });
            await addIdxStage(page, '<', '9');
            const last = { total: 3, stages: ['idx >= 3', 'idx >= 6', 'idx < 9'], q: '' };
            await settleStep(page, false, last);
            const [, e1] = await keysBack(page);
            await page.reload();
            await settleStep(page, false, last);

            await arrive(page, rec, gate, 'back', e1, speed);
            expectNoLoss(rec);
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 1: the entry arrived at holds its own filters' })
                .toEqual(['idx >= 3', 'idx >= 6']);
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 1: the step shows its own filters' }).toEqual({ total: 6, chips: 2, selected: 0 });

            // Every step once more: Forward, then Back to it again.
            await move(page, 'forward');
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 1: Forward shows the last step' }).toEqual({ total: 3, chips: 3, selected: 0 });
            await move(page, 'back');
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 1: Back again shows the step\'s own filters' }).toEqual({ total: 6, chips: 2, selected: 0 });
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 1: its entry still holds them' }).toEqual(['idx >= 3', 'idx >= 6']);
        });

        test(`live address on: after a reload, Back to the step with a ticked sample shows and keeps the tick (answers ${speed})`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            await page.goto(datasetPath(fixtureId()));
            await settleStep(page, true, { total: TOTAL, stages: [], q: '' });
            await addIdxStage(page, '>=', '6');
            await settleStep(page, true, { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' });
            // The tick is held only by its entry: the address names the filters alone.
            await tickFirst(page);
            await settleStep(page, true, { total: 6, stages: ['idx >= 6'], selected: 1, q: 'idx >= 6' });
            await addIdxStage(page, '<', '9');
            const last = { total: 3, stages: ['idx >= 6', 'idx < 9'], selected: 1, q: 'idx >= 6 AND idx < 9' };
            await settleStep(page, true, last);
            const [, ticked] = await keysBack(page);
            await page.reload();
            await settleStep(page, true, last);

            await arrive(page, rec, gate, 'back', ticked, speed);
            expectNoLoss(rec);
            await soft.poll(async () => {
                const fr = (await entryNow(page))?.fr;
                return fr ? { stages: fr.stages, selected: fr.selected } : null;
            }, { message: 'rule 1: the entry arrived at holds its filters and its tick' }).toEqual({ stages: ['idx >= 6'], selected: 1 });
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 1: the step shows its filters and its tick' }).toEqual({ total: 6, chips: 1, selected: 1 });
            await soft.poll(() => addressQ(page), { message: 'rule 1: and its address' }).toBe('idx >= 6');

            await move(page, 'back');
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 1: Back shows the step before, untick' }).toEqual({ total: 6, chips: 1, selected: 0 });
            await move(page, 'forward');
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 1: Forward again shows the tick' }).toEqual({ total: 6, chips: 1, selected: 1 });
            await soft.poll(async () => (await entryNow(page))?.fr?.selected ?? null, { message: 'rule 1: its entry still holds the tick' }).toBe(1);
        });

        test(`live address on, every kind of state a step holds (filters, tick, lasso, polygon): after a reload, Back to the lasso keeps it (answers ${speed}; needs the map)`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            await page.goto(datasetPath(fixtureId()));
            await settleStep(page, true, { total: TOTAL, stages: [], q: '' });
            await addIdxStage(page, '>=', '6');
            await settleStep(page, true, { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' });
            await tickFirst(page);
            await settleStep(page, true, { total: 6, stages: ['idx >= 6'], selected: 1, q: 'idx >= 6' });
            await addIdxStage(page, '<', '9');
            await settleStep(page, true, { total: 3, stages: ['idx >= 6', 'idx < 9'], selected: 1, q: 'idx >= 6 AND idx < 9' });
            // The lasso's entry holds the samples it caught (brushedIds); the polygon's, the region.
            await lassoLeftHalf(page);
            await expect(page.getByTestId('draft-filters').getByText('Embeddings region')).toBeVisible({ timeout: 10_000 });
            await expect.poll(async () => (await entryNow(page))?.fr?.brushed ?? 0, { message: 'the lasso\'s entry' }).toBeGreaterThan(0);
            const lasso = await dsScreen(page);
            const map = await showMap(page);
            test.skip(!map, 'No Mapbox token configured: the polygon step needs the map');
            await drawSquare(page, map!);
            await expect(page.getByTestId('draft-filters').getByText('Map region', { exact: true })).toBeVisible({ timeout: 10_000 });
            await expect.poll(async () => (await entryNow(page))?.fr?.polygon ?? false, { message: 'the polygon\'s entry' }).toBe(true);
            const [, lassoKey] = await keysBack(page);
            await page.reload();
            await expect(page.getByTestId('draft-filters').getByText('Map region', { exact: true })).toBeVisible({ timeout: 30_000 });
            await routerSettled(page, await rscNow(page));

            const view = (s: DsScreen | null) => s && { total: s.total, chips: s.chips, selected: s.selected, lasso: s.lasso, polygon: s.polygon };
            await arrive(page, rec, gate, 'back', lassoKey, speed);
            expectNoLoss(rec);
            await soft.poll(async () => {
                const fr = (await entryNow(page))?.fr;
                return fr ? { brushed: fr.brushed > 0, polygon: fr.polygon } : null;
            }, { message: 'rule 1: the entry arrived at holds its lasso and no polygon' }).toEqual({ brushed: true, polygon: false });
            await soft.poll(async () => view(await dsScreen(page)), { message: 'rule 1: the step shows its lasso, no polygon' }).toEqual(view(lasso));

            await move(page, 'back');
            await move(page, 'forward');
            await soft.poll(async () => view(await dsScreen(page)), { message: 'rule 1: Back and Forward again show the lasso' }).toEqual(view(lasso));
        });

        test(`live address on: after a reload, Forward to an opened sample keeps its mark, and Escape goes Back (answers ${speed})`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            await page.goto(datasetPath(fixtureId()));
            await settleStep(page, true, { total: TOTAL, stages: [], q: '' });
            await addIdxStage(page, '>=', '6');
            const filtered = { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' };
            await settleStep(page, true, filtered);
            const before = await entryKey(page);
            await page.getByTestId('panel-grid').getByTestId('grid-cell').first().click();
            const heading = page.getByRole('heading', { name: /^Sample \d+$/ });
            await expect(heading).toBeVisible({ timeout: 15_000 });
            const name = (await heading.textContent())!.trim();
            await expect.poll(async () => (await entryNow(page))?.fr?.samplePushed ?? false, { message: 'the opening\'s entry and its mark' }).toBe(true);
            const opened = await entryKey(page);
            await page.keyboard.press('Escape');
            await expect(page.getByRole('dialog')).toHaveCount(0);
            await expect.poll(() => entryKey(page), { message: 'Escape went Back' }).toBe(before);
            await page.reload();
            await settleStep(page, true, filtered);
            const length = await page.evaluate(() => history.length);

            await arrive(page, rec, gate, 'forward', opened!, speed);
            expectNoLoss(rec);
            await soft(page.getByRole('heading', { name, exact: true }), 'rule 1: Forward reopens the sample').toBeVisible();
            await soft.poll(async () => (await entryNow(page))?.fr?.samplePushed ?? null, { message: 'rule 3: the opened sample\'s entry keeps its mark' }).toBe(true);
            await page.keyboard.press('Escape');
            await soft(page.getByRole('dialog'), 'the sample closes').toHaveCount(0);
            await soft.poll(() => entryKey(page), { message: 'rule 3: Escape on the reopened sample goes Back' }).toBe(before);
            soft(await page.evaluate(() => history.length), 'rule 3: and adds no entry').toBe(length);
        });
    }
});

test.describe('rule 1: the saved-version browser', () => {
    for (const speed of ['fast', 'late'] as const) {
        test(`live address off, opened from a Compare link: after a reload, Back to the search keeps the search, page and Compare filter (answers ${speed})`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            await snapshotRoutes(page, false);
            await page.goto(SNAP_COMPARE);
            await expect(page.getByText(SNAP_BANNER)).toBeVisible();
            await expect.poll(() => new URL(page.url()).search, { message: 'the link\'s parameters left the address' }).toBe('');
            await searchSnapshot(page, 'train');
            await expect.poll(() => snapScreen(page)).toEqual({ search: 'train', page: 1, sample: null, compare: true });
            await page.getByRole('button', { name: 'Next page' }).click();
            await expect.poll(() => snapScreen(page)).toEqual({ search: 'train', page: 2, sample: null, compare: true });
            await expect.poll(async () => new URLSearchParams((await entryNow(page))?.q ?? '').get('page')).toBe('2');
            const [, searched] = await keysBack(page);
            await page.reload();
            await expect.poll(() => snapScreen(page)).toEqual({ search: 'train', page: 2, sample: null, compare: true });
            await routerSettled(page, await rscNow(page));

            const query = async () => Object.fromEntries(new URLSearchParams((await entryNow(page))?.q ?? ''));
            const own = { change_type: 'removed', diff_base: '40', diff_target: '41', search: 'train' };
            await arrive(page, rec, gate, 'back', searched, speed);
            expectNoLoss(rec);
            await soft.poll(query, { message: 'rule 1: the entry arrived at holds its search and Compare filter' }).toEqual(own);
            await soft.poll(() => snapScreen(page), { message: 'rule 1: the step shows them' }).toEqual({ search: 'train', page: 1, sample: null, compare: true });

            await move(page, 'back');
            await soft.poll(() => snapScreen(page), { message: 'rule 1: Back shows the Compare link\'s step' }).toEqual({ search: '', page: 1, sample: null, compare: true });
            await move(page, 'forward');
            await soft.poll(() => snapScreen(page), { message: 'rule 1: Forward to the search again shows it' }).toEqual({ search: 'train', page: 1, sample: null, compare: true });
            await soft.poll(query, { message: 'rule 1: its entry still holds it' }).toEqual(own);
        });

        test(`live address on: after a reload, Forward to an opened sample keeps its mark, and Escape goes Back (answers ${speed})`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            await snapshotRoutes(page, true);
            await page.goto(SNAP_COMPARE);
            await expect(page.getByText(SNAP_BANNER)).toBeVisible();
            await searchSnapshot(page, 'train');
            await expect.poll(() => new URL(page.url()).searchParams.get('search')).toBe('train');
            await page.getByRole('button', { name: 'Next page' }).click();
            await expect.poll(() => snapScreen(page)).toEqual({ search: 'train', page: 2, sample: null, compare: true });
            const secondPage = await entryKey(page);
            await page.getByRole('button', { name: 'Open saved sample 61' }).click();
            const dialog = page.getByRole('dialog');
            await expect(dialog.getByText('Sample 61', { exact: true })).toBeVisible();
            await expect.poll(async () => (await entryNow(page))?.opened ?? false, { message: 'the opening\'s entry and its mark' }).toBe(true);
            const opened = await entryKey(page);
            await page.keyboard.press('Escape');
            await expect(dialog).toHaveCount(0);
            await expect.poll(() => entryKey(page), { message: 'Escape went Back' }).toBe(secondPage);
            await page.reload();
            await expect.poll(() => snapScreen(page)).toEqual({ search: 'train', page: 2, sample: null, compare: true });
            await routerSettled(page, await rscNow(page));
            const length = await page.evaluate(() => history.length);

            await arrive(page, rec, gate, 'forward', opened!, speed);
            expectNoLoss(rec);
            await soft(dialog.getByText('Sample 61', { exact: true }), 'rule 1: Forward reopens the sample').toBeVisible();
            await soft.poll(async () => (await entryNow(page))?.opened ?? false, { message: 'rule 3: the opened sample\'s entry keeps its mark' }).toBe(true);
            await page.keyboard.press('Escape');
            await soft(dialog, 'the sample closes').toHaveCount(0);
            await soft.poll(() => entryKey(page), { message: 'rule 3: Escape on the reopened sample goes Back' }).toBe(secondPage);
            soft(await page.evaluate(() => history.length), 'rule 3: and adds no entry').toBe(length);
        });
    }
});

// Rule 2 (and 7(b)): the page's keys are on the entry the moment the router's rewrite lands. The deterministic case: a
// router refresh (window.next.router, which Next sets for debugging; no app code calls it) rewrites the current entry.
test.describe('rule 2: in the same write', () => {
    const refresh = async (page: Page, rec: Recorder) => {
        const since = await rscNow(page);
        const mark = await rec.mark(page, 'window.next.router.refresh()');
        await page.evaluate(() => (window as unknown as { next: { router: { refresh: () => void } } }).next.router.refresh());
        await routerSettled(page, since, 1);
        // The router's write after its refresh, as an event (it follows the answer by a render).
        await expect.poll(() => rec.since(mark).some((r) => landed(r) && keepsAddress(r) && r.url != null),
            { message: `precondition: the router wrote the entry after its refresh\n${rec.told(mark)}`, timeout: 15_000 }).toBe(true);
        await pageIdle(page);
        const writes = rec.since(mark).filter(landed);
        soft(writes.filter((r) => !hasPageKeys(r.after)).map((r) => `${r.doc}#${r.seq} ${r.name} data=[${(r.dataKeys ?? []).join(',')}]`),
            `rule 2: every write since the refresh, the router's included, left the page's keys on the entry\n${rec.told(mark)}`).toEqual([]);
        return mark;
    };
    /** A Back and a Forward at once (each as soon as the page has the arrival), then until the router has settled. */
    const backAndForward = async (page: Page, rec: Recorder, back: string, forward: string) => {
        const since = await rscNow(page);
        const length = await page.evaluate(() => history.length);
        let from = rec.recs.length;
        await traverse(page, 'back');
        await rec.arrived(back, from);
        from = rec.recs.length;
        await traverse(page, 'forward');
        await rec.arrived(forward, from);
        await routerSettled(page, since);
        soft(await page.evaluate(() => history.length), 'the tab has the entries it had (nothing pushed)').toBe(length);
    };

    for (const live of [true, false]) {
        test(`the dataset page, live address ${live ? 'on' : 'off'}: after a router refresh its entry still holds the filters, and a quick Back and Forward show them`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            if (!live) await liveAddressOff(page);
            await page.goto(datasetPath(fixtureId()));
            await settleStep(page, live, { total: TOTAL, stages: [], q: '' });
            await addIdxStage(page, '>=', '6');
            await settleStep(page, live, { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' });
            const [filtered, opened] = await keysBack(page);

            const mark = await refresh(page, rec);
            soft(rec.since(mark).filter((r) => landed(r) && r.after?.fr && JSON.stringify(r.after.fr.stages) !== '["idx >= 6"]').length,
                'rule 2: the entry kept its own filters through every write').toBe(0);
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 2: the entry holds the filters' }).toEqual(['idx >= 6']);

            await backAndForward(page, rec, opened, filtered);
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 2: Forward right after shows the filters' }).toEqual({ total: 6, chips: 1, selected: 0 });
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 2: and its entry still holds them' }).toEqual(['idx >= 6']);
        });
    }

    test('the saved-version browser, live address off: after a router refresh its entry still holds the search, and a quick Back and Forward show it', async ({ page }) => {
        const rec = await Recorder.attach(page);
        await snapshotRoutes(page, false);
        await page.goto(SNAP_PATH);
        await expect.poll(() => snapScreen(page)).toEqual({ search: '', page: 1, sample: null, compare: false });
        await searchSnapshot(page, 'train');
        await expect.poll(() => snapScreen(page)).toEqual({ search: 'train', page: 1, sample: null, compare: false });
        await expect.poll(async () => new URLSearchParams((await entryNow(page))?.q ?? '').get('search')).toBe('train');
        const [searched, opened] = await keysBack(page);

        await refresh(page, rec);
        await soft.poll(async () => new URLSearchParams((await entryNow(page))?.q ?? '').get('search'), { message: 'rule 2: the entry holds the search' }).toBe('train');
        await backAndForward(page, rec, opened, searched);
        await soft.poll(() => snapScreen(page), { message: 'rule 2: Forward right after shows the search' }).toEqual({ search: 'train', page: 1, sample: null, compare: false });
    });

    test('the saved-version browser, live address on: after a router refresh the opened sample keeps its mark, and Escape goes Back', async ({ page }) => {
        const rec = await Recorder.attach(page);
        await snapshotRoutes(page, true);
        await page.goto(SNAP_PATH);
        await expect.poll(() => snapScreen(page)).toEqual({ search: '', page: 1, sample: null, compare: false });
        const before = await entryKey(page);
        await page.getByRole('button', { name: 'Open saved sample 1', exact: true }).click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByText('Sample 1', { exact: true })).toBeVisible();
        await expect.poll(async () => (await entryNow(page))?.opened ?? false).toBe(true);

        await refresh(page, rec);
        await soft.poll(async () => (await entryNow(page))?.opened ?? false, { message: 'rule 2: the entry keeps the mark' }).toBe(true);
        await page.keyboard.press('Escape');
        await soft(dialog, 'the sample closes').toHaveCount(0);
        await soft.poll(() => entryKey(page), { message: 'rule 3: Escape goes Back' }).toBe(before);
    });
});

// Rule 4: arriving by Back or Forward at an entry without the page's keys, the dataset page writes nothing onto it, and
// its debounced write never lands there. The entry is stripped to Next's two keys past every wrapper (as a tab's entries
// were left before this fix); Back to the step before arms the page's write (its restore), and Forward goes to the
// stripped entry at once, as soon as the page shows the step it went Back to.
test.describe('rule 4: an entry without the page\'s keys', () => {
    for (const live of [true, false]) {
        test(`live address ${live ? 'on' : 'off'}: Back then Forward at once to a stripped entry: the write armed by the Back lands nowhere, and the screen is kept (rule 5)`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            if (!live) await liveAddressOff(page);
            await page.goto(datasetPath(fixtureId()));
            await settleStep(page, live, { total: TOTAL, stages: [], q: '' });
            await addIdxStage(page, '>=', '6');
            await settleStep(page, live, { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' });
            await addIdxStage(page, '>=', '9');
            await settleStep(page, live, { total: 3, stages: ['idx >= 6', 'idx >= 9'], q: 'idx >= 6 AND idx >= 9' });
            const [stripped] = await keysBack(page);
            const address = await page.evaluate(() => `${location.pathname}${location.search}`);
            await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.strip());
            expect((await entryNow(page))?.own, 'precondition: the entry holds none of the page\'s keys').toEqual([]);
            const length = await page.evaluate(() => history.length);

            // In the page: Back, then Forward as soon as it shows the step before (one chip): its write is armed.
            const at = await page.evaluate(async () => {
                const g35 = (window as unknown as { __g35: InPage }).__g35;
                const popped = () => new Promise<void>((resolve) => addEventListener('popstate', () => resolve(), { once: true }));
                g35.mark('Back to the step before');
                let arrived = popped();
                history.back();
                await arrived;
                await g35.until(() => document.querySelectorAll('[data-testid="query-stage-chip"]').length === 1);
                await new Promise((resolve) => setTimeout(resolve, 0));
                const forward = g35.mark('Forward at once to the stripped entry');
                arrived = popped();
                history.forward();
                await arrived;
                return forward;
            });
            const forward = await rec.find(at);
            await humanPause(page, 1_500, 'the page\'s own 300 ms save, 400 ms history timer and 600 ms after the Back come due');
            await routerSettled(page, await rscNow(page));

            const written = rec.since(forward).filter((r) => landed(r) && r.key === stripped && (hasPageKeys(r.after) || !keepsAddress(r)));
            soft(written.map((r) => `${r.doc}#${r.seq} ${r.name} url=${r.url}`), `rule 4: the page wrote nothing onto the entry without its keys\n${rec.told(forward)}`).toEqual([]);
            soft(await entryKey(page), 'the tab is on the stripped entry').toBe(stripped);
            soft(await page.evaluate(() => history.length), 'the tab has the entries it had (nothing pushed)').toBe(length);
            soft((await entryNow(page))?.own, 'rule 4: the entry still holds none of the page\'s keys').toEqual([]);
            soft(await page.evaluate(() => `${location.pathname}${location.search}`), 'rule 4: its address is not written').toBe(address);
            await soft.poll(async () => shown(await dsScreen(page)), { message: 'rule 5: the screen keeps what it showed' }).toEqual({ total: 6, chips: 1, selected: 0 });
        });
    }
});

// Rule 4 (D4, D6 2) and (D5 iii): another DATASET's entry. The tab arrives by Back or Forward (three entries at once, over
// the home page) at the first dataset's step while the second dataset's page is still mounted: the page left behind
// takes none of that state (not on its screen, not in what it keeps for its own dataset: the filters saved for it and
// the tab's kept entry, as the recorder sees them written, and read back by opening it again) and writes nothing onto the
// entry; once the route commits, the dataset arrived at shows its own state from its own entry; and the tab's entries are
// as they were, each with its own state. The page left behind is hydrated in this document (a reload on it), its
// router's answer for the arrival held until a person's pause is over (late) or let through (fast); and, as a control,
// mounted inside the app (no reload; the router answers from memory).
test.describe('rule 4: another dataset\'s entry', () => {
    const other = anotherDataset();
    const FIRST = { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' };  // the fixture dataset's step
    const SECOND = { total: 3, stages: ['idx < 3'], q: 'idx < 3' };  // the other dataset's step
    const NONE = { total: TOTAL, stages: [] as string[], q: '' };

    const cases = [
        { direction: 'back', live: true, speed: 'late', hydrated: true },
        { direction: 'forward', live: true, speed: 'late', hydrated: true },
        { direction: 'back', live: false, speed: 'late', hydrated: true },
        { direction: 'back', live: true, speed: 'fast', hydrated: true },
        { direction: 'back', live: true, speed: 'fast', hydrated: false },
    ] as const;
    for (const { direction, live, speed, hydrated } of cases) {
        const placed = hydrated ? `hydrated in this document (reloaded), answers ${speed}` : 'mounted inside the app (no reload)';
        test(`the page left behind ${placed}, live address ${live ? 'on' : 'off'}, by ${direction === 'back' ? 'Back' : 'Forward'}: it takes none of the other dataset's state, and that dataset shows its own`, async ({ page }) => {
            test.setTimeout(180_000);
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            gate.blockPrefetch = true;
            if (!live) await liveAddressOff(page);
            const first = fixtureId();
            const second = other.id();
            // A dataset opened, then its step made.
            const open = async (step: typeof FIRST, op: string, value: string) => {
                await settleStep(page, live, NONE);
                await addIdxStage(page, op, value);
                await settleStep(page, live, step);
            };
            // Out by the page's own link to the home page, then in to the dataset `to` by its card.
            const viaHome = async (to: number) => {
                await backLink(page).click();
                await expect(homeCard(page, to)).toBeVisible({ timeout: 20_000 });
                await homeCard(page, to).click();
                await expect.poll(() => new URL(page.url()).pathname).toBe(datasetPath(to));
            };
            // The entries passed over, in the order a step-by-step return meets them, with what each shows.
            type Passed = { key: string; path: string; step: typeof FIRST | null };
            let arrivedKey: string;
            let passed: Passed[];
            if (direction === 'back') {
                // [first, its step, home, second, its step]; (a reload on the second's step;) then Back three at once.
                await page.goto(datasetPath(first));
                await open(FIRST, '>=', '6');
                arrivedKey = (await entryKey(page))!;
                await viaHome(second);
                await open(SECOND, '<', '3');
                const [secondStep, secondOpened, home] = await keysBack(page);
                passed = [
                    { key: home, path: '/', step: null },
                    { key: secondOpened, path: datasetPath(second), step: NONE },
                    { key: secondStep, path: datasetPath(second), step: SECOND },
                ];
            } else {
                // [second, its step, home, first, its step]; Back three at once to the second's step; a reload there;
                // then Forward three at once.
                await page.goto(datasetPath(second));
                await open(SECOND, '<', '3');
                await viaHome(first);
                await open(FIRST, '>=', '6');
                const [firstStep, firstOpened, home] = await keysBack(page);
                arrivedKey = firstStep;
                passed = [
                    { key: firstOpened, path: datasetPath(first), step: NONE },
                    { key: home, path: '/', step: null },
                ];
                await page.evaluate(() => history.go(-3));
                await expect.poll(() => new URL(page.url()).pathname).toBe(datasetPath(second));
                await settleStep(page, live, SECOND);
                passed.push({ key: (await entryKey(page))!, path: datasetPath(second), step: SECOND });
            }
            if (hydrated) {
                await page.reload();
                await settleStep(page, live, SECOND);
            }
            expect(await page.evaluate((key) => JSON.parse(localStorage.getItem(key) ?? 'null')?.viewStages?.length ?? null, `fridge-filters-${second}`),
                'precondition: the filters saved for the second dataset are its own (one stage)').toBe(1);
            const length = await page.evaluate(() => history.length);

            const late = speed === 'late';
            if (late) gate.hold((path) => path === datasetPath(first));
            const since = await rscNow(page);
            const from = rec.recs.length;
            const go = await rec.mark(page, `${direction} three entries at once, to the first dataset's step`);
            await page.evaluate((steps) => history.go(steps), direction === 'back' ? -3 : 3);
            const arrival = await rec.arrived(arrivedKey, from);
            expect(arrival.kind, 'precondition: the arrival is in the same document').toBe('pop');
            const arrivedEntry = arrival.state?.fr?.entryId ?? null;
            if (late) {
                await expect.poll(() => gate.asked.length, { message: 'precondition: the router asks the server for the first dataset (held)' }).toBeGreaterThan(0);
                await humanPause(page, 1_000, 'the server is slow; meanwhile the page left behind runs its own 300 ms save and 400 ms history timer');
                // The page left behind, still mounted.
                soft(new URL(page.url()).pathname, 'the address is the first dataset\'s entry').toBe(datasetPath(first));
                await soft.poll(async () => {
                    const s = await dsScreen(page);
                    return s && { total: s.total, chips: s.chips };
                }, { message: 'rule 4 (D4): the page left behind shows its own state, not the other dataset\'s' }).toEqual({ total: SECOND.total, chips: 1 });
                const onEntry = rec.since(go).filter((r) => landed(r) && r.key === arrivedKey);
                soft(onEntry.map((r) => `${r.doc}#${r.seq} ${r.name} url=${r.url}`), `rule 4 (D4): the page left behind wrote nothing onto the entry arrived at\n${rec.told(go)}`).toEqual([]);
                gate.release();
            }
            // The route commits: the first dataset shows its own state, from its own entry (D5 iii).
            await routerSettled(page, since, hydrated ? 1 : 0);
            await soft.poll(async () => {
                const s = await dsScreen(page);
                return s && { path: s.path, total: s.total, chips: s.chips };
            }, { message: 'rule 4 (D5 iii): the dataset arrived at shows its own state' }).toEqual({ path: datasetPath(first), total: FIRST.total, chips: 1 });
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 4 (D5 iii): from its own entry' }).toEqual(FIRST.stages);
            if (live) await soft.poll(() => addressQ(page), { message: 'rule 4 (D5 iii): with its own address' }).toBe(FIRST.q);
            soft(await page.evaluate(() => history.length), 'rule 4: the tab has the entries it had (nothing pushed)').toBe(length);

            // What the page left behind kept for its own dataset, as written since the move.
            const written = rec.since(go).filter((r) => r.kind === 'storage');
            const saved = written.filter((r) => r.area === 'local' && r.path === `fridge-filters-${second}` && JSON.stringify(r.stages) !== JSON.stringify(SECOND.stages));
            soft(saved.map((r) => `${r.doc}#${r.seq} ${JSON.stringify(r.stages)}`), `rule 4 (D4): the filters it saved for its own dataset are its own\n${rec.told(go)}`).toEqual([]);
            const kept = written.filter((r) => r.area === 'session' && r.path === 'fridge-kept-entry' && r.datasetId === second && r.entryId === arrivedEntry);
            soft(kept.map((r) => `${r.doc}#${r.seq} dataset=${r.datasetId} entry=${r.entryId}`), `rule 4 (D4): the tab's kept entry never names the other dataset's entry as its own dataset's\n${rec.told(go)}`).toEqual([]);
            console.log(`g35 rule 4 (D4): ${JSON.stringify({ placed, live, direction, server: PRODUCTION_BUILD ? 'next start' : 'next dev', savedAsOwn: saved.map((r) => r.stages), keptAsOwn: kept.length })}`);

            // What the page left behind kept for its dataset, read back by opening that dataset again, in another tab of
            // the same browser (a new entry: it opens on the filters saved for it; this tab's entries stay as they are).
            const reader = await page.context().newPage();
            try {
                await reader.goto(datasetPath(second));
                await soft.poll(async () => {
                    const s = await dsScreen(reader);
                    return s && { total: s.total, chips: s.chips };
                }, { message: 'rule 4 (D4): opened again, the other dataset shows its own saved filters' }).toEqual({ total: SECOND.total, chips: 1 });
            } finally {
                await reader.close();
            }

            // The entries passed over are there, one step at a time, each with its own state.
            for (const entry of passed) {
                const there = await stepTo(page, rec, direction === 'back' ? 1 : -1, entry.key);
                soft(there, `rule 4: a step ${direction === 'back' ? 'Forward' : 'Back'} returns to the entry that was there (${entry.path})\n${rec.told(go, 30)}`).toBe(true);
                if (!entry.step) {
                    soft(new URL(page.url()).pathname, 'the home page').toBe('/');
                    continue;
                }
                const step = entry.step;
                await soft.poll(async () => {
                    const s = await dsScreen(page);
                    return s && { path: s.path, total: s.total, chips: s.chips };
                }, { message: `rule 4: that entry shows its own state (${entry.path})` }).toEqual({ path: entry.path, total: step.total, chips: step.stages.length });
                await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: `rule 4: and holds it (${entry.path})` }).toEqual(step.stages);
            }
        });
    }
});
