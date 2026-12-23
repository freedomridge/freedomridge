import { test, expect, type Locator, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { PRODUCTION_BUILD, traverse } from './history-helpers';
import {
    NEXT_KEYS, Recorder, RscGate, SNAP_PATH, TOTAL, addIdxStage, addressSettled, addressOfEntry, anotherDataset, backLink, datasetPath, dsScreen,
    entryKey, entryNow, fixtureId, homeCard, humanPause, keepsAddress, keysBack, landed, pageIdle, pathOf, routerSettled, rscNow, settleStep, stepTo,
    liveAddressOff, snapScreen, snapshotRoutes, soft, type InPage, type Rec,
} from './history-keeps-state-helpers';

// Rule 10 of g35: a navigation away from the page is never undone by the page's own late writes, and the step being left
// keeps its state. The page owes a write as it is left: its address, whose text waits on the server (held back by the
// test until the navigation has started), or its entry, which waits on its own timer (the change made just before the
// navigation, inside that timer). The navigation's own request is held until the page has had every chance to write,
// then let go. Then: the navigation completes, no address write of the page lands after it began, and (for a link or a
// push) coming Back shows the step with the change made just before leaving, its address made again. Each case logs
// what happened as one line ("g35 rule 10: ..."), for the record of what main does. Also: a navigation that stays on the
// page is not leaving (D5 i), and one that starts and is superseded leaves the person on the page (D5 ii).
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'parallel', timeout: 120_000 });
test.afterEach(async ({ page }) => {
    RscGate.releaseAll();
    await page.evaluate(() => (window as unknown as { __g35?: InPage }).__g35?.releaseAddress()).catch(() => undefined);
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

type Way = 'link-prefetched' | 'link' | 'push' | 'push-dataset' | 'replace' | 'back';
type Owed = 'answer' | 'timer';
const WAYS: Record<Way, string> = {
    'link-prefetched': 'the page\'s link out (← Back), prefetched',
    link: 'the page\'s link out (← Back), not prefetched',
    push: 'the app\'s own router.push (the user menu\'s API Tokens)',
    'push-dataset': 'router.push to another dataset (Next\'s router, as useRouter gives it)',
    replace: 'router.replace to the home page (Next\'s router, as useRouter gives it; no app code calls it)',
    back: 'Back two entries at once (the Back button\'s list) to another page\'s entry',
};
const OWED: Record<Owed, string> = {
    answer: 'the address, its text held back by the server until the navigation has started',
    timer: 'the entry of a change made just before, inside the page\'s timer',
};
const TIMERS = 'the server is slow to answer the navigation; meanwhile the page\'s own timers (the 300 ms save, the 400 ms '
    + 'history timer) come due: they are what is under test';

const E0 = { total: TOTAL, stages: [] as string[], q: '' };
const E1 = { total: 6, stages: ['idx >= 6'], q: 'idx >= 6' };
const addressQ = (page: Page) => new URL(page.url()).searchParams.get('q');
const router = 'window.next.router';

/** Until the navigation to `dest` has completed and stayed: the address is the destination's and it shows. */
async function completed(page: Page, dest: string, ready: Locator): Promise<boolean> {
    try {
        await expect.poll(() => new URL(page.url()).pathname, { timeout: 15_000 }).toBe(dest);
        await expect(ready).toBeVisible({ timeout: 15_000 });
        return true;
    } catch {
        return false;
    }
}

const aWrite = (r: Rec) => `${r.doc}#${r.seq} ${r.name} url=${r.url} at ${new URL(r.beforeHref!).pathname}${new URL(r.beforeHref!).search}`;

test.describe('rule 10: leaving the dataset page with a write owed', () => {
    const other = anotherDataset();
    const cases: Array<{ way: Way; owed: Owed; live: boolean }> = [];
    for (const way of Object.keys(WAYS) as Way[]) {
        cases.push({ way, owed: 'answer', live: true }, { way, owed: 'timer', live: true }, { way, owed: 'timer', live: false });
    }
    for (const { way, owed, live } of cases) {
        test(`${WAYS[way]}, owing ${OWED[owed]}, live address ${live ? 'on' : 'off'}`, async ({ page }) => {
            test.skip(way === 'link-prefetched' && !PRODUCTION_BUILD, 'The development server never prefetches a link (Next prefetches on view and hover in production only)');
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            const prefetched = way === 'link-prefetched';
            // Every other way must ask the server for its destination, so that its request can be held.
            gate.blockPrefetch = !prefetched;
            if (!live) await liveAddressOff(page);
            const id = fixtureId();
            const path = datasetPath(id);
            const dest = way === 'push' ? '/settings/tokens' : way === 'push-dataset' ? datasetPath(other.id()) : '/';
            const ready = way === 'push' ? page.getByRole('heading', { name: 'API Tokens' })
                : way === 'push-dataset' ? page.getByTestId('total-samples') : homeCard(page, id);

            await page.goto(path);
            await settleStep(page, live, E0);
            let homeKey = '';
            if (way === 'back') {
                // Another page's entry behind the dataset's, in this document, which the router must ask the server for
                // again: the home page, then the dataset from its card, then a reload (a new document keeps the entries;
                // its router has rendered none of them). The step below goes after it: [.., home, dataset, step], and
                // the way out is Back two entries at once, to the home page.
                await backLink(page).click();
                await expect(homeCard(page, id)).toBeVisible({ timeout: 20_000 });
                await homeCard(page, id).click();
                await settleStep(page, live, E0);
                [, homeKey] = await keysBack(page);
                await page.reload();
                await settleStep(page, live, E0);
            }
            if (prefetched) {
                await expect.poll(async () => {
                    const p = await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.prefetch('/'));
                    return p.started > 0 && p.done === p.started;
                }, { message: 'the link\'s prefetch done', timeout: 30_000 }).toBe(true);
            }

            let leave: Rec;
            let want: typeof E1;
            // The tab's entries as they are when the page is left (for Back: they must all still be there after it).
            let keysBefore: string[] = [];
            let lengthBefore = 0;
            const entriesNow = async () => {
                keysBefore = await keysBack(page);
                lengthBefore = await page.evaluate(() => history.length);
            };
            if (owed === 'answer') {
                // The address of a new filter's step is owed: its text is asked of the server, and held back.
                want = E1;
                await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.holdAddress());
                await addIdxStage(page, '>=', '6');
                await expect.poll(async () => (await dsScreen(page))?.total, { message: 'the filter applied' }).toBe(6);
                await expect.poll(async () => (await entryNow(page))?.fr?.stages, { message: 'its entry is written' }).toEqual(E1.stages);
                await expect.poll(() => page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.address().held), { message: 'precondition: its address text answered, held back' })
                    .toBeGreaterThan(0);
                expect(addressQ(page), 'precondition: the address is still the step before\'s').toBe('');
                await entriesNow();
                if (!prefetched) gate.hold((p) => p === dest);
                leave = await rec.mark(page, `leaving: ${WAYS[way]}`);
                if (way === 'link' || way === 'link-prefetched') await backLink(page).click();
                else if (way === 'push') {
                    await page.getByRole('button', { name: 'User menu' }).click();
                    await page.getByRole('menuitem', { name: 'API Tokens' }).click();
                } else if (way === 'push-dataset') await page.evaluate((to) => (window as unknown as { next: { router: { push: (href: string) => void } } }).next.router.push(to), dest);
                else if (way === 'replace') await page.evaluate(() => (window as unknown as { next: { router: { replace: (href: string) => void } } }).next.router.replace('/'));
                else {
                    const from = rec.recs.length;
                    await page.evaluate(() => history.go(-2));
                    await rec.arrived(homeKey, from);
                }
                if (prefetched) {
                    // A prefetched link out commits without the server: the owed answer comes once it has.
                    await expect.poll(() => new URL(page.url()).pathname, { message: 'the prefetched navigation committed' }).toBe(dest);
                } else {
                    await expect.poll(() => gate.asked.length, { message: 'precondition: the navigation has started (its request held)' }).toBeGreaterThan(0);
                }
                await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.releaseAddress());
                await addressSettled(page);
            } else {
                // A step settled (its entry and address written); then, in one go, a change (its filter removed) and,
                // before the page's timer for it comes due, the navigation away.
                want = way === 'back' ? E1 : E0;
                await addIdxStage(page, '>=', '6');
                await settleStep(page, live, E1);
                if (way === 'push') {
                    await page.getByRole('button', { name: 'User menu' }).click();
                    await expect(page.getByRole('menuitem', { name: 'API Tokens' })).toBeVisible();
                }
                await entriesNow();
                if (!prefetched) gate.hold((p) => p === dest);
                const at = await page.evaluate(async ({ way, dest }) => {
                    const g35 = (window as unknown as { __g35: InPage }).__g35;
                    const next = (window as unknown as { next: { router: { push: (href: string) => void; replace: (href: string) => void } } }).next.router;
                    const chips = () => document.querySelectorAll('[data-testid="query-stage-chip"]').length;
                    const change = g35.mark('change: the filter removed (its chip\'s ✕)');
                    (document.querySelector('[data-testid="query-stage-chip"] button') as HTMLElement).click();
                    await g35.until(() => chips() === 0);
                    await new Promise((resolve) => setTimeout(resolve, 0));
                    const leaving = g35.mark('leaving');
                    if (way === 'link' || way === 'link-prefetched') {
                        g35.click([...document.querySelectorAll('a[href="/"]')].find((a) => a.textContent?.trim() === '← Back')!);
                    } else if (way === 'push') {
                        g35.click([...document.querySelectorAll('[role="menuitem"]')].find((item) => item.textContent?.includes('API Tokens'))!);
                    } else if (way === 'push-dataset') next.push(dest);
                    else if (way === 'replace') next.replace(dest);
                    else history.go(-2);
                    return { change, leaving };
                }, { way, dest });
                const change = await rec.find(at.change);
                leave = await rec.find(at.leaving);
                const early = rec.recs.slice(rec.recs.indexOf(change) + 1, rec.recs.indexOf(leave)).filter((r) => landed(r) && r.after?.fr);
                expect(early.map(aWrite), 'precondition: the page wrote nothing for the change before leaving (its timer was not yet due)').toEqual([]);
                if (!prefetched) await expect.poll(() => gate.asked.length, { message: 'precondition: the navigation has started (its request held)' }).toBeGreaterThan(0);
                await humanPause(page, 1_000, TIMERS);
                await addressSettled(page);
            }

            const since = await rscNow(page);
            gate.release();
            const done = await completed(page, dest, ready);
            await routerSettled(page, since).catch(() => undefined);
            await addressSettled(page).catch(() => undefined);
            const stayed = done && new URL(page.url()).pathname === dest;

            const after = rec.since(leave);
            const addressWrites = after.filter((r) => landed(r) && !keepsAddress(r) && pathOf(r) === path);
            const pageWrites = after.filter((r) => landed(r) && (r.dataKeys ?? []).includes('_fridge'));
            const elsewhere = pageWrites.filter((r) => new URL(r.href!).pathname !== path && (way !== 'push-dataset' || new URL(r.href!).pathname !== dest));
            soft(stayed, `rule 10: the navigation completed (${WAYS[way]})\n${rec.told(leave)}`).toBe(true);
            soft(addressWrites.map(aWrite), `rule 10: no address write of the page landed after the navigation began\n${rec.told(leave)}`).toEqual([]);
            if (way === 'back') {
                soft(pageWrites.filter((r) => new URL(r.href!).pathname !== path).map(aWrite),
                    `rule 10: after Back the page wrote nothing (its armed write is dropped)\n${rec.told(leave)}`).toEqual([]);
                soft(await page.evaluate(() => history.length), 'rule 10: after Back the tab has the entries it had (nothing pushed)').toBe(lengthBefore);
            } else {
                soft(elsewhere.map(aWrite), `rule 10: the page wrote nothing on another page's entry\n${rec.told(leave)}`).toEqual([]);
            }

            if (way === 'replace') {
                // (D8) Leaving by the router's replace, the page writes nothing: the entry is the one the replace takes
                // over, and a push would leave a step behind it. Back goes to the entry before the one replaced.
                const routerOwn = (r: Rec) => r.url != null && pathOf(r) === dest && JSON.stringify(r.dataKeys) === JSON.stringify(NEXT_KEYS);
                soft(after.filter((r) => landed(r) && !routerOwn(r)).map(aWrite), `rule 10 (D8): on a replace away the page wrote nothing after the leave began\n${rec.told(leave)}`).toEqual([]);
                soft(await page.evaluate(() => history.length), 'rule 10 (D8): nothing pushed: the tab has the entries it had').toBe(lengthBefore);
                if (stayed) {
                    soft(await stepTo(page, rec, -1, keysBefore[1]), `rule 10 (D8): Back from the page arrived at goes to the entry before the one replaced\n${rec.told(leave, 30)}`).toBe(true);
                    await soft.poll(async () => {
                        const s = await dsScreen(page);
                        return s && { path: s.path, total: s.total, chips: s.chips };
                    }, { message: 'rule 10 (D8): that entry shows its own state' }).toEqual({ path, total: E0.total, chips: 0 });
                    await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 10 (D8): and holds it' }).toEqual(E0.stages);
                    if (live) await soft.poll(() => addressQ(page), { message: 'rule 10 (D8): with its own address' }).toBe(E0.q);
                }
            }
            const facts: Record<string, unknown> = {
                way, owed, live, server: PRODUCTION_BUILD ? 'next start' : 'next dev',
                completed: stayed,
                lengthChange: (await page.evaluate(() => history.length).catch(() => lengthBefore)) - lengthBefore,
                at: new URL(page.url()).pathname + new URL(page.url()).search,
                navigationRequestsHeld: gate.asked.length,
                pageAddressWritesAfterLeaving: addressWrites.map((r) => r.url),
                pageWritesAfterLeaving: pageWrites.map((r) => `${r.name}${r.url ? ` ${r.url}` : ''} at ${new URL(r.href!).pathname}`),
            };
            if (stayed && way === 'back') {
                // Forward, one entry at a time, returns to the entries that were there: the dataset as opened, then the
                // step left (its change made just before Back is dropped), each with its own state.
                soft(await stepTo(page, rec, 1, keysBefore[1]), `rule 10: Forward returns to the entry that was there (the dataset as opened)\n${rec.told(leave, 30)}`).toBe(true);
                await soft.poll(async () => {
                    const s = await dsScreen(page);
                    return s && { path: s.path, total: s.total, chips: s.chips };
                }, { message: 'rule 10: it shows its own state' }).toEqual({ path, total: E0.total, chips: 0 });
                await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 10: and holds it' }).toEqual(E0.stages);
            }
            if (stayed && way !== 'replace') {
                // Coming back to the step: Back from the destination (for Back: Forward once more).
                if (way === 'back') {
                    soft(await stepTo(page, rec, 1, keysBefore[0]), 'rule 10: Forward again returns to the step left').toBe(true);
                } else {
                    const since = await rscNow(page);
                    await traverse(page, 'back');
                    await routerSettled(page, since).catch(() => undefined);
                }
                const what = way === 'back' ? 'Forward returns to the step, which shows its state (the change made just before Back is dropped)'
                    : 'coming Back shows the step with the change made just before leaving';
                await soft.poll(async () => {
                    const s = await dsScreen(page);
                    return s && { path: s.path, total: s.total, chips: s.chips };
                }, { message: `rule 10: ${what}` }).toEqual({ path, total: want.total, chips: want.stages.length });
                await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 10: its entry holds that state' }).toEqual(want.stages);
                if (live) await soft.poll(() => addressQ(page), { message: 'rule 10: and its address is made again' }).toBe(want.q);
                const s = await dsScreen(page);
                facts.comingBack = s && { path: s.path, total: s.total, chips: s.chips, q: s.q };
            }
            console.log(`g35 rule 10: ${JSON.stringify(facts)}`);
        });
    }
});

