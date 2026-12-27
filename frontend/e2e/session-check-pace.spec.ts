import { randomUUID } from 'node:crypto';
import { test, expect, type Page, type Route } from '@playwright/test';
import { adminLogin, apiFetch, readState } from './api';
import { expandField, expectTotal, fillStable } from './helpers';
import { type TestUser, allSteps, createUser, signIn, stamp } from './access-helpers';

// Asking who is signed in is paced (the contract "three page fixes", section 3.5). A request of a page's own that fails
// may make the app ask the server who is signed in (GET /api/auth/me), but failures don't multiply the asking: however
// many requests fail, and however often a polling request fails, the app asks at most once in 5 seconds. Every
// navigation inside the app is followed by an ask made after it: at once, or, when an ask is still open as the
// navigation comes, as soon as that one is answered. And a person who signs in goes by an ask made after it, not by the
// one the sign-in page made as it opened.
//
// The first two tests can only fail on a build whose failed requests make the app ask who is signed in: main asks
// nothing when a request fails, so on main they pass whatever the pace.
//
// Read here:
// - Each test signs in as its own new power user and opens the shared fixture dataset. Counting starts once the page
//   has settled (its sample count shown, then 3 s), after the first load's own asks; every window ends well before the
//   app's periodic check (about a minute after the page opened).
// - The polled request is the dataset's job list (GET /api/datasets/{id}/jobs/active, every 5 s; its history at
//   /jobs is failed too). Answered 500 its failure carries the status; failed as a network error it carries none.
//   20 s of it may ask at most 5 times: one per 5 s, and one of slack.
// - "The network down": every /api request but GET /api/auth/me fails as a network error for 3 s, while the person
//   applies a filter (an action that asks the server several things at once); at most 2 asks in those 3 s. The page
//   has recovered when it shows the filtered count without a reload.
// - "Followed by an ask made after it": the header's Datasets link, then its Settings link. The page itself keeps the
//   record, in order, of each change of its address and each call of GET /api/auth/me: what counts is a call after the
//   change, not when the browser sent it (it can wait there for a free connection). It is looked for up to 20 s, which
//   is only a ceiling, and under the 30 s of the app's own checks, so that none of those passes for the navigation's.
//   These tests start once every ask so far has been answered and a second has passed without another.
// - "An ask still open": the test holds the answer to the first navigation's ask until the second navigation is done.
// - "Signing in" is with a password, which moves on inside the app: there the older ask's 401 can send the person back.
//   A guest's sign-in ends in a full page load, which asks anew by itself: the older ask can only hold it up
//   (tests/session-asks-spec.test.cjs).
let cookie = '';
const people: TestUser[] = [];

test.beforeAll(async () => {
    cookie = await adminLogin();
});

test.afterAll(async () => {
    await allSteps(people.map(person => () => apiFetch(cookie, `/users/${person.id}`, { method: 'DELETE' })));
});

async function person(): Promise<TestUser> {
    const user = await createUser(cookie, `e2e_pace_${stamp()}`);
    people.push(user);
    return user;
}

const fixture = () => `/datasets/${readState().datasetId}`;

/** When the page sent each GET /api/auth/me (ms, the test's clock). */
function whoAsks(page: Page): number[] {
    const asks: number[] = [];
    page.on('request', request => {
        if (request.method() === 'GET' && new URL(request.url()).pathname === '/api/auth/me') asks.push(Date.now());
    });
    return asks;
}

const within = (asks: number[], from: number, to: number) => asks.filter(at => at >= from && at <= to);
const offsets = (asks: number[], from: number) => asks.map(at => `${at - from} ms`).join(', ') || 'none';

async function openSettled(page: Page) {
    await page.goto(fixture());
    await expect(page.getByTestId('total-samples')).toBeVisible({ timeout: 30_000 });
    await page.waitForTimeout(3_000);
}

async function expectStillSignedIn(page: Page) {
    expect(new URL(page.url()).pathname, 'still on the dataset page').toBe(fixture());
    await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toHaveCount(0);
}

const JOBS = /\/api\/datasets\/\d+\/jobs(\/active)?(\?.*)?$/;
const FAILURES: Array<[string, (route: Route) => Promise<void>]> = [
    ['answered 500', route => route.fulfill({ status: 500, json: { detail: 'Internal Server Error' } })],
    ['failing as a network error', route => route.abort('failed')],
];

for (const [name, fail] of FAILURES) {
    test(`a polled request ${name} for 20 s asks who is signed in at most once in 5 s, and the person stays signed in`, async ({ browser }) => {
        test.setTimeout(90_000);
        const user = await person();
        const { context, page } = await signIn(browser, user);
        try {
            const asks = whoAsks(page);
            await openSettled(page);
            let failed = 0;
            await page.route(JOBS, route => {
                failed += 1;
                return fail(route);
            });
            const start = Date.now();
            await page.waitForTimeout(20_000);
            const end = Date.now();
            await page.unroute(JOBS);

            expect(failed, 'the page kept polling its jobs').toBeGreaterThanOrEqual(3);
            const asked = within(asks, start, end);
            expect(asked.length, `asks in the 20 s, after its start: ${offsets(asked, start)}`).toBeLessThanOrEqual(5);
            await expectStillSignedIn(page);
            await expect(page.getByTestId('total-samples')).toBeVisible();
        } finally {
            await context.close();
        }
    });
}

