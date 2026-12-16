import { defineConfig } from '@playwright/test';

// The specs whose tests make the server lay out a map for real (a reduce, a managed re-fit). A fit keeps the API busy
// for seconds (numba's threads and first-call compiles), and a spec waiting on the API meanwhile timed out. The project
// also holds the specs that measure the page's own main-thread work (long tasks), which need the machine to themselves.
const FITS = /\.fits\.spec\.ts$/;

// GUI smoke tests. Requires the Freedom Ridge backend on :8000 (E2E_API_URL to
// override). A frontend server already running on :3000 (E2E_BASE_URL to override) is
// reused, whichever kind it is; otherwise the production build is made and served (webServer).
const BASE_URL = process.env.E2E_BASE_URL || 'http://localhost:3000';
// The backend the tests call. The server started below proxies the pages' API requests to it: Next's rewrites read
// FRIDGE_BACKEND_URL (next.config.ts), and the build keeps what they read.
const BACKEND_URL = new URL(process.env.E2E_API_URL || 'http://localhost:8000/api').origin;

export default defineConfig({
    testDir: './e2e',
    timeout: 60_000,
    // A state wait (an expect with no timeout of its own) must outlast a slow moment of the one backend every worker
    // shares (16 of them on a 32-core machine). A wait that means to check speed names its own timeout. Both projects.
    expect: { timeout: 15_000 },
    retries: 0,
    reporter: [['list']],
    projects: [
        // Every other spec, in parallel as before.
        { name: 'default', testIgnore: FITS },
        // Then the fits, after the default project has finished, one file at a time and each file's tests in order.
        // A file filter naming a fits spec would run the whole default project first, as its dependency: to run just
        // it, `npx playwright test --project=fits --no-deps <file>`. A failed default spec also skips this project in the
        // same command, so scripts/ci_local.sh runs the two projects as two commands.
        { name: 'fits', testMatch: FITS, dependencies: ['default'], fullyParallel: false, workers: 1 },
    ],
    use: {
        baseURL: process.env.E2E_BASE_URL || 'http://localhost:3000',
        trace: 'retain-on-failure',
    },
    globalSetup: './e2e/global-setup',
    globalTeardown: './e2e/global-teardown',
    // The production build served by `next start`, as users run the app: under `next dev` React's Strict Mode mounts
    // twice and the page does work no user's page does. Idle connections are kept for 10 minutes (Node closes them after
    // 6 s): a Playwright request context lives for one test and reuses a kept-alive connection with no time limit of its
    // own, and a request sent just as the server closed it failed with ECONNRESET. 10 minutes is longer than the longest
    // time limit a test sets (420 s today). The time limit covers the build too: 17 s on a 32-core machine, a minute or
    // two on a 4-core CI runner; 10 minutes leaves room for a slow one and still fails a build that hangs.
    webServer: {
        command: `npm run build && npx next start --port ${new URL(BASE_URL).port || '3000'} --keepAliveTimeout 600000`,
        url: BASE_URL,
        env: { FRIDGE_BACKEND_URL: BACKEND_URL },
        reuseExistingServer: true,
        timeout: 600_000,
    },
});