// Rule 10 (D4, D6 1): the saved-version browser too. With the live address on, its step (Next, ArrowRight) is written to
// the address on the same entry once the steps pause (its 250 ms timer). Leaving inside that timer: the navigation
// completes and the page writes nothing to its entry after the leave began. The step made just before leaving may be
// dropped (the stated exception): on coming back the entry shows that step or the one before it, never anything else.
// A person can't click out while the sample's view is open: the view (a modal dialog) covers the link. The reachable way
// is the app's own router push (the sign-in redirect when a session ends), placed here through Next's router. The link
// and router.replace are kept as cases of "the navigation completes": the link's case dispatches only a click on the
// link (the event its own code takes; no pointer event, which the open view would take as a click outside it and close
// itself), so it covers the link's code path only. What a person's real click at that place does is the pin after.
// Back to another page's entry is a pin too.
test.describe('rule 10: leaving the saved-version browser inside its step timer', () => {
    type SnapWay = 'push' | 'link' | 'replace' | 'back';
    const SNAP_WAYS: Record<SnapWay, string> = {
        push: `the app's own router.push to the home page (${router}, as useRouter gives it)`,
        link: 'its link Back to current dataset (its code path only: the open view covers it), not prefetched',
        replace: `router.replace to the home page (${router}, as useRouter gives it)`,
        back: 'Back to another page\'s entry',
    };
    for (const way of Object.keys(SNAP_WAYS) as SnapWay[]) {
        test(`${SNAP_WAYS[way]}, live address on`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            gate.blockPrefetch = true;
            await snapshotRoutes(page, true);
            const dest = way === 'link' ? '/datasets/1' : '/';
            const dialog = page.getByRole('dialog');
            let pageKey: string | null = null;  // the page's entry, before the sample's
            if (way === 'back') {
                // The home page, then the browser opened on a sample inside the app, then a reload: the home page's entry
                // is just behind, and the router must ask the server for it again.
                await page.goto('/');
                await expect(page.getByRole('link', { name: 'Settings' })).toBeVisible({ timeout: 20_000 });
                await page.evaluate((to) => (window as unknown as { next: { router: { push: (href: string) => void } } }).next.router.push(to), `${SNAP_PATH}?sample=1`);
                await expect(dialog.getByText('Sample 1', { exact: true })).toBeVisible({ timeout: 20_000 });
                await page.reload();
            } else {
                await page.goto(SNAP_PATH);
                await expect.poll(() => snapScreen(page)).toEqual({ search: '', page: 1, sample: null, compare: false });
                pageKey = await entryKey(page);
                await page.getByRole('button', { name: 'Open saved sample 1', exact: true }).click();
            }
            await expect(dialog.getByText('Sample 1', { exact: true })).toBeVisible({ timeout: 20_000 });
            await expect.poll(() => new URL(page.url()).searchParams.get('sample')).toBe('1');
            await routerSettled(page, await rscNow(page));
            const stepKey = await entryKey(page);
            const length = await page.evaluate(() => history.length);

            gate.hold((p) => p === dest);
            const at = await page.evaluate(async ({ way, dest }) => {
                const g35 = (window as unknown as { __g35: InPage }).__g35;
                const next = (window as unknown as { next: { router: { push: (href: string) => void; replace: (href: string) => void } } }).next.router;
                const shows = (id: number) => [...document.querySelectorAll('[role="dialog"] *')].some((element) => element.textContent === `Sample ${id}`);
                const step = g35.mark('step: Next (ArrowRight)');
                document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }));
                await g35.until(() => shows(2));
                await new Promise((resolve) => setTimeout(resolve, 0));
                const leaving = g35.mark('leaving');
                if (way === 'link') ([...document.querySelectorAll('a')].find((a) => a.textContent?.trim() === 'Back to current dataset') as HTMLElement).click();
                else if (way === 'push') next.push(dest);
                else if (way === 'replace') next.replace(dest);
                else history.back();
                return { step, leaving };
            }, { way, dest });
            const step = await rec.find(at.step);
            const leave = await rec.find(at.leaving);
            const early = rec.recs.slice(rec.recs.indexOf(step) + 1, rec.recs.indexOf(leave)).filter((r) => landed(r) && r.url != null);
            expect(early.map(aWrite), 'precondition: the step was not yet written when the page was left (its timer was not yet due)').toEqual([]);
            await expect.poll(() => gate.asked.length, { message: 'precondition: the navigation has started (its request held)' }).toBeGreaterThan(0);
            await humanPause(page, 1_000, 'the server is slow to answer the navigation; meanwhile the page\'s 250 ms step timer comes due: it is what is under test');
            await routerSettled(page, await rscNow(page)).catch(() => undefined);

            gate.release();
            // Either destination shows the app's header (the saved-version browser has none).
            const done = await completed(page, dest, page.getByRole('link', { name: 'Settings' }).first());
            await routerSettled(page, await rscNow(page)).catch(() => undefined);
            const stayed = done && new URL(page.url()).pathname === dest;
            const after = rec.since(leave);
            // The page's writes to the step's entry since it was left: any that leaves it on this page (the router's
            // replace to the destination is the navigation itself). For Back, any that changes the address of the entry
            // arrived at (the router's keep it).
            const onEntry = way === 'back'
                ? after.filter((r) => landed(r) && new URL(r.beforeHref!).pathname !== SNAP_PATH && !keepsAddress(r))
                : after.filter((r) => landed(r) && r.key === stepKey && pathOf(r) === SNAP_PATH);
            soft(stayed, `rule 10 (D6): the navigation completed (${SNAP_WAYS[way]})\n${rec.told(leave)}`).toBe(true);
            soft(onEntry.map(aWrite), `rule 10 (D6): the page wrote nothing to its entry after the leave began\n${rec.told(leave)}`).toEqual([]);
            if (way === 'back') soft(await page.evaluate(() => history.length), 'rule 10: after Back the tab has the entries it had (nothing pushed)').toBe(length);
            if (way === 'replace') {
                // (D8) Leaving by the router's replace, the page writes nothing; Back goes to the entry before the one
                // replaced (the page's, before the sample's), which shows its own state.
                const routerOwn = (r: Rec) => r.url != null && pathOf(r) === dest && JSON.stringify(r.dataKeys) === JSON.stringify(NEXT_KEYS);
                soft(after.filter((r) => landed(r) && !routerOwn(r)).map(aWrite), `rule 10 (D8): on a replace away the page wrote nothing after the leave began\n${rec.told(leave)}`).toEqual([]);
                soft(await page.evaluate(() => history.length), 'rule 10 (D8): nothing pushed: the tab has the entries it had').toBe(length);
                if (stayed) {
                    soft(await stepTo(page, rec, -1, pageKey!), `rule 10 (D8): Back from the page arrived at goes to the entry before the one replaced\n${rec.told(leave, 30)}`).toBe(true);
                    await soft.poll(() => snapScreen(page), { message: 'rule 10 (D8): that entry shows its own state' }).toEqual({ search: '', page: 1, sample: null, compare: false });
                }
            }
            const facts: Record<string, unknown> = {
                page: 'saved-version browser', way, server: PRODUCTION_BUILD ? 'next start' : 'next dev', completed: stayed,
                at: new URL(page.url()).pathname + new URL(page.url()).search,
                pageWritesToItsEntryAfterLeaving: onEntry.map((r) => `${r.name} ${r.url ?? ''}`),
            };
            if (stayed && way !== 'replace') {
                await traverse(page, way === 'back' ? 'forward' : 'back');
                await routerSettled(page, await rscNow(page)).catch(() => undefined);
                soft(await entryKey(page), 'it returns to the step\'s entry').toBe(stepKey);
                // The step left, or the one before it (D6 1), shown as its address names it.
                await soft.poll(async () => {
                    const now = await snapScreen(page);
                    const sample = now && 'sample' in now ? now.sample : null;
                    return sample === 1 || sample === 2 ? String(sample) === new URL(page.url()).searchParams.get('sample') : `shows ${sample}`;
                }, { message: 'rule 10 (D6): on return the entry shows the step left or the one before it, as its address names' }).toBe(true);
                facts.comingBack = { sample: (await snapScreen(page)) ?? null, address: new URL(page.url()).search };
            }
            console.log(`g35 rule 10: ${JSON.stringify(facts)}`);
        });
    }
    // What a person's real click on the link's place does while the view is open (right after a step). The view covers
    // the link: its own edge covers the link's middle (a click there lands inside the view and does nothing), and its
    // overlay the rest. A click on the overlay there is a click outside the view: it closes the view; the page is not
    // left, and the step is kept (Forward reopens it).
    test('a real click on the overlay where the link is, with the sample\'s view open right after a step: the view closes, the page stays, the step is kept', async ({ page }) => {
        const rec = await Recorder.attach(page);
        await snapshotRoutes(page, true);
        const dialog = page.getByRole('dialog');
        await page.goto(SNAP_PATH);
        const before = await entryKey(page);
        await page.getByRole('button', { name: 'Open saved sample 1', exact: true }).click();
        await expect(dialog.getByText('Sample 1', { exact: true })).toBeVisible({ timeout: 20_000 });
        await expect.poll(() => new URL(page.url()).searchParams.get('sample')).toBe('1');
        await routerSettled(page, await rscNow(page));
        const opened = await entryKey(page);
        // Where the link is, and what is on top there: at its middle, and a point of it the view's overlay covers.
        const at = await page.evaluate(() => {
            const link = [...document.querySelectorAll('a')].find((a) => a.textContent?.trim() === 'Back to current dataset')!;
            const view = document.querySelector('[role="dialog"]')!;
            const box = link.getBoundingClientRect();
            const x = box.left + box.width / 2;
            const middle = document.elementFromPoint(x, box.top + box.height / 2);
            let y: number | null = null;
            for (let dy = 1; dy < box.height; dy += 1) {
                const top = document.elementFromPoint(x, box.top + dy);
                if (top && top !== link && !link.contains(top) && !view.contains(top)) {
                    y = box.top + dy;
                    break;
                }
            }
            return { x, y, middleInsideTheView: !!middle && view.contains(middle) };
        });
        test.info().annotations.push({ type: 'the link\'s middle', description: at.middleInsideTheView ? 'covered by the view itself' : 'covered by the overlay' });
        expect(at.y, 'precondition: the view\'s overlay covers a point of the link').not.toBeNull();
        await page.evaluate(async () => {
            const g35 = (window as unknown as { __g35: InPage }).__g35;
            g35.mark('step: Next (ArrowRight)');
            document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }));
            await g35.until(() => [...document.querySelectorAll('[role="dialog"] *')].some((element) => element.textContent === 'Sample 2'));
        });
        const click = await rec.mark(page, 'a real click where the link is');
        await page.mouse.click(at.x, at.y!);
        await expect(dialog).toHaveCount(0);
        await routerSettled(page, await rscNow(page)).catch(() => undefined);
        soft(new URL(page.url()).pathname, `the page is not left\n${rec.told(click)}`).toBe(SNAP_PATH);
        await soft.poll(() => entryKey(page), { message: 'closing the view went Back to the entry it was opened over' }).toBe(before);
        soft(new URL(page.url()).searchParams.get('sample'), 'that entry names no sample').toBeNull();
        await traverse(page, 'forward');
        await routerSettled(page, await rscNow(page)).catch(() => undefined);
        soft(await entryKey(page), 'Forward returns to the view\'s entry').toBe(opened);
        await soft(dialog.getByText('Sample 2', { exact: true }), 'rule 1: Forward reopens the step made just before the click').toBeVisible();
        await soft.poll(() => new URL(page.url()).searchParams.get('sample'), { message: 'rule 1: and its address names it' }).toBe('2');
    });
});

