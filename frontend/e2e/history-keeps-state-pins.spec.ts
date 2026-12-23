import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import {
    DATASET_ENTRY_KEYS, NEXT_KEYS, Recorder, SNAP_PATH, TOTAL, addIdxStage, addressSettled, anotherDataset, backLink, datasetPath,
    dsScreen, entryKey, entryNow, fixtureId, hasPageKeys, homeCard, humanPause, keepsAddress, keysBack, landed, liveAddressOff, move, pageIdle,
    routerSettled, rscNow, searchSnapshot, settleStep, snapScreen, snapshotRoutes, soft, stepTo, type InPage, type Rec,
} from './history-keeps-state-helpers';

// Pins of g35 that hold on main and must keep holding: nothing of a page is carried where it does not belong (rule 3),
// a push and a write the router did not make pass exactly as made (rule 3), the opened sample's entry and its mark
// (rule 3), what each entry records and when (rule 8), an entry without the page's keys keeps the screen and gets no
// write when no write was armed (rule 5), and a carry that throws or is refused never makes a write fail (rule 6).
// The recorder (history-keeps-state-helpers.ts) sees every history write as it reaches the browser.
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'parallel', timeout: 120_000 });
test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

const STEP = { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' };

/** The dataset page opened, and a filter applied: its step settled. */
async function filtered(page: Page, live: boolean) {
    if (!live) await liveAddressOff(page);
    await page.goto(datasetPath(fixtureId()));
    await settleStep(page, live, { total: TOTAL, stages: [], q: '' });
    await addIdxStage(page, '>=', '6');
    await settleStep(page, live, STEP);
}

/** The ids of the entries the dataset page wrote at its own path. */
const ownEntryIds = (rec: Recorder, path: string) => new Set(rec.recs
    .filter((r) => landed(r) && r.after?.fr?.entryId && new URL(r.href!).pathname === path)
    .map((r) => r.after!.fr!.entryId!));

/** Writes since `mark` that left an entry of another path holding one of the page's own entries. */
const carriedElsewhere = (rec: Recorder, mark: Rec, path: string, ids: Set<string>) => rec.since(mark)
    .filter((r) => landed(r) && new URL(r.href!).pathname !== path && (r.after?.fr?.entryId ? ids.has(r.after.fr.entryId) : false))
    .map((r) => `${r.doc}#${r.seq} ${r.name} at ${new URL(r.href!).pathname}`);

test.describe('rule 3: a navigation out carries none of the page\'s keys', () => {
    for (const live of [true, false]) {
        test(`the page's link out to the home page, live address ${live ? 'on' : 'off'}`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            await filtered(page, live);
            const path = datasetPath(fixtureId());
            const ids = ownEntryIds(rec, path);
            const since = await rscNow(page);
            const leave = await rec.mark(page, 'the link out');
            await backLink(page).click();
            await expect(homeCard(page, fixtureId())).toBeVisible({ timeout: 20_000 });
            await routerSettled(page, since);
            expect(new URL(page.url()).pathname).toBe('/');
            soft((await entryNow(page))?.own, 'rule 3: the home page\'s entry holds none of the page\'s keys').toEqual([]);
            soft(carriedElsewhere(rec, leave, path, ids), `rule 3: nothing of the page was written on another page's entry\n${rec.told(leave)}`).toEqual([]);
        });

        test(`router.replace to the home page (no app code calls it; Next's router as useRouter gives it), live address ${live ? 'on' : 'off'}`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            await filtered(page, live);
            const path = datasetPath(fixtureId());
            const ids = ownEntryIds(rec, path);
            const length = await page.evaluate(() => history.length);
            const [, before] = await keysBack(page);
            const since = await rscNow(page);
            const leave = await rec.mark(page, 'router.replace(/)');
            await page.evaluate(() => (window as unknown as { next: { router: { replace: (href: string) => void } } }).next.router.replace('/'));
            await expect(homeCard(page, fixtureId())).toBeVisible({ timeout: 20_000 });
            await routerSettled(page, since);
            expect(new URL(page.url()).pathname).toBe('/');
            soft((await entryNow(page))?.own, 'rule 3: the entry it replaced holds none of the page\'s keys').toEqual([]);
            soft(await page.evaluate(() => history.length), 'a replace adds no entry').toBe(length);
            soft(carriedElsewhere(rec, leave, path, ids), `rule 3: nothing of the page was written on another page's entry\n${rec.told(leave)}`).toEqual([]);
            // (D8) Back from the page arrived at goes to the entry before the one replaced, which shows its own state.
            soft(await stepTo(page, rec, -1, before), 'rule 10 (D8): Back goes to the entry before the one replaced').toBe(true);
            await soft.poll(async () => {
                const s = await dsScreen(page);
                return s && { path: s.path, total: s.total, chips: s.chips };
            }, { message: 'rule 10 (D8): that entry shows its own state' }).toEqual({ path, total: TOTAL, chips: 0 });
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 10 (D8): and holds it' }).toEqual([]);
        });
    }

    test('the app\'s own router.push (the user menu\'s API Tokens)', async ({ page }) => {
        const rec = await Recorder.attach(page);
        await filtered(page, true);
        const path = datasetPath(fixtureId());
        const ids = ownEntryIds(rec, path);
        const since = await rscNow(page);
        await page.getByRole('button', { name: 'User menu' }).click();
        const leave = await rec.mark(page, 'API Tokens');
        await page.getByRole('menuitem', { name: 'API Tokens' }).click();
        await expect(page.getByRole('heading', { name: 'API Tokens' })).toBeVisible({ timeout: 20_000 });
        await routerSettled(page, since);
        soft((await entryNow(page))?.own, 'rule 3: the new entry holds none of the page\'s keys').toEqual([]);
        soft(carriedElsewhere(rec, leave, path, ids), `rule 3: nothing of the page was written on another page's entry\n${rec.told(leave)}`).toEqual([]);
    });

    test('the saved-version browser\'s link back to the dataset, live address off', async ({ page }) => {
        const rec = await Recorder.attach(page);
        await snapshotRoutes(page, false);
        await page.goto(SNAP_PATH);
        await expect.poll(() => snapScreen(page)).toEqual({ search: '', page: 1, sample: null, compare: false });
        await searchSnapshot(page, 'train');
        await expect.poll(async () => new URLSearchParams((await entryNow(page))?.q ?? '').get('search')).toBe('train');
        const since = await rscNow(page);
        const leave = await rec.mark(page, 'Back to current dataset');
        await page.getByRole('link', { name: 'Back to current dataset' }).click();
        await expect.poll(() => new URL(page.url()).pathname, { timeout: 20_000 }).toBe('/datasets/1');
        await routerSettled(page, since);
        const snapshotKeys = rec.since(leave).filter((r) => landed(r) && new URL(r.href!).pathname !== SNAP_PATH
            && (r.after?.own ?? []).some((name) => name === 'fridgeSnapshotQuery' || name === 'fridgeSnapshotSampleOpened'));
        soft(snapshotKeys.map((r) => `${r.doc}#${r.seq} ${r.name}`), `rule 3: the dataset's entry holds none of the saved-version browser's keys\n${rec.told(leave)}`).toEqual([]);
    });

    test.describe('to another dataset', () => {
        const other = anotherDataset();
        test('router.push to another dataset: its entry is its own, nothing of the first carried', async ({ page }) => {
            const rec = await Recorder.attach(page);
            await filtered(page, true);
            const path = datasetPath(fixtureId());
            const ids = ownEntryIds(rec, path);
            const since = await rscNow(page);
            const leave = await rec.mark(page, 'router.push to another dataset');
            await page.evaluate((to) => (window as unknown as { next: { router: { push: (href: string) => void } } }).next.router.push(to), datasetPath(other.id()));
            await expect.poll(() => new URL(page.url()).pathname, { timeout: 20_000 }).toBe(datasetPath(other.id()));
            await settleStep(page, true, { total: TOTAL, stages: [], q: '' });
            await routerSettled(page, since);
            const entry = await entryNow(page);
            soft(entry?.fr?.stages, 'rule 3: the other dataset\'s entry holds its own (no) filters').toEqual([]);
            soft(entry?.fr?.entryId ? ids.has(entry.fr.entryId) : false, 'rule 3: it is not one of the first dataset\'s entries').toBe(false);
            soft(carriedElsewhere(rec, leave, path, ids), `rule 3: nothing of the first dataset was written on the other's entry\n${rec.told(leave)}`).toEqual([]);
        });
    });
});

