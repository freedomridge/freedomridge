// Run with: node --test tests/session-asks-spec.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Transpile the real modules with the Node CommonJS loader. */
// Every navigation inside the app is followed by its own ask of who is signed in (GET /api/auth/me), written from the
// contract, not from the code:
// 1. A navigation that finds an ask open lets it finish and asks once more when it is answered, failed or ended at its
//    limit: one ask, however many navigations came meanwhile, and none when the open ask's own answer already says the
//    session is over. After a failed ask that one takes the place of the 5 s retry. This holds for the ask the tab
//    opens with too, while nobody is known to be signed in yet; and once that ask has failed, a navigation asks at once
//    in the place of its retry, as it does for a signed-in person.
// 2. An ask that never answers is aborted at 30 s and counts as a failed one: the person stays signed in, and it is
//    asked again after 5 s. An ask is answered when its body has been read: one whose body never ends has not been.
// 3. After signing in or changing the password the app goes by an answer asked after it: the older ask's answer, a 401
//    included, changes nothing.
// 4. The watchdog's check and the check a failed request starts go on sharing an open ask; a `fresh` ask goes on taking
//    an ordinary one's place.
//
// The tests know the app only by what it sends and shows. The real UserProvider, SessionCheck, ProtectedRoute and
// sign-in page run together as the root layout puts them, on stand-ins for React's hooks, the router, the network and
// the clock, so how the modules share the work is the code's own business. "Goes to sign in" is the tab's address.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { test } = require('node:test');
const ts = require('typescript');
const React = require('react');

const root = path.resolve(__dirname, '..');
const compiled = new Map();

function compile(filename) {
    if (!compiled.has(filename)) {
        compiled.set(filename, ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
            compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
            fileName: filename,
        }).outputText);
    }
    return compiled.get(filename);
}

/** Loads the app's modules, each once, with these stand-ins for the names they hold. */
function loader(standIns) {
    const loaded = new Map();
    return function load(filename) {
        if (loaded.has(filename)) return loaded.get(filename).exports;
        const made = new Module(filename);
        loaded.set(filename, made);
        made.filename = filename;
        made.paths = Module._nodeModulePaths(path.dirname(filename));
        const own = made.require.bind(made);
        made.require = name => {
            if (Object.hasOwn(standIns, name)) return standIns[name];
            const place = name.startsWith('@/') ? path.join(root, name.slice(2)) : name.startsWith('.') ? path.resolve(path.dirname(filename), name) : null;
            const source = place && [`${place}.ts`, `${place}.tsx`].find(file => fs.existsSync(file));
            return source ? load(source) : own(name);
        };
        made._compile(compile(filename), filename);
        return made.exports;
    };
}

const PAT = { id: 3, username: 'pat', role: 'power_user', must_change_password: false, is_active: true };
const GUEST = { id: 9, username: 'demo-guest', role: 'guest', must_change_password: false, is_active: true };
const BUSY = [503, { detail: 'Busy' }];
const INACTIVE = [403, { detail: 'Account is inactive' }];
const UNREACHABLE = 'unreachable';
const UNENDING = 'unending';

/**
 * A tab of the app opened at `at`, with the server's session `session` (null: signed out). The server answers each ask as
 * things stood when it was sent (`trouble`: another answer, or none), at once, or, while `server.holding`, when the test
 * says `answer(i)`.
 */
