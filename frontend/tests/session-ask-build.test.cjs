// Run with: node --test tests/session-ask-build.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Transpile the real modules with the Node CommonJS loader. */
// Asking who is signed in (GET /api/auth/me) while an earlier ask is still open: a navigation is followed by one more
// ask, signing in or changing the password takes the open one's place, everything else shares it; and an ask that is
// never answered ends after 30 seconds and is made again 5 seconds later. (tests/session-end.test.cjs answers each ask
// at once.)
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { test } = require('node:test');
const ts = require('typescript');
const React = require('react');

function load(relative, mocks = {}) {
    const filename = path.resolve(__dirname, '..', relative);
    const loaded = new Module(filename);
    loaded.paths = Module._nodeModulePaths(path.dirname(filename));
    const originalRequire = loaded.require.bind(loaded);
    loaded.require = name => Object.hasOwn(mocks, name) ? mocks[name] : originalRequire(name);
    loaded._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
        fileName: filename,
    }).outputText, filename);
    return loaded.exports;
}

// A fake React for one component: its hooks keep their slots between renders, and its effects run when asked.
function fakeReact() {
    const slots = [];
    let cursor = 0;
    let pending = [];
    const react = {
        ...React,
        useState(initial) {
            const i = cursor++;
            if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial;
            return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; }];
        },
        useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial }; },
        useCallback(callback) { const i = cursor++; return slots[i] ??= callback; },
        useEffect(effect, deps) {
            const i = cursor++;
            const previous = slots[i];
            if (previous && deps.every((value, index) => Object.is(value, previous.deps[index]))) return;
            pending.push(() => { previous?.cleanup?.(); slots[i] = { deps, cleanup: effect() }; });
        },
    };
    return {
        react,
        render(component, props) { cursor = 0; return component(props); },
        effects() { const due = pending; pending = []; due.forEach(effect => effect()); },
        unmount() { slots.forEach(slot => slot?.cleanup?.()); },
    };
}

const PAT = { id: 3, username: 'pat', role: 'power_user', must_change_password: false };
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve)); };

// UserProvider and SessionCheck together, on a clock the test moves. Every ask stays open until the test answers it.
// lateAnswers: an answer already on its way lands although its ask was aborted.
function app(t, { pathname = '/datasets/1', lateAnswers = false } = {}) {
    let now = 1_000_000;
    t.mock.method(Date, 'now', () => now);
    const timers = new Map();
    t.mock.method(global, 'setTimeout', (callback, ms = 0) => { const key = {}; timers.set(key, { at: now + ms, callback }); return key; });
    t.mock.method(global, 'clearTimeout', key => timers.delete(key));
    t.mock.method(global, 'setInterval', () => 1);  // the watchdog's minute: a test has it check through its event
    t.mock.method(global, 'clearInterval', () => {});
    const old = { window: global.window, document: global.document };
    global.window = Object.assign(new EventTarget(), { location: { origin: 'http://app', href: '' } });
    global.document = Object.assign(new EventTarget(), { visibilityState: 'visible' });

    const asks = [];
    t.mock.method(global, 'fetch', (url, init) => {
        if (!url.startsWith('/api/auth/me')) return Promise.resolve(new Response('{}'));  // signing in or out, the password
        return new Promise((resolve, reject) => {
            const { signal } = init;
            if (!lateAnswers) signal.addEventListener('abort', () => reject(signal.reason));
            asks.push({
                url, at: now, signal,
                async answer(status, body) { resolve(new Response(JSON.stringify(body), { status })); await settle(); },
                async headersOnly(status) {
                    const body = new ReadableStream({ start(stream) { signal.addEventListener('abort', () => stream.error(signal.reason)); } });
                    resolve(new Response(body, { status }));
                    await settle();
                },
                async fail() { reject(new TypeError('Failed to fetch')); await settle(); },
            });
        });
    });

    const subscribers = new Set();
    const cache = { subscribe(callback) { subscribers.add(callback); return () => subscribers.delete(callback); } };
    const client = { getQueryCache: () => cache, getMutationCache: () => cache, clear() {}, async resetQueries() {} };
    const query = { useQueryClient: () => client, isCancelledError: () => false };
    const went = [];
    const provider = fakeReact();
    const check = fakeReact();
    const { UserProvider } = load('contexts/UserContext.tsx', {
        react: provider.react,
        'next/navigation': { useRouter: () => ({ push: to => went.push(to) }) },
        '@tanstack/react-query': query,
    });
    let value;
    const { SessionCheck } = load('components/SessionCheck.tsx', {
        react: check.react,
        'next/navigation': { usePathname: () => pathname },
        '@tanstack/react-query': query,
        '@/contexts/UserContext': { useUser: () => value },
    });
    const render = async () => {
        value = provider.render(UserProvider, { children: null }).props.value;
        check.render(SessionCheck, {});
        provider.effects();
        check.effects();
        await settle();
    };
    const unmount = () => { provider.unmount(); check.unmount(); };
    t.after(() => { unmount(); global.window = old.window; global.document = old.document; });
    const ended = t.mock.fn();
    global.window.addEventListener('fridge:unauthorized', ended);
    return {
        asks, timers, ended, went, render, unmount,
        // What the app holds now, as a new render gets it.
        context: () => provider.render(UserProvider, { children: null }).props.value,
        async signedIn(user = PAT) {
            await render();  // asks as it starts
            await asks[0].answer(200, user);
            await render();  // signed in: the watchdog and SessionCheck start listening
            asks.length = 0;
        },
        async navigate(to) { pathname = to; await render(); },
        async requestFails() {
            subscribers.forEach(callback => callback({ type: 'updated', action: { type: 'error', error: new Error('Failed to fetch jobs') } }));
            await settle();
        },
        async tabFocus() { global.document.dispatchEvent(new Event('visibilitychange')); await settle(); },
        // Moves the clock a second at a time, running the timers that come due.
        async advance(ms) {
            for (let step = 0; step < ms; step += 1000) {
                now += 1000;
                for (const [key, timer] of [...timers].filter(([, due]) => due.at <= now)) {
                    timers.delete(key);
                    timer.callback();
                    await settle();
                }
            }
        },
    };
}