// Rule 3: a write that pushes, that holds a key of the app, or that changes the address passes exactly as it was made.
// Each is made by the test through the page's own history methods (every wrapper in the chain), on a dataset step.
test.describe('rule 3: writes pass exactly as they were made', () => {
    test('a push: the new entry holds exactly what was pushed', async ({ page }) => {
        const rec = await Recorder.attach(page);
        await filtered(page, true);
        const keys = await page.evaluate(() => {
            const state = history.state as Record<string, unknown>;
            history.pushState({ __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: state.__PRIVATE_NEXTJS_INTERNALS_TREE }, '');
            return Object.keys(history.state as object).sort();
        });
        soft(keys, 'rule 3: a push is never touched').toEqual(NEXT_KEYS);
        const pushed = rec.recs.filter((r) => landed(r) && r.name === 'pushState').at(-1);
        soft(pushed?.after?.keys, 'rule 3: as it reached the browser').toEqual(NEXT_KEYS);
    });

    test('a replace whose state holds a key of the app: the entry holds exactly that state', async ({ page }) => {
        await Recorder.attach(page);
        await filtered(page, true);
        const state = await page.evaluate(() => {
            const before = history.state as Record<string, unknown>;
            history.replaceState({ __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: before.__PRIVATE_NEXTJS_INTERNALS_TREE, g35Spec: 'as written' }, '');
            const after = history.state as Record<string, unknown>;
            return { keys: Object.keys(after).sort(), value: after.g35Spec };
        });
        soft(state, 'rule 3: a write holding a key of the app passes exactly as made').toEqual({ keys: [...NEXT_KEYS, 'g35Spec'], value: 'as written' });
    });

    test('a replace that changes the address: the entry holds exactly that state', async ({ page }) => {
        await Recorder.attach(page);
        await filtered(page, true);
        const state = await page.evaluate(() => {
            const before = history.state as Record<string, unknown>;
            history.replaceState({ __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: before.__PRIVATE_NEXTJS_INTERNALS_TREE }, '', `${location.pathname}?g35-spec=1`);
            return { keys: Object.keys(history.state as object).sort(), search: location.search };
        });
        soft(state, 'rule 3: a write that changes the address passes exactly as made').toEqual({ keys: NEXT_KEYS, search: '?g35-spec=1' });
    });
});