async function openTab(t, { at = '/datasets/1', session = PAT, holding = false, trouble = null } = {}) {
    // The clock, which only `advance` moves.
    let now = 1_000_000;
    const timers = new Map();
    const later = (run, ms, every) => {
        const key = {};
        timers.set(key, { at: now + (ms > 0 ? ms : 0), every, run });
        return key;
    };
    const runDue = until => {
        const [due] = [...timers].filter(([, timer]) => timer.at <= until).sort(([, a], [, b]) => a.at - b.at);
        if (!due) return false;
        const [key, timer] = due;
        now = Math.max(now, timer.at);
        if (timer.every) timer.at += timer.every;
        else timers.delete(key);
        timer.run();
        return true;
    };
    t.mock.method(Date, 'now', () => now);
    t.mock.method(global, 'setTimeout', (run, ms, ...args) => later(() => run(...args), ms));
    t.mock.method(global, 'setInterval', (run, ms, ...args) => later(() => run(...args), ms, ms));
    t.mock.method(global, 'clearTimeout', key => { timers.delete(key); });
    t.mock.method(global, 'clearInterval', key => { timers.delete(key); });
    t.mock.method(AbortSignal, 'timeout', ms => {
        const controller = new AbortController();
        later(() => controller.abort(new DOMException('The operation timed out.', 'TimeoutError')), ms);
        return controller.signal;
    });

    // The server and the network.
    const server = { session, holding, trouble };
    const asks = [];
    const doors = {
        '/api/config': () => ({ demo_mode: true }),
        '/api/auth/login': () => { server.session = PAT; return {}; },
        '/api/auth/demo-login': () => { server.session = GUEST; return {}; },
        '/api/auth/change-password': () => { server.session = { ...server.session, must_change_password: false }; return {}; },
        '/api/auth/logout': () => { server.session = null; return {}; },
    };
    const response = ([status, body]) => new Response(JSON.stringify(body), { status });
    // Its headers are here and its body never ends; as in a browser, aborting the request makes reading it fail.
    const unending = signal => new Response(new ReadableStream({
        start(body) { signal?.addEventListener('abort', () => body.error(signal.reason)); },
    }));
    const whoIsSignedIn = (url, signal) => new Promise((resolve, reject) => {
        const reply = server.trouble ?? (server.session ? [200, server.session] : [401, { detail: 'Not authenticated' }]);
        const answer = () => {
            if (reply === UNREACHABLE) reject(new TypeError('Failed to fetch'));
            else resolve(reply === UNENDING ? unending(signal) : response(reply));
        };
        if (signal?.aborted) reject(signal.reason);
        signal?.addEventListener('abort', () => reject(signal.reason));
        asks.push({ at: now, fresh: url.searchParams.get('fresh') === '1', signal, answer });
        if (!server.holding) answer();
    });
    t.mock.method(global, 'fetch', async (input, init) => {
        const url = new URL(input?.url ?? input, 'http://app.test');
        if (url.pathname === '/api/auth/me') return whoIsSignedIn(url, init?.signal ?? input?.signal);
        assert.ok(doors[url.pathname], `a request the test doesn't know: ${url.pathname}`);
        return response([200, doors[url.pathname]()]);
    });

    // The page's address: the router's moves inside the app, and full loads (kept, not followed).
    let dirty = false;
    const loads = [];
    const address = {
        origin: 'http://app.test',
        pathname: at.split('?')[0],
        search: at.includes('?') ? `?${at.split('?')[1]}` : '',
        get href() { return `${this.origin}${this.pathname}${this.search}`; },
        set href(to) { loads.push(to); },
    };
    const go = to => {
        const url = new URL(to, address.origin);
        address.pathname = url.pathname;
        address.search = url.search;
        dirty = true;
    };
    const router = { push: go, replace: go, refresh() {}, prefetch() {} };

    const old = { window: global.window, document: global.document };
    global.document = Object.assign(new EventTarget(), { visibilityState: 'visible', hidden: false });
    global.window = Object.assign(new EventTarget(), {
        location: address,
        fetch: (...args) => fetch(...args),
        setTimeout: (...args) => setTimeout(...args),
        clearTimeout: key => clearTimeout(key),
        setInterval: (...args) => setInterval(...args),
        clearInterval: key => clearInterval(key),
    });
    let ended = 0;
    window.addEventListener('fridge:unauthorized', () => { ended += 1; });

    // React, as far as these modules use it: each function component keeps its hooks from render to render, effects run
    // after the render, children's first, and a component no longer rendered is cleaned up.
    const instances = new Map();
    const contexts = new Map();
    let current = null;
    let shown = [];
    const hook = make => (current.hooks[current.cursor++] ??= make());
    const unchanged = (before, after) => !!before && !!after && before.length === after.length && before.every((value, i) => Object.is(value, after[i]));
    const kept = (make, deps) => {
        const memo = hook(() => ({}));
        if (!unchanged(memo.deps, deps)) Object.assign(memo, { value: make(), deps });
        return memo.value;
    };
    const effect = (run, deps) => {
        const made = hook(() => ({}));
        if (unchanged(made.deps, deps)) return;
        Object.assign(made, { run, deps });
        current.effects.push(made);
    };
    const react = {
        ...React,
        useState(initial) {
            const state = hook(() => {
                const made = { value: typeof initial === 'function' ? initial() : initial };
                made.set = next => {
                    const value = typeof next === 'function' ? next(made.value) : next;
                    if (Object.is(value, made.value)) return;
                    made.value = value;
                    dirty = true;
                };
                return made;
            });
            return [state.value, state.set];
        },
        useRef: initial => hook(() => ({ current: initial })),
        useCallback: (callback, deps) => kept(() => callback, deps),
        useMemo: kept,
        useEffect: effect,
        useLayoutEffect: effect,
        useEffectEvent(callback) {
            const event = hook(() => {
                const made = {};
                made.call = (...args) => made.latest(...args);
                return made;
            });
            event.latest = callback;
            return event.call;
        },
        useContext: context => contexts.get(context),
    };

    const watchers = new Set();
    const cache = { subscribe(callback) { watchers.add(callback); return () => watchers.delete(callback); } };
    const queryClient = { clear() {}, resetQueries: async () => {}, invalidateQueries: async () => {}, getQueryCache: () => cache, getMutationCache: () => cache };
    const PasswordWindow = () => null;
    const load = loader({
        react,
        'next/navigation': {
            useRouter: () => router,
            usePathname: () => address.pathname,
            useSearchParams: () => new URLSearchParams(address.search),
        },
        'next/image': { __esModule: true, default: () => null },
        '@tanstack/react-query': { useQueryClient: () => queryClient, isCancelledError: error => error?.name === 'CancelledError' },
        './ChangePasswordModal': { ChangePasswordModal: PasswordWindow },
        '@/components/ChangePasswordModal': { ChangePasswordModal: PasswordWindow },
    });
    const userContext = load(path.join(root, 'contexts/UserContext.tsx'));
    const { SessionCheck } = load(path.join(root, 'components/SessionCheck.tsx'));
    const { ProtectedRoute } = load(path.join(root, 'components/ProtectedRoute.tsx'));
    const { default: SignInPage } = load(path.join(root, 'app/login/page.tsx'));

    const leave = instance => instance.hooks.forEach(made => made.cleanup?.());
    const render = () => {
        dirty = false;
        shown = [];
        const here = new Set();
        const effects = [];
        const show = (node, place) => {
            if (Array.isArray(node)) {
                node.forEach((child, i) => show(child, `${place}.${i}`));
                return;
            }
            if (!React.isValidElement(node)) return;
            const { type, props } = node;
            if (typeof type !== 'function') {
                if (typeof type === 'object') contexts.set(type._context ?? type, props.value);
                shown.push(node);
                show(props.children, `${place}>`);
                return;
            }
            const name = `${place}:${type.name}`;
            const instance = instances.get(name) ?? { hooks: [] };
            Object.assign(instance, { type, props, cursor: 0, effects: [] });
            instances.set(name, instance);
            here.add(name);
            current = instance;
            show(type(props), name);
            effects.push(...instance.effects);
        };
        const page = React.createElement(address.pathname === '/login' ? SignInPage : ProtectedRoute);
        show(React.createElement(userContext.UserProvider, null, React.createElement(SessionCheck), page), 'app');
        for (const [name, instance] of [...instances]) {
            if (here.has(name)) continue;
            instances.delete(name);
            leave(instance);
        }
        effects.forEach(made => made.cleanup?.());
        effects.forEach(made => { made.cleanup = made.run(); });
    };

    // Lets everything under way finish: answers on their way, timers due now, and the renders they cause.
    const settle = async () => {
        let asked = asks.length;
        for (let quiet = 0, turns = 0; quiet < 20; quiet++, turns++) {
            assert.ok(turns < 2_000, `the app never comes to rest: ${asks.length} asks`);
            await new Promise(resolve => setImmediate(resolve));
            if (dirty) render();
            else if (!runDue(now) && asks.length === asked) continue;
            asked = asks.length;
            quiet = 0;
        }
    };

    t.after(() => {
        instances.forEach(leave);
        global.window = old.window;
        global.document = old.document;
    });
    render();
    await settle();
    return {
        asks, server, loads, settle,
        /** What the app tells its pages of who is signed in, and does for them. */
        get me() { return userContext.useUser(); },
        get path() { return address.pathname; },
        get ended() { return ended; },
        /** When each ask was sent, ms after the first. */
        get times() { return asks.map(ask => ask.at - asks[0].at); },
        get passwordWindowOpen() { return [...instances.values()].some(instance => instance.type === PasswordWindow && instance.props.open); },
        async answer(i) { asks[i].answer(); await settle(); },
        async navigate(to) { go(to); await settle(); },
        async advance(ms) {
            const until = now + ms;
            while (runDue(until)) await settle();
            now = until;
        },
        /** A request of the page's own fails without a status. */
        async failRequest() {
            watchers.forEach(callback => callback({ type: 'updated', action: { type: 'error', error: new TypeError('Failed to fetch') } }));
            await settle();
        },
        /** The person comes back to the tab. */
        async showAgain() { document.dispatchEvent(new Event('visibilitychange')); await settle(); },
        async signIn() {
            void shown.find(element => element.type === 'form').props.onSubmit({ preventDefault() {} });
            await settle();
        },
        async signInAsGuest() {
            void shown.find(element => element.type === 'button' && String(element.props.children).includes('Guest')).props.onClick();
            await settle();
        },
    };
}