for (const navigations of [1, 4]) {
    test(`${navigations} more navigation(s) while an ask is open: one more ask, once the open one is answered`, async t => {
        const h = app(t);
        await h.signedIn();
        await h.navigate('/');
        for (let i = 0; i < navigations; i++) await h.navigate(`/datasets/${i + 2}`);
        assert.equal(h.asks.length, 1);
        assert.equal(h.asks[0].signal.aborted, false);  // the open ask finishes
        await h.asks[0].answer(200, PAT);
        assert.equal(h.asks.length, 2);
        await h.asks[1].answer(200, PAT);
        assert.equal(h.asks.length, 2);
        assert.equal(h.timers.size, 0);  // no retry, and no time limit left running
    });
}

test('a session that ended between two navigations: the ask after the open one signs the tab out', async t => {
    const h = app(t);
    await h.signedIn();
    await h.navigate('/');
    await h.navigate('/settings');
    await h.asks[0].answer(200, PAT);
    assert.equal(h.context().user.username, 'pat');
    assert.equal(h.asks.length, 2);
    await h.asks[1].answer(401, {});
    assert.equal(h.context().user, null);
    assert.equal(h.ended.mock.callCount(), 1);
});

test("a navigation while the tab's first ask is open: one more ask once that one says who is signed in", async t => {
    const h = app(t);
    await h.render();  // asks as it starts: nobody is known to be signed in yet
    await h.navigate('/');
    await h.navigate('/settings');
    assert.equal(h.asks.length, 1);
    await h.asks[0].answer(200, PAT);
    assert.equal(h.asks.length, 2);
    await h.render();
    await h.asks[1].answer(401, {});
    assert.equal(h.context().user, null);
    assert.equal(h.ended.mock.callCount(), 1);
    assert.equal(h.asks.length, 2);
});

test("a navigation while the tab's first ask is open, and that one says nobody is signed in: nothing more is asked", async t => {
    const h = app(t);
    await h.render();
    await h.navigate('/');
    await h.asks[0].answer(401, {});
    await h.navigate('/login');  // nor does a tab known to be signed out ask as it goes to sign in
    await h.advance(60_000);
    assert.equal(h.asks.length, 1);
    assert.equal(h.timers.size, 0);
});

test("a navigation while the tab's first ask has failed and its retry is due: asked at once in the retry's place", async t => {
    const h = app(t);
    await h.render();
    await h.asks[0].fail();  // nobody is known to be signed in yet, and the retry is due in 5 s
    await h.advance(2000);
    assert.equal(h.asks.length, 1);
    await h.navigate('/');
    assert.equal(h.asks.length, 2);
    await h.advance(5000);  // past the moment the retry was due: it is not made beside the open ask
    assert.equal(h.asks.length, 2);
    await h.asks[1].answer(503, {});
    assert.equal(h.timers.size, 1);  // one retry, not two
    await h.advance(4000);
    assert.equal(h.asks.length, 2);
    await h.advance(1000);
    assert.equal(h.asks.length, 3);
    await h.asks[2].answer(200, PAT);
    assert.equal(h.context().user.username, 'pat');
    await h.advance(20_000);
    assert.equal(h.asks.length, 3);
    assert.equal(h.timers.size, 0);
});