// Rule 3 and rule 8: the opened sample's entry and its mark, as documented (one opening makes one entry, closing it goes
// Back, Forward reopens it), and what each entry records.
test.describe('rule 3 and rule 8: the opened sample\'s entry', () => {
    for (const live of [true, false]) {
        test(`the dataset page, live address ${live ? 'on' : 'off'}: one opening, one entry with its mark; Escape goes Back, Forward reopens it`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            await filtered(page, live);
            soft((await entryNow(page))?.own, 'rule 8: a filter\'s entry records what it always did').toEqual(DATASET_ENTRY_KEYS);
            const length = await page.evaluate(() => history.length);
            const open = await rec.mark(page, 'open a sample');
            await page.getByTestId('panel-grid').getByTestId('grid-cell').first().click();
            const heading = page.getByRole('heading', { name: /^Sample \d+$/ });
            await expect(heading).toBeVisible({ timeout: 15_000 });
            const name = (await heading.textContent())!.trim();
            await expect.poll(async () => (await entryNow(page))?.fr?.samplePushed ?? false, { message: 'the opening\'s entry' }).toBe(true);
            if (live) await expect.poll(() => new URL(page.url()).searchParams.get('sample')).toBe(name.replace('Sample ', ''));
            await addressSettled(page);
            soft(rec.since(open).filter((r) => landed(r) && r.name === 'pushState').length, 'rule 3: one opening makes one entry').toBe(1);
            soft(await page.evaluate(() => history.length), 'rule 3: one entry more').toBe(length + 1);
            soft((await entryNow(page))?.own, 'rule 8: the sample\'s entry records what it always did').toEqual(DATASET_ENTRY_KEYS);
            const [sampleEntry, filterEntry] = await keysBack(page);

            await page.keyboard.press('Escape');
            await expect(page.getByRole('dialog')).toHaveCount(0);
            await soft.poll(() => entryKey(page), { message: 'rule 3: Escape goes Back' }).toBe(filterEntry);
            await move(page, 'forward');
            await soft(page.getByRole('heading', { name, exact: true }), 'rule 3: Forward reopens it').toBeVisible();
            soft(await entryKey(page)).toBe(sampleEntry);
            await page.keyboard.press('Escape');
            await expect(page.getByRole('dialog')).toHaveCount(0);
            await soft.poll(() => entryKey(page), { message: 'rule 3: Escape on the reopened sample goes Back' }).toBe(filterEntry);
            soft(await page.evaluate(() => history.length), 'no entry added').toBe(length + 1);
            soft(rec.losses().length, `no entry lost the page's keys\n${rec.told()}`).toBe(0);
        });

        test(`the saved-version browser, live address ${live ? 'on' : 'off'}: one opening, one entry with its mark; Escape goes Back, Forward reopens it`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            await snapshotRoutes(page, live);
            await page.goto(SNAP_PATH);
            await expect.poll(() => snapScreen(page)).toEqual({ search: '', page: 1, sample: null, compare: false });
            await routerSettled(page, await rscNow(page));
            const before = await entryKey(page);
            const length = await page.evaluate(() => history.length);
            const open = await rec.mark(page, 'open a sample');
            await page.getByRole('button', { name: 'Open saved sample 1', exact: true }).click();
            const dialog = page.getByRole('dialog');
            await expect(dialog.getByText('Sample 1', { exact: true })).toBeVisible();
            await expect.poll(async () => (await entryNow(page))?.opened ?? false, { message: 'the opening\'s entry and its mark' }).toBe(true);
            await routerSettled(page, await rscNow(page));
            soft(rec.since(open).filter((r) => landed(r) && r.name === 'pushState').length, 'rule 3: one opening makes one entry').toBe(1);
            soft(await page.evaluate(() => history.length), 'rule 3: one entry more').toBe(length + 1);
            soft((await entryNow(page))?.own, 'rule 8: the sample\'s entry records what it always did')
                .toEqual(live ? ['fridgeSnapshotSampleOpened'] : ['fridgeSnapshotQuery', 'fridgeSnapshotSampleOpened']);
            const opened = await entryKey(page);

            await page.keyboard.press('Escape');
            await expect(dialog).toHaveCount(0);
            await soft.poll(() => entryKey(page), { message: 'rule 3: Escape goes Back' }).toBe(before);
            await move(page, 'forward');
            await soft(dialog.getByText('Sample 1', { exact: true }), 'rule 3: Forward reopens it').toBeVisible();
            soft(await entryKey(page)).toBe(opened);
            await page.keyboard.press('Escape');
            await expect(dialog).toHaveCount(0);
            await soft.poll(() => entryKey(page), { message: 'rule 3: Escape on the reopened sample goes Back' }).toBe(before);
            soft(rec.losses().length, `no entry lost the page's keys\n${rec.told()}`).toBe(0);
        });
    }
});