/** A tab at rest on a dataset page, `session` signed in, its asks counted from here; the next ones are held. */
async function signedIn(t, session = PAT) {
    const tab = await openTab(t, { session });
    assert.equal(tab.me.user?.username, session.username);
    assert.equal(tab.path, '/datasets/1');
    tab.asks.length = 0;
    tab.server.holding = true;
    return tab;
}

const aborted = ask => ask.signal?.aborted === true;

function assertStillSignedIn(tab, at) {
    assert.equal(tab.me.user?.username, 'pat', 'the person is signed in');
    assert.equal(tab.path, at, 'and on the page they went to');
    assert.equal(tab.ended, 0, 'and no end of the session was announced');
}

function assertAtSignIn(tab) {
    assert.equal(tab.path, '/login', 'the tab goes to sign in');
    assert.equal(tab.me.user, null);
    assert.equal(tab.ended, 1, 'and the end of the session was announced once');
}

const OPEN_ASKS = [
    ["a navigation's", tab => tab.navigate('/')],
    ["a failed request's", tab => tab.failRequest()],
    ["the API Tokens page's fresh ask", tab => { void tab.me.checkAuth({ fresh: true }); return tab.settle(); }],
];

// A navigation's own, a failed request's (the watchdog's), and the one that asks the server to read afresh.
for (const [whose, open] of OPEN_ASKS) {
    test(`a navigation that finds an ask open (${whose}) is followed by one more ask as soon as that one is answered`, async t => {
        const tab = await signedIn(t);
        await open(tab);
        assert.equal(tab.asks.length, 1);
        await tab.advance(2_000);
        await tab.navigate('/settings');
        assert.equal(tab.asks.length, 1, 'the navigation lets the open ask finish');
        assert.equal(aborted(tab.asks[0]), false, 'which is not aborted');
        await tab.advance(1_000);
        await tab.answer(0);
        assert.deepEqual(tab.times, [0, 3_000], 'and an ask made after the navigation follows its answer at once');
        await tab.answer(1);
        await tab.advance(25_000);
        assert.equal(tab.asks.length, 2, 'one more ask, not several');
        assertStillSignedIn(tab, '/settings');
    });
}