// Rule 10 (D5 i): a navigation that stays on the dataset page (its own path, another query: no feature of the page does
// one, so the test drives it through the router) is not leaving: the write the page owes then still lands, and the step
// keeps its state. A pin.
test.describe('rule 10 (D5 i): a navigation that stays on the dataset page', () => {
    for (const owed of ['answer', 'timer'] as const) {
        test(`router.push to the same dataset with another query, owing ${OWED[owed]}: the owed write lands and the step keeps its state`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            gate.blockPrefetch = true;
            const path = datasetPath(fixtureId());
            const to = `${path}?q=${encodeURIComponent('idx >= 9')}`;
            await page.goto(path);
            await settleStep(page, true, E0);
            let want: typeof E1;
            if (owed === 'answer') {
                want = E1;
                await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.holdAddress());
                await addIdxStage(page, '>=', '6');
                await expect.poll(async () => (await entryNow(page))?.fr?.stages, { message: 'its entry is written' }).toEqual(E1.stages);
                await expect.poll(() => page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.address().held), { message: 'precondition: its address text answered, held back' })
                    .toBeGreaterThan(0);
                gate.hold((p) => p === path);
                await rec.mark(page, `${router}.push(the same dataset, another query)`);
                await page.evaluate((href) => (window as unknown as { next: { router: { push: (href: string) => void } } }).next.router.push(href), to);
                await expect.poll(() => gate.asked.length, { message: 'precondition: the navigation has started (its request held)' }).toBeGreaterThan(0);
                await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.releaseAddress());
                await addressSettled(page);
            } else {
                want = E0;
                await addIdxStage(page, '>=', '6');
                await settleStep(page, true, E1);
                gate.hold((p) => p === path);
                await page.evaluate(async (href) => {
                    const g35 = (window as unknown as { __g35: InPage }).__g35;
                    g35.mark('change: the filter removed');
                    (document.querySelector('[data-testid="query-stage-chip"] button') as HTMLElement).click();
                    await g35.until(() => document.querySelectorAll('[data-testid="query-stage-chip"]').length === 0);
                    await new Promise((resolve) => setTimeout(resolve, 0));
                    g35.mark('router.push(the same dataset, another query)');
                    (window as unknown as { next: { router: { push: (href: string) => void } } }).next.router.push(href);
                }, to);
                await expect.poll(() => gate.asked.length, { message: 'precondition: the navigation has started (its request held)' }).toBeGreaterThan(0);
                await humanPause(page, 1_000, TIMERS);
                await addressSettled(page);
            }
            const stepKey = (await keysBack(page))[0];
            gate.release();
            await routerSettled(page, await rscNow(page)).catch(() => undefined);
            await addressSettled(page);

            // The step's entry holds its own address, written as it was owed, whether or not the push went on.
            const stepAddress = await addressOfEntry(page, stepKey);
            soft(stepAddress ? new URL(stepAddress, 'http://x').searchParams.get('q') : null, `rule 10 (D5 i): the owed write landed on the step's entry\n${rec.told()}`).toBe(want.q);
            if ((await entryKey(page)) !== stepKey) await traverse(page, 'back');
            await soft.poll(() => entryKey(page), { message: 'the step\'s entry' }).toBe(stepKey);
            await soft.poll(async () => {
                const s = await dsScreen(page);
                return s && { path: s.path, total: s.total, chips: s.chips };
            }, { message: 'rule 10 (D5 i): the step keeps its state' }).toEqual({ path, total: want.total, chips: want.stages.length });
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 10 (D5 i): in its entry' }).toEqual(want.stages);
            console.log(`g35 rule 10 (D5 i): ${JSON.stringify({ owed, server: PRODUCTION_BUILD ? 'next start' : 'next dev', at: new URL(page.url()).search, stepAddress, pushWentOn: (await keysBack(page)).length })}`);
        });
    }
});