test('rule 8: a settled filter change makes one entry, written at the page\'s 300 ms save and not before', async ({ page }) => {
    const rec = await Recorder.attach(page);
    await page.goto(datasetPath(fixtureId()));
    await settleStep(page, true, { total: TOTAL, stages: [], q: '' });
    await page.getByRole('button', { name: 'Add Filter' }).click();
    await page.getByPlaceholder('Search fields to filter by...').fill('idx');
    await page.locator('[data-radix-popper-content-wrapper] button:has(span:text-is("idx"))').click();
    const editor = page.locator('[data-radix-popper-content-wrapper]');
    await editor.locator('select').nth(1).selectOption('>=');
    await editor.getByPlaceholder('Value...').fill('6');
    const apply = await rec.mark(page, 'Apply');
    await editor.getByRole('button', { name: 'Apply' }).click();
    await settleStep(page, true, STEP);
    await humanPause(page, 1_000, 'longer than the page\'s 300 ms save and 400 ms history timer: a second entry would come by now');
    const pushes = rec.since(apply).filter((r) => landed(r) && r.name === 'pushState');
    soft(pushes.length, `rule 8: one settled change makes one entry\n${rec.told(apply)}`).toBe(1);
    soft(pushes.length ? Math.round(pushes[0].at - apply.at) >= 300 : false, `rule 8: written at the 300 ms save, not before (${pushes.length ? Math.round(pushes[0].at - apply.at) : '-'} ms)`).toBe(true);
});