test('several navigations while one ask is open are followed by one more ask, not one each', async t => {
    const tab = await signedIn(t);
    await tab.navigate('/');
    for (const to of ['/settings', '/users', '/settings/storage']) await tab.navigate(to);
    assert.equal(tab.asks.length, 1);
    await tab.answer(0);
    assert.equal(tab.asks.length, 2, 'one more ask as the open one is answered');
    await tab.answer(1);
    await tab.advance(25_000);
    assert.equal(tab.asks.length, 2, 'and no other');
    assertStillSignedIn(tab, '/settings/storage');
});

test('a navigation that finds the further ask open is followed by one more in its turn', async t => {
    const tab = await signedIn(t);
    await tab.navigate('/');
    await tab.navigate('/settings');
    await tab.answer(0);
    assert.equal(tab.asks.length, 2, 'the second navigation is followed by its ask');
    await tab.navigate('/users');
    assert.equal(tab.asks.length, 2);
    await tab.answer(1);
    assert.equal(tab.asks.length, 3, 'and the third by its own');
    await tab.answer(2);
    await tab.advance(25_000);
    assert.equal(tab.asks.length, 3);
    assertStillSignedIn(tab, '/users');
});

test('a navigation while the ask the tab opened with is open, nobody known to be signed in yet: signed in, one more ask follows', async t => {
    const tab = await openTab(t, { holding: true });
    assert.equal(tab.me.isLoading, true);
    await tab.navigate('/settings');
    assert.equal(tab.asks.length, 1, 'the navigation lets the opening ask finish');
    await tab.answer(0);
    assert.equal(tab.asks.length, 2, 'and is followed by an ask of its own');
    await tab.answer(1);
    await tab.advance(25_000);
    assert.equal(tab.asks.length, 2, 'one more ask, not several');
    assertStillSignedIn(tab, '/settings');
});