for (const [name, status, body] of [['a 401', 401, {}], ['a deactivated account', 403, { detail: 'Account is inactive' }]]) {
    test(`the open ask itself says the session is over (${name}): no further ask`, async t => {
        const h = app(t);
        await h.signedIn();
        await h.navigate('/');
        await h.navigate('/settings');
        await h.asks[0].answer(status, body);
        assert.equal(h.context().user, null);
        assert.equal(h.ended.mock.callCount(), 1);
        await h.advance(60_000);
        assert.equal(h.asks.length, 1);
        assert.equal(h.timers.size, 0);
    });
}

for (const [name, fail] of [['the network', ask => ask.fail()], ['a 503', ask => ask.answer(503, {})]]) {
    test(`the open ask fails (${name}) with a navigation waiting: the further ask goes at once, in place of the retry`, async t => {
        const h = app(t);
        await h.signedIn();
        await h.navigate('/');
        await h.navigate('/settings');
        await h.advance(1000);
        await fail(h.asks[0]);
        assert.equal(h.asks.length, 2);
        assert.equal(h.asks[1].at, h.asks[0].at + 1000);
        await h.advance(20_000);  // past the 5 s: the failed ask is not made again beside it
        assert.equal(h.asks.length, 2);
        assert.equal(h.context().user.username, 'pat');
        await h.asks[1].answer(200, PAT);
        assert.equal(h.timers.size, 0);
    });
}

for (const [name, hold] of [
    ['never answered', async () => {}],
    ['answered without the end of its body', ask => ask.headersOnly(200)],
    ['refused without the end of its body', ask => ask.headersOnly(403)],
]) {
    test(`an ask ${name} ends after 30 s; the person stays signed in and it is made again after 5 s`, async t => {
        const h = app(t);
        await h.signedIn();
        await h.navigate('/');
        await hold(h.asks[0]);
        await h.advance(29_000);
        assert.equal(h.asks[0].signal.aborted, false);
        await h.advance(1000);
        assert.equal(h.asks[0].signal.aborted, true);
        assert.equal(h.context().user.username, 'pat');
        assert.equal(h.ended.mock.callCount(), 0);
        await h.advance(4000);
        assert.equal(h.asks.length, 1);
        await h.advance(1000);
        assert.equal(h.asks.length, 2);
        await h.asks[1].answer(200, PAT);
        assert.equal(h.timers.size, 0);
    });
}

test('an ask never answered with a navigation waiting: the further ask goes as it ends, and no retry beside it', async t => {
    const h = app(t);
    await h.signedIn();
    await h.navigate('/');
    await h.navigate('/settings');
    await h.advance(30_000);
    assert.equal(h.asks.length, 2);
    await h.advance(20_000);
    assert.equal(h.asks.length, 2);
});

test('after an ask that was never answered, a navigation and the watchdog ask again', async t => {
    const h = app(t);
    await h.signedIn();
    await h.requestFails();  // the watchdog's check, never answered
    await h.advance(30_000);
    await h.navigate('/');
    assert.equal(h.asks.length, 2);
    await h.asks[1].answer(200, PAT);
    await h.advance(5000);
    assert.equal(h.asks.length, 2);  // the navigation's ask took the retry's place
    await h.requestFails();
    assert.equal(h.asks.length, 3);
});

for (const lateAnswers of [false, true]) {
    const older = lateAnswers ? 'the older answer lands all the same' : 'the older ask is aborted';

    test(`signing in while the page's first ask is open goes by an ask made after it (${older})`, async t => {
        const h = app(t, { pathname: '/login', lateAnswers });
        await h.render();
        const signingIn = h.context().login('pat', 'password', '/datasets/1');
        await settle();
        await h.asks[0].answer(401, {});  // it was asked signed out
        await h.asks[1]?.answer(200, PAT);
        await signingIn;
        assert.equal(h.context().user?.username, 'pat');
        assert.equal(h.ended.mock.callCount(), 0);
        assert.deepEqual(h.went, ['/datasets/1']);
        assert.equal(h.asks.length, 2);
    });

    test(`changing the password while an ask is open goes by an ask made after it (${older})`, async t => {
        const h = app(t, { lateAnswers });
        const before = { ...PAT, must_change_password: true };
        await h.signedIn(before);
        await h.navigate('/');
        await h.navigate('/settings');  // a navigation waiting: the new ask is made after it too, so it is the only one
        const changing = h.context().changePassword('old password', 'new password');
        await settle();
        await h.asks[0].answer(200, before);
        assert.equal(h.context().user.must_change_password, false);
        assert.equal(h.asks.length, 2);
        await h.asks[1].answer(200, PAT);
        await changing;
        assert.equal(h.context().user.must_change_password, false);
        assert.equal(h.asks.length, 2);
        assert.equal(h.ended.mock.callCount(), 0);
    });
}