// Rule 5, with no write armed: Forward to a stripped entry after the page's timers from the Back have passed. The screen
// keeps what it showed and nothing is written onto the entry (as today).
test.describe('rule 5: an entry without the page\'s keys, no write armed', () => {
    for (const live of [true, false]) {
        test(`live address ${live ? 'on' : 'off'}: Forward to a stripped entry keeps the screen and writes nothing`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            await filtered(page, live);
            await addIdxStage(page, '>=', '9');
            await settleStep(page, live, { total: 3, stages: ['idx >= 6', 'idx >= 9'], q: 'idx >= 6 AND idx >= 9' });
            const [stripped] = await keysBack(page);
            const address = await page.evaluate(() => `${location.pathname}${location.search}`);
            await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.strip());
            expect((await entryNow(page))?.own, 'precondition: the entry holds none of the page\'s keys').toEqual([]);
            const length = await page.evaluate(() => history.length);
            await move(page, 'back');
            await expect.poll(async () => (await dsScreen(page))?.chips).toBe(1);
            await humanPause(page, 1_500, 'the page\'s own timers from the Back (300 ms save, 400 ms history timer, 600 ms after it) come due and pass');
            await addressSettled(page);
            const forward = await rec.mark(page, 'Forward to the stripped entry');
            await move(page, 'forward');
            await humanPause(page, 1_500, 'a person stays: anything the page would write comes by now');
            await routerSettled(page, await rscNow(page));

            const written = rec.since(forward).filter((r) => landed(r) && r.key === stripped && (hasPageKeys(r.after) || !keepsAddress(r)));
            soft(written.map((r) => `${r.doc}#${r.seq} ${r.name} url=${r.url}`), `rule 5: nothing is written onto the entry\n${rec.told(forward)}`).toEqual([]);
            soft((await entryNow(page))?.own, 'rule 5: the entry still holds none of the page\'s keys').toEqual([]);
            soft(await entryKey(page), 'the tab is on the stripped entry').toBe(stripped);
            soft(await page.evaluate(() => history.length), 'the tab has the entries it had (nothing pushed)').toBe(length);
            soft(await page.evaluate(() => `${location.pathname}${location.search}`), 'rule 5: its address is not written').toBe(address);
            await soft.poll(async () => {
                const s = await dsScreen(page);
                return s && { total: s.total, chips: s.chips };
            }, { message: 'rule 5: the screen keeps what it showed' }).toEqual({ total: 6, chips: 1 });
        });
    }
});

// Rule 6: a carry that throws, or a state the browser refuses, never makes the router's write fail: it goes through
// exactly as the router made it, and the page goes on. Forced from the test by the recorder (below every wrapper): while
// armed, a replaceState given an address that carries the page's keys throws. On main the router's write carries none,
// so nothing is refused: the outcome is today's.
test.describe('rule 6: a carry that fails', () => {
    for (const [kind, live] of [['DataCloneError', true], ['DataCloneError', false], ['TypeError', true]] as const) {
        test(`${kind === 'DataCloneError' ? 'the browser refuses the state' : 'the write throws'}, live address ${live ? 'on' : 'off'}: the router's write goes through as it made it, and the page goes on`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const errors: string[] = [];
            page.on('pageerror', (error) => errors.push(String(error)));
            await filtered(page, live);
            const since = await rscNow(page);
            const mark = await rec.mark(page, `${kind} armed; router.refresh()`);
            await page.evaluate((refusal) => {
                (window as unknown as { __g35: InPage }).__g35.refuse(refusal);
                (window as unknown as { next: { router: { refresh: () => void } } }).next.router.refresh();
            }, kind);
            await routerSettled(page, since, 1);
            // The router's write after its refresh, as an event (it follows the answer by a render).
            await expect.poll(() => rec.since(mark).some((r) => landed(r) && keepsAddress(r) && r.url != null),
                { message: `precondition: the router wrote the entry after its refresh\n${rec.told(mark)}`, timeout: 15_000 }).toBe(true);
            await pageIdle(page);
            await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.refuse(null));

            const writes = rec.since(mark).filter((r) => r.kind === 'write');
            for (const refused of writes.filter((r) => r.refused)) {
                const next = writes.slice(writes.indexOf(refused) + 1).find(landed);
                soft(next ? { keys: next.dataKeys, url: next.url } : null, `rule 6: the refused write was made again as the router made it\n${rec.told(mark)}`)
                    .toEqual({ keys: NEXT_KEYS, url: refused.url });
            }
            soft((await entryNow(page))?.keys, 'rule 6: the entry holds what the router wrote').toEqual(NEXT_KEYS);
            soft(errors, 'rule 6: no error reached the page').toEqual([]);
            await soft.poll(async () => {
                const s = await dsScreen(page);
                return s && { total: s.total, chips: s.chips };
            }, { message: 'rule 6: the page still shows its filters' }).toEqual({ total: 6, chips: 1 });

            // And it goes on: another filter applies, and its entry is written.
            await addIdxStage(page, '>=', '9');
            await soft.poll(async () => (await dsScreen(page))?.total ?? null, { message: 'rule 6: a later filter applies' }).toBe(3);
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 6: and its entry is written' }).toEqual(['idx >= 6', 'idx >= 9']);
            if (live) await soft.poll(() => new URL(page.url()).searchParams.get('q'), { message: 'rule 6: with its address' }).toBe('idx >= 6 AND idx >= 9');
        });
    }
});