test('a navigation while the ask the tab opened with is open, nobody known to be signed in yet: signed out, no more follow', async t => {
    const tab = await openTab(t, { session: null, holding: true });
    await tab.navigate('/settings');
    await tab.answer(0);
    assertAtSignIn(tab);
    await tab.advance(65_000);
    assert.equal(tab.asks.length, 1, 'no further ask');
});

for (const [name, trouble] of [['no answer from the network', UNREACHABLE], ['a 503', BUSY]]) {
    test(`a navigation after the ask the tab opened with failed (${name}), nobody known to be signed in yet, asks at once in place of the retry`, async t => {
        const tab = await openTab(t, { trouble });
        assert.equal(tab.me.isLoading, true);
        await tab.advance(2_000);
        tab.server.trouble = null;
        await tab.navigate('/settings');
        assert.deepEqual(tab.times, [0, 2_000], 'at once');
        await tab.advance(25_000);
        assert.equal(tab.asks.length, 2, 'and the waiting retry is cancelled');
        assertStillSignedIn(tab, '/settings');
    });
}

test('that ask fails too, nobody known to be signed in yet: one retry 5 s after it, not two', async t => {
    const tab = await openTab(t, { trouble: UNREACHABLE });
    await tab.advance(2_000);
    await tab.navigate('/settings');
    await tab.advance(10_000);
    assert.deepEqual(tab.times, [0, 2_000, 7_000, 12_000], 'the ask at once, then the retries 5 s apart');
    assert.equal(tab.me.isLoading, true, 'still waiting to know who is signed in');
    assert.equal(tab.path, '/settings');
});

test('a session that ended between two navigations, the first ask still open, sends the tab to sign in', async t => {
    const tab = await signedIn(t);
    await tab.navigate('/');
    tab.server.session = null;
    await tab.navigate('/settings');
    tab.server.holding = false;
    await tab.answer(0);  // asked before the session ended, so it says pat is signed in
    assertAtSignIn(tab);
});

for (const [name, end] of [
    ['401', server => { server.session = null; }],
    ["a deactivated account's 403", server => { server.trouble = INACTIVE; }],
]) {
    test(`the open ask's own answer says the session is over (${name}): the tab goes to sign in and the further ask falls away`, async t => {
        const tab = await signedIn(t);
        end(tab.server);
        await tab.navigate('/');
        await tab.navigate('/settings');
        await tab.answer(0);
        assertAtSignIn(tab);
        await tab.advance(65_000);
        assert.equal(tab.asks.length, 1, 'no further ask');
    });
}

for (const [name, trouble] of [['no answer from the network', UNREACHABLE], ['a 503', BUSY]]) {
    test(`the open ask fails (${name}) while a navigation waits for it: the further ask is sent at once, in place of the retry`, async t => {
        const tab = await signedIn(t);
        tab.server.trouble = trouble;
        await tab.navigate('/');
        await tab.navigate('/settings');
        Object.assign(tab.server, { trouble: null, holding: false });
        await tab.answer(0);
        assert.deepEqual(tab.times, [0, 0], 'the further ask, at once');
        await tab.advance(25_000);
        assert.equal(tab.asks.length, 2, 'and no retry of the failed one after it');
        assertStillSignedIn(tab, '/settings');
    });
}

test('the further ask fails too: one retry 5 s after it, not two', async t => {
    const tab = await signedIn(t);
    tab.server.trouble = UNREACHABLE;
    await tab.navigate('/');
    await tab.navigate('/settings');
    tab.server.holding = false;
    await tab.answer(0);
    await tab.advance(10_000);
    assert.deepEqual(tab.times, [0, 0, 5_000, 10_000], 'the further ask at once, then the retries 5 s apart');
    assertStillSignedIn(tab, '/settings');
});