test('every request failing at once for 3 s (the network down) asks who is signed in at most twice; the person stays signed in and the page recovers', async ({ browser }) => {
    test.setTimeout(90_000);
    const user = await person();
    const { context, page } = await signIn(browser, user);
    try {
        const asks = whoAsks(page);
        await openSettled(page);
        await expectTotal(page, 12);
        await expandField(page, 'split');

        const down = (url: URL) => url.pathname.startsWith('/api/') && url.pathname !== '/api/auth/me';
        let failed = 0;
        await page.route(down, route => {
            failed += 1;
            return route.abort('failed');
        });
        const start = Date.now();
        await page.getByTestId('panel-filters').getByRole('checkbox', { name: 'train' }).check();
        await page.getByTestId('apply-filters').click();
        await page.waitForTimeout(Math.max(0, start + 3_000 - Date.now()));
        const end = Date.now();
        await page.unroute(down);

        expect(failed, 'requests failed while the network was down').toBeGreaterThanOrEqual(3);
        const asked = within(asks, start, end);
        expect(asked.length, `asks in the 3 s, after their start: ${offsets(asked, start)}`).toBeLessThanOrEqual(2);
        await expectTotal(page, 6);
        await expectStillSignedIn(page);
    } finally {
        await context.close();
    }
});

type Entry = { what: 'navigated' | 'asked' | 'answered'; at: number; path?: string };

/** Makes the page keep its record (see "Followed by an ask made after it" above), from its next load on. */
async function keepRecord(page: Page) {
    await page.addInitScript(() => {
        const record: Array<{ what: string; at: number; path?: string }> = [];
        (window as unknown as { __record: typeof record }).__record = record;
        const send = window.fetch.bind(window);
        window.fetch = (input, init) => {
            const url = new URL(input instanceof Request ? input.url : input, location.href);
            const answer = send(input, init);
            if (url.pathname === '/api/auth/me') {
                record.push({ what: 'asked', at: Date.now() });
                const answered = () => { record.push({ what: 'answered', at: Date.now() }); };
                answer.then(response => response.clone().text()).then(answered, answered);
            }
            return answer;
        };
        for (const name of ['pushState', 'replaceState'] as const) {
            const change = history[name].bind(history);
            history[name] = (...args) => {
                const before = location.pathname;
                change(...args);
                if (location.pathname !== before) record.push({ what: 'navigated', at: Date.now(), path: location.pathname });
            };
        }
    });
}

const readRecord = (page: Page): Promise<Entry[]> => page.evaluate(() => (window as unknown as { __record: Entry[] }).__record);
const since = (record: Entry[], path: string) => {
    const from = record.findIndex(entry => entry.what === 'navigated' && entry.path === path);
    return from < 0 ? [] : record.slice(from);
};
const asked = (record: Entry[]) => record.filter(entry => entry.what === 'asked').length;
const told = (record: Entry[]) => record.map(entry => `${entry.at - record[0].at} ms ${entry.what} ${entry.path ?? ''}`.trim()).join(', ');

/** Every ask called so far has been answered, and nothing was asked or answered for a second. */
async function asksAtRest(page: Page) {
    await expect.poll(() => page.evaluate(() => {
        const record = (window as unknown as { __record: Entry[] }).__record.filter(entry => entry.what !== 'navigated');
        const asks = record.filter(entry => entry.what === 'asked').length;
        const answers = record.length - asks;
        return asks > 0 && answers === asks && Date.now() - record[record.length - 1].at >= 1_000;
    }), { message: 'the asks come to rest', timeout: 30_000 }).toBe(true);
}

/** A new person's page, recording, on the fixture dataset with its asks at rest. */
async function openRecorded(page: Page) {
    await keepRecord(page);
    await page.goto(fixture());
    await expect(page.getByTestId('total-samples')).toBeVisible({ timeout: 30_000 });
    await asksAtRest(page);
}

/** Follows a link of the header; done when the page it leads to shows and has had the time to ask (its effects ran). */
async function follow(page: Page, name: 'Datasets' | 'Settings', path: string) {
    await page.getByRole('link', { name, exact: true }).click();
    await expect(page.getByRole('heading', { level: 1, name, exact: true })).toBeVisible({ timeout: 20_000 });
    await expect.poll(async () => since(await readRecord(page), path).length, { timeout: 20_000 }).toBeGreaterThan(0);
    await page.evaluate(() => new Promise<void>(done => {
        requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(done, 0)));
    }));
}