// Rule 10 (D5 ii): a navigation that starts and is then superseded by a second one, back to the page itself (a push of
// the address shown, through the router; a failed request instead makes Next load the destination as a document, which
// is leaving): the person is still on the dataset page, the step's state is there, and the address the page owed is
// made again at once, without any Back.
test.describe('rule 10 (D5 ii): a navigation that starts and never leaves the page', () => {
    for (const owed of ['answer', 'timer'] as const) {
        test(`the link out, superseded by a push to the page's own address, owing ${OWED[owed]}`, async ({ page }) => {
            const rec = await Recorder.attach(page);
            const gate = await RscGate.install(page);
            gate.blockPrefetch = true;
            const path = datasetPath(fixtureId());
            await page.goto(path);
            await settleStep(page, true, E0);
            let want: typeof E1;
            if (owed === 'answer') {
                want = E1;
                await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.holdAddress());
                await addIdxStage(page, '>=', '6');
                await expect.poll(async () => (await entryNow(page))?.fr?.stages, { message: 'its entry is written' }).toEqual(E1.stages);
                await expect.poll(() => page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.address().held), { message: 'precondition: its address text answered, held back' })
                    .toBeGreaterThan(0);
                gate.hold((p) => p === '/');
                await rec.mark(page, 'leaving by the link');
                await backLink(page).click();
            } else {
                want = E0;
                await addIdxStage(page, '>=', '6');
                await settleStep(page, true, E1);
                gate.hold((p) => p === '/');
                await page.evaluate(async () => {
                    const g35 = (window as unknown as { __g35: InPage }).__g35;
                    g35.mark('change: the filter removed');
                    (document.querySelector('[data-testid="query-stage-chip"] button') as HTMLElement).click();
                    await g35.until(() => document.querySelectorAll('[data-testid="query-stage-chip"]').length === 0);
                    await new Promise((resolve) => setTimeout(resolve, 0));
                    g35.mark('leaving by the link');
                    g35.click([...document.querySelectorAll('a[href="/"]')].find((a) => a.textContent?.trim() === '← Back')!);
                });
            }
            await expect.poll(() => gate.asked.length, { message: 'precondition: the navigation has started (its request held)' }).toBeGreaterThan(0);
            // With the change owed on the page's timer, the timer comes due first, while the link's request is held.
            if (owed === 'timer') await humanPause(page, 1_000, TIMERS);
            // The link's own request stays held: until the superseding push has committed (the router's write of it).
            const superseding = await rec.mark(page, `${router}.push(the address shown): superseding it`);
            await page.evaluate(() => (window as unknown as { next: { router: { push: (href: string) => void } } }).next.router.push(`${location.pathname}${location.search}`));
            await expect.poll(() => rec.since(superseding).some((r) => landed(r) && r.url != null), { message: 'the superseding push committed (the router wrote its entry)' }).toBe(true);
            await pageIdle(page);
            if (owed === 'answer') await page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.releaseAddress());
            await addressSettled(page);
            gate.release();
            await routerSettled(page, await rscNow(page)).catch(() => undefined);
            await addressSettled(page).catch(() => undefined);

            soft(new URL(page.url()).pathname, `rule 10 (D5 ii): the person is still on the dataset page\n${rec.told()}`).toBe(path);
            await soft.poll(async () => {
                const s = await dsScreen(page);
                return s && { total: s.total, chips: s.chips };
            }, { message: 'rule 10 (D5 ii): the step\'s state is shown' }).toEqual({ total: want.total, chips: want.stages.length });
            await soft.poll(async () => (await entryNow(page))?.fr?.stages ?? null, { message: 'rule 10 (D5 ii): and on its entry' }).toEqual(want.stages);
            await soft.poll(() => addressQ(page), { message: 'rule 10 (D5 ii): the owed address is made again, without any Back' }).toBe(want.q);
            console.log(`g35 rule 10 (D5 ii): ${JSON.stringify({ owed, server: PRODUCTION_BUILD ? 'next start' : 'next dev', at: new URL(page.url()).pathname + new URL(page.url()).search, entry: (await entryNow(page))?.own.length ?? null })}`);
        });
    }
});