for (const [name, open] of [OPEN_ASKS[0], OPEN_ASKS[2]]) {
    test(`an ask that never answers (${name}) ends at 30 s: the person stays signed in and is asked for again 5 s later`, async t => {
        const tab = await signedIn(t);
        await open(tab);
        const { path: at } = tab;
        tab.server.holding = false;
        await tab.advance(29_999);
        assert.equal(aborted(tab.asks[0]), false, 'not ended before its limit');
        await tab.advance(1);
        assert.equal(aborted(tab.asks[0]), true, 'ended at 30 s');
        await tab.advance(20_000);
        assert.deepEqual(tab.times, [0, 35_000], 'asked again after the 5 s of a failed ask, once');
        assertStillSignedIn(tab, at);
    });
}

test('an answer whose headers arrive but whose body never ends is ended at 30 s too, and asked for again 5 s later', async t => {
    const tab = await signedIn(t);
    Object.assign(tab.server, { trouble: UNENDING, holding: false });
    await tab.navigate('/');
    tab.server.trouble = null;
    await tab.advance(29_999);
    assert.equal(tab.asks.length, 1);
    assert.equal(aborted(tab.asks[0]), false, 'not ended before its limit');
    await tab.advance(1);
    assert.equal(aborted(tab.asks[0]), true, 'ended at 30 s');
    await tab.advance(20_000);
    assert.deepEqual(tab.times, [0, 35_000], 'asked again after the 5 s of a failed ask, once');
    assertStillSignedIn(tab, '/');
});

test('the ask the tab opens with never answers: no sign-in page, and the next ask finds the person signed in', async t => {
    const tab = await openTab(t, { holding: true });
    await tab.advance(30_000);
    assert.equal(tab.me.isLoading, true, 'still waiting to know who is signed in');
    assert.equal(tab.path, '/datasets/1');
    tab.server.holding = false;
    await tab.advance(5_000);
    assert.deepEqual(tab.times, [0, 35_000], 'asked again 5 s after the limit');
    assert.equal(tab.me.isLoading, false);
    assertStillSignedIn(tab, '/datasets/1');
});

test('a navigation waiting for an ask that never answers is followed by its own ask at 30 s, and no retry comes after it', async t => {
    const tab = await signedIn(t);
    await tab.navigate('/');
    await tab.advance(10_000);
    await tab.navigate('/settings');
    tab.server.holding = false;
    await tab.advance(45_000);
    assert.deepEqual(tab.times, [0, 30_000], 'one further ask, as the open one ends at its limit');
    assertStillSignedIn(tab, '/settings');
});

test('a navigation after an ask ended at its limit asks at once, in place of the retry', async t => {
    const tab = await signedIn(t);
    await tab.navigate('/');
    tab.server.holding = false;
    await tab.advance(32_000);
    await tab.navigate('/settings');
    assert.deepEqual(tab.times, [0, 32_000], 'at once');
    await tab.advance(20_000);
    assert.equal(tab.asks.length, 2, 'and once');
    assertStillSignedIn(tab, '/settings');
});

test("a check that never answers no longer stops the checks after it: a failed request asks again once its 30 s have passed", async t => {
    const tab = await signedIn(t);
    await tab.failRequest();
    tab.server.holding = false;
    await tab.advance(40_000);
    assert.deepEqual(tab.times, [0, 35_000], 'the check ended at its limit and was asked again');
    await tab.failRequest();
    assert.deepEqual(tab.times, [0, 35_000, 40_000], 'and the next failed request checks');
    assertStillSignedIn(tab, '/datasets/1');
});

for (const [name, check] of [
    ['a failed request', tab => tab.failRequest()],
    ['the person coming back to the tab', tab => tab.showAgain()],
    ["the watchdog's timer", tab => tab.advance(20_000)],  // 65 s after the tab opened: its minute has passed
]) {
    test(`${name} shares an open ask and sends none, then or after it`, async t => {
        const tab = await signedIn(t);
        await tab.advance(45_000);
        await tab.navigate('/');
        await check(tab);
        assert.equal(tab.asks.length, 1, 'shares the open ask');
        await tab.answer(0);
        await tab.advance(25_000);
        assert.equal(tab.asks.length, 1, 'and is not followed by an ask of its own');
        assertStillSignedIn(tab, '/');
    });
}