/** The navigation to `path` is followed by an ask called after it. */
async function expectAskAfter(page: Page, path: string) {
    const count = async () => asked(since(await readRecord(page), path));
    await expect.poll(count, { timeout: 20_000 }).toBeGreaterThan(0).catch(() => {});  // told below, with the record
    const record = await readRecord(page);
    expect(asked(since(record, path)), `asks called after the navigation to ${path}, within 20 s; the page's record: ${told(record)}`).toBeGreaterThan(0);
}

/** Holds the answer to the page's next ask, once the server has given it, until `release`. */
async function holdNextAsk(page: Page) {
    let release = () => {};
    const released = new Promise<void>(resolve => { release = resolve; });
    let held = false;
    await page.route(url => url.pathname === '/api/auth/me', async route => {
        const answer = await route.fetch();
        held = true;
        await released;
        await route.fulfill({ response: answer });
    }, { times: 1 });
    return {
        release,
        holding: () => expect.poll(() => held, { message: 'the server has answered the first ask', timeout: 20_000 }).toBe(true),
    };
}

test('two navigations inside the app are each followed by an ask of who is signed in, and by no more', async ({ browser }) => {
    test.setTimeout(150_000);
    const user = await person();
    const { context, page } = await signIn(browser, user);
    try {
        await openRecorded(page);

        await follow(page, 'Datasets', '/');
        await expectAskAfter(page, '/');
        await asksAtRest(page);  // the first ask answered: the next test has it open
        await follow(page, 'Settings', '/settings');
        await expectAskAfter(page, '/settings');
        await asksAtRest(page);

        // The navigations' own, and the checks the page's failing requests may start (the fixture's thumbnails fail to
        // load): one, and another only when 30 s have passed.
        const record = since(await readRecord(page), '/');
        const checks = 1 + Math.floor((record[record.length - 1].at - record[0].at) / 30_000);
        expect(asked(record), `the page's record: ${told(record)}`).toBeLessThanOrEqual(2 + checks);
    } finally {
        await context.close();
    }
});

test('a navigation that comes while the ask of the one before it is open is followed by an ask of its own', async ({ browser }) => {
    test.setTimeout(150_000);
    const user = await person();
    const { context, page } = await signIn(browser, user);
    let release = () => {};
    try {
        await openRecorded(page);
        const first = await holdNextAsk(page);
        release = first.release;

        await follow(page, 'Datasets', '/');
        await first.holding();
        await follow(page, 'Settings', '/settings');
        release();
        await expectAskAfter(page, '/settings');
        await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toHaveCount(0);
    } finally {
        release();
        await context.close();
    }
});

test('a session that ends between two navigations, the first one\'s ask still open, sends the tab to sign in', async ({ browser, baseURL }) => {
    test.setTimeout(150_000);
    const user = await person();
    const { context, page } = await signIn(browser, user);
    let release = () => {};
    try {
        await openRecorded(page);
        const first = await holdNextAsk(page);
        release = first.release;

        await follow(page, 'Datasets', '/');
        await first.holding();  // the server's answer, on its way: this person is signed in
        // The session ends elsewhere: the server doesn't know the tab's cookie any more, as an expired one's.
        await context.addCookies([{ name: 'session_id', value: randomUUID(), url: baseURL, httpOnly: true, sameSite: 'Lax' }]);
        await follow(page, 'Settings', '/settings');
        release();
        await expect(page.getByRole('button', { name: 'Sign in', exact: true }), 'the sign-in page, within 20 s').toBeVisible({ timeout: 20_000 });
        await expect(page).toHaveURL(/\/login(\?|$)/);
    } finally {
        release();
        await context.close();
    }
});

test("signing in with a password while the sign-in page's own first ask is open: its 401, coming after, does not send the person back to sign in", async ({ browser }) => {
    test.setTimeout(150_000);
    const user = await person();
    const context = await browser.newContext({ storageState: { cookies: [], origins: [] } });
    const page = await context.newPage();
    let release = () => {};
    try {
        await keepRecord(page);
        const first = await holdNextAsk(page);
        release = first.release;

        await page.goto('/login');
        await first.holding();  // the server's 401, on its way: nobody was signed in
        await fillStable(page.getByLabel('Username'), user.username);
        await fillStable(page.getByLabel('Password'), user.password);
        const login = page.waitForResponse(response => new URL(response.url()).pathname === '/api/auth/login');
        await page.getByRole('button', { name: 'Sign in', exact: true }).click();
        expect((await login).ok(), 'the server signed the person in').toBe(true);
        release();
        await asksAtRest(page);

        await expect(page.getByRole('button', { name: 'Sign in', exact: true }), 'not back at the sign-in page').toHaveCount(0);
        await expect(page.getByRole('heading', { level: 1, name: 'Datasets', exact: true }), 'in the app').toBeVisible({ timeout: 20_000 });
    } finally {
        release();
        await context.close();
    }
});