test("signing in as a guest while the page's first ask is open goes by an ask made after it", async t => {
    const h = app(t, { pathname: '/login' });
    await h.render();
    const page = fakeReact();
    const { default: LoginPage } = load('app/login/page.tsx', {
        react: page.react,
        'next/navigation': { useSearchParams: () => null },
        'next/image': { __esModule: true, default: () => null },
        '@/components/wordmark': { Wordmark: () => null },
        '@/contexts/UserContext': { useUser: () => h.context() },
        '@/lib/links': { safeNext: () => '/' },
        '@/lib/api': { readAgain: async () => Response.json({ demo_mode: true }) },
    });
    const LoginContent = LoginPage().props.children.type;
    page.render(LoginContent, {});
    page.effects();  // asks whether the demo is on
    await settle();
    const elements = node => [node].flat(Infinity).filter(each => each?.props).flatMap(each => [each, ...elements(each.props.children)]);
    const guest = elements(page.render(LoginContent, {})).find(each => each.type === 'button' && each.props.type === 'button');
    const signingIn = guest.props.onClick();
    await settle();
    await h.asks[0].answer(401, {});
    await h.asks[1]?.answer(200, { id: 7, username: 'guest_1', role: 'guest' });
    await signingIn;
    assert.equal(h.context().user?.username, 'guest_1');
    assert.equal(h.ended.mock.callCount(), 0);
    assert.equal(h.asks.length, 2);
    assert.equal(global.window.location.href, '/');
});

test("a page's failed request and the watchdog share an open ask, and no further one follows", async t => {
    const h = app(t);
    await h.signedIn();
    await h.navigate('/');
    await h.requestFails();
    await h.tabFocus();
    assert.equal(h.asks.length, 1);
    await h.asks[0].answer(200, PAT);
    await h.advance(20_000);
    assert.equal(h.asks.length, 1);
});

test("a fresh ask takes an ordinary one's place, a waiting navigation's included, and is the only one", async t => {
    const h = app(t);
    await h.signedIn();
    await h.navigate('/');
    await h.navigate('/settings/tokens');
    void h.context().checkAuth({ fresh: true });
    assert.deepEqual(h.asks.map(ask => ask.url), ['/api/auth/me', '/api/auth/me?fresh=1']);
    assert.equal(h.asks[0].signal.aborted, true);
    void h.context().checkAuth({ fresh: true });  // shares the open fresh one
    await settle();
    await h.asks[1].answer(200, PAT);
    await h.advance(20_000);
    assert.equal(h.asks.length, 2);
});

test('a navigation while a fresh ask is open is followed by one more, fresh too', async t => {
    const h = app(t);
    await h.signedIn();
    void h.context().checkAuth({ fresh: true });
    await h.navigate('/settings/tokens');
    assert.equal(h.asks.length, 1);
    await h.asks[0].answer(200, PAT);
    assert.deepEqual(h.asks.map(ask => ask.url), ['/api/auth/me?fresh=1', '/api/auth/me?fresh=1']);
    await h.asks[1].answer(200, PAT);
    assert.equal(h.asks.length, 2);
});

test("a password change that takes a fresh ask's place asks fresh too", async t => {
    const h = app(t);
    await h.signedIn();
    void h.context().checkAuth({ fresh: true });
    const changing = h.context().changePassword('old password', 'new password');
    await settle();
    assert.deepEqual(h.asks.map(ask => ask.url), ['/api/auth/me?fresh=1', '/api/auth/me?fresh=1']);
    await h.asks[1].answer(200, PAT);
    await changing;
    assert.equal(h.asks.length, 2);
});

for (const [name, leave] of [['signing out', h => h.context().logout()], ['closing the app', async h => h.unmount()]]) {
    test(`${name} with a navigation waiting asks nothing more`, async t => {
        const h = app(t);
        await h.signedIn();
        await h.navigate('/');
        await h.navigate('/settings');
        await leave(h);
        await settle();
        await h.advance(60_000);
        assert.equal(h.asks.length, 1);
        assert.equal(h.timers.size, 0);
        assert.equal(h.ended.mock.callCount(), 0);
    });
}