test("a fresh ask takes an open ordinary one's place: the older answer, a 401, changes nothing", async t => {
    const tab = await signedIn(t);
    tab.server.session = null;
    await tab.navigate('/');
    tab.server.session = PAT;
    void tab.me.checkAuth({ fresh: true });
    await tab.settle();
    assert.deepEqual(tab.asks.map(ask => ask.fresh), [false, true]);
    await tab.answer(0);
    assertStillSignedIn(tab, '/');
    await tab.answer(1);
    assertStillSignedIn(tab, '/');
});

test('signing out while a navigation waits for an open ask: no further ask, and no "session expired"', async t => {
    const tab = await signedIn(t);
    await tab.navigate('/');
    await tab.navigate('/settings');
    void tab.me.logout();
    await tab.settle();
    await tab.answer(0);
    await tab.advance(65_000);
    assert.equal(tab.path, '/login');
    assert.equal(tab.me.user, null);
    assert.equal(tab.asks.length, 1);
    assert.equal(tab.ended, 0);
});

test('signing in with a password while the ask the sign-in page opened with is open: its 401, coming after, does not sign the person out', async t => {
    const tab = await openTab(t, { at: '/login?next=%2Fdatasets%2F1', session: null, holding: true });
    assert.equal(tab.asks.length, 1);
    tab.server.holding = false;
    await tab.signIn();
    await tab.answer(0);
    assertStillSignedIn(tab, '/datasets/1');
    await tab.advance(25_000);
    assertStillSignedIn(tab, '/datasets/1');
});

test('signing in with a password asks anew at once, and the older 401 changes nothing while that ask is under way', async t => {
    const tab = await openTab(t, { at: '/login?next=%2Fdatasets%2F1', session: null, holding: true });
    await tab.signIn();
    assert.equal(tab.asks.length, 2, 'an ask made after the sign-in, without waiting for the one made before it');
    await tab.answer(0);
    assert.equal(tab.ended, 0, 'the older 401 announces nothing');
    tab.server.holding = false;
    await tab.answer(1);
    assertStillSignedIn(tab, '/datasets/1');
});

// A guest's sign-in ends in a full page load, which asks anew by itself: the older ask can only hold it up.
test('signing in as a guest is not held up by the ask the sign-in page opened with', async t => {
    const tab = await openTab(t, { at: '/login', session: null, holding: true });
    tab.server.holding = false;
    await tab.signInAsGuest();
    assert.deepEqual(tab.loads, ['/'], 'on to the app, the older ask still open');
});

for (const [name, open] of [
    ['an ordinary ask', tab => tab.showAgain()],
    ['a fresh ask', tab => { void tab.me.checkAuth({ fresh: true }); return tab.settle(); }],
]) {
    test(`changing a password that had to be changed while ${name} is open: the older answer does not bring the window back`, async t => {
        const tab = await signedIn(t, { ...PAT, must_change_password: true });
        assert.equal(tab.passwordWindowOpen, true);
        await open(tab);
        assert.equal(tab.asks.length, 1);
        tab.server.holding = false;
        void tab.me.changePassword('old', 'new');
        await tab.settle();
        await tab.answer(0);
        assert.equal(tab.me.user?.must_change_password, false, 'the change is not asked for again');
        assert.equal(tab.passwordWindowOpen, false, 'no window asks for a new password');
        await tab.advance(25_000);
        assert.equal(tab.passwordWindowOpen, false, 'no window asks for a new password');
        assertStillSignedIn(tab, '/datasets/1');
    });
}

test('changing the password asks anew at once, and the older answer opens no window while that ask is under way', async t => {
    const tab = await signedIn(t, { ...PAT, must_change_password: true });
    await tab.showAgain();
    void tab.me.changePassword('old', 'new');
    await tab.settle();
    assert.equal(tab.asks.length, 2, 'an ask made after the change, without waiting for the one made before it');
    await tab.answer(0);
    assert.equal(tab.passwordWindowOpen, false, 'no window asks for a new password');
    await tab.answer(1);
    assert.equal(tab.passwordWindowOpen, false, 'no window asks for a new password');
    assertStillSignedIn(tab, '/datasets/1');
});
