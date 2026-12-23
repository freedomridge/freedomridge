// The image resizer serves only the logo (contract g37, rules 2 and 4), as a browser meets it: Next's resizer
// (/_next/image) answers an image for /logo.png and 400 for every other source, and the logo still loads at its natural
// size on the sign-in page and in the header. Data images must not be resized or altered by the front end. Written
// from the contract and the behaviour before the change, not from the change.
//
// Every request asks with the `w` and `q` of the logo's own srcset on the page, so a refusal is the resizer's answer to
// the source, not to a width or quality it does not allow. Only outcomes are asked: the status and the content type the
// resizer answers. Each answer is also printed ([resizer] lines), as the record of what a server answers.
//
// A sample's media is asked twice: by a page signed in, whose session's cookie goes with the request as a browser sends
// it, and by a page signed out. So the 400 is the resizer's own refusal and not the backend's 401 passed on. The image
// is a real PNG the test writes into the server's data root (FRIDGE_DATA_ROOT, which scripts/ci_local.sh exports; else
// <repository>/data, where the backend of ci.yml's e2e job looks), on a dataset of the test's own; both are removed
// afterwards.
//
// "Every other file in public/" is read from the folder when the test runs, so a file added later is asked too; the
// app's /favicon.ico, its other image served as it is, is always asked.
//
// Nothing here depends on the map, on timing or on how often a page's effects run: it holds under `next start` and
// under `next dev` alike.
import { randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, type APIResponse, type Locator, type Page } from '@playwright/test';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { stamp } from './access-helpers';
import { AUTH_STATE, retryOnReset } from './helpers';
import { png } from './masks-list-build-png';
import { ROOT } from './regions-fixture';

const LOGO = '/logo.png';
const PUBLIC = path.join(__dirname, '..', 'public');
const WHY = 'data images must not be resized or altered by the front end';

// --- The logo and its srcset ---

/** The width and height of the logo file itself (its PNG header). */
function logoFileSize(): { width: number; height: number } {
    const bytes = fs.readFileSync(path.join(PUBLIC, 'logo.png'));
    return { width: bytes.readUInt32BE(16), height: bytes.readUInt32BE(20) };
}

/** The `w` and `q` the page asks the resizer with: those of the first address in the logo's srcset. */
type Asked = { w: string; q: string };

async function askedOf(logo: Locator): Promise<Asked> {
    const srcset = (await logo.getAttribute('srcset')) ?? '';
    const first = srcset.split(',')[0].trim().split(/\s+/)[0];
    const address = new URL(first || 'about:blank', 'http://page.invalid');
    expect(address.pathname, `the logo's srcset asks the resizer: "${srcset}"`).toBe('/_next/image');
    expect(address.searchParams.get('url'), `the logo's srcset asks for the logo: "${srcset}"`).toBe(LOGO);
    const w = address.searchParams.get('w') ?? '';
    const q = address.searchParams.get('q') ?? '';
    expect(w, `a width in the logo's srcset: "${srcset}"`).toMatch(/^\d+$/);
    expect(q, `a quality in the logo's srcset: "${srcset}"`).toMatch(/^\d+$/);
    return { w, q };
}

const signInLogo = (page: Page) => page.locator('img[alt="Freedom Ridge"]');
const headerLogo = (page: Page) => page.locator('header img[alt="Freedom Ridge"]');

async function signInPageAsked(page: Page): Promise<Asked> {
    await page.goto('/login');
    await expect(signInLogo(page), 'the sign-in page shows the logo').toBeVisible({ timeout: 30_000 });
    return askedOf(signInLogo(page));
}

async function headerAsked(page: Page): Promise<Asked> {
    await page.goto('/');
    await expect(headerLogo(page), 'the header shows the logo').toBeVisible({ timeout: 30_000 });
    return askedOf(headerLogo(page));
}

/** The logo's <img> has loaded an image (not a broken one) with the logo file's own proportions. */
async function expectLoaded(logo: Locator, label: string) {
    await expect(logo, `${label} is on the page`).toBeVisible({ timeout: 30_000 });
    await expect
        .poll(() => logo.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0 && img.naturalHeight > 0), {
            message: `${label} loads an image`,
        })
        .toBe(true);
    const natural = await logo.evaluate((img: HTMLImageElement) => ({ width: img.naturalWidth, height: img.naturalHeight, from: img.currentSrc }));
    const file = logoFileSize();
    console.log(`[resizer] ${label}: loaded ${natural.width} x ${natural.height} from ${natural.from} (the file is ${file.width} x ${file.height})`);
    // Within a pixel of the file's proportions: a resized logo's height is rounded.
    expect(
        Math.abs(natural.height * file.width - natural.width * file.height),
        `${label} has the logo's natural proportions (${file.width} x ${file.height}); it loaded ${natural.width} x ${natural.height}`,
    ).toBeLessThanOrEqual(file.width);
}

// --- The resizer's answers ---

type Answer = { status: number; type: string; body: string };

async function read(response: APIResponse): Promise<Answer> {
    const type = response.headers()['content-type'] ?? '';
    const body = type.startsWith('image/') ? `${(await response.body()).length} bytes` : (await response.text()).slice(0, 300);
    return { status: response.status(), type, body };
}

const shown = (answer: Answer) => `${answer.status} (${answer.type || 'no content type'}) ${JSON.stringify(answer.body)}`;

function resizer(source: string, { w, q }: Asked): string {
    return `/_next/image?url=${encodeURIComponent(source)}&w=${w}&q=${q}`;
}

/** Asks the resizer for `source` through the page's own request context: its cookies, when it is signed in. */
async function ask(page: Page, source: string, asked: Asked, label: string): Promise<Answer> {
    const address = resizer(source, asked);
    const answer = await read(await retryOnReset(() => page.request.get(address)));
    console.log(`[resizer] ${label}: GET ${address} -> ${shown(answer)}`);
    return answer;
}

function expectRefused(answer: Answer, label: string) {
    expect.soft(answer.status, `${label}: the resizer must refuse it with 400, since ${WHY}; it answered ${shown(answer)}`).toBe(400);
    expect.soft(answer.type, `${label}: the answer is a refusal, not an image`).not.toMatch(/^image\//);
}

// --- A real sample ---

/** A dataset of the test's own with one sample, whose image is a real PNG in the server's data root. */
async function withSample(run: (sampleId: number) => Promise<void>) {
    const cookie = await adminLogin();
    const folder = path.join(process.env.FRIDGE_DATA_ROOT || path.join(ROOT, 'data'), `e2e-image-resizer-${randomUUID()}`);
    const file = path.join(folder, 'sample.png');
    fs.mkdirSync(folder, { recursive: true });
    fs.writeFileSync(file, png({ width: 48, height: 32, colorType: 2, samples: (x, y) => [x * 5, y * 7, 128] }));
    const dataset = await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-image-resizer-${stamp()}` }) });
    try {
        const { ids } = await apiFetch(cookie, `/datasets/${dataset.id}/samples`, {
            method: 'POST',
            body: JSON.stringify({ samples: [{ filepath: file, metadata: {} }] }),
        });
        await run(ids[0]);
    } finally {
        await deleteDatasetAndWait(cookie, dataset.id);
        fs.rmSync(file, { force: true });
        fs.rmdirSync(folder);
    }
}

/** Every file in public/ but the logo, as the address the app serves it at. */
function publicFilesButTheLogo(): string[] {
    return fs
        .readdirSync(PUBLIC, { recursive: true, encoding: 'utf8' })
        .filter(name => fs.statSync(path.join(PUBLIC, name)).isFile())
        .map(name => `/${name.split(path.sep).map(encodeURIComponent).join('/')}`)
        .filter(address => address !== LOGO);
}

// --- Signed out: the sign-in page ---

test.describe('signed out, on the sign-in page', () => {
    test('the sign-in page\'s logo loads at its natural size', async ({ page }) => {
        await page.goto('/login');
        await expectLoaded(signInLogo(page), 'the sign-in page\'s logo');
    });

    test('the resizer answers an image for the logo', async ({ page }) => {
        const answer = await ask(page, LOGO, await signInPageAsked(page), 'the logo');
        expect(answer.status, `the resizer serves the logo: it answered ${shown(answer)}`).toBe(200);
        expect(answer.type, 'the resizer answers the logo with an image').toMatch(/^image\//);
    });

    test('the resizer refuses a real sample\'s media asked without a session', async ({ page }) => {
        await withSample(async sampleId => {
            const asked = await signInPageAsked(page);
            const cookies = await page.context().cookies();
            expect(cookies.map(cookie => cookie.name), 'this page has no session').not.toContain('session_id');
            const media = `/api/samples/${sampleId}/media`;
            const direct = await read(await retryOnReset(() => page.request.get(media)));
            console.log(`[resizer] the sample's media itself, without a session: GET ${media} -> ${shown(direct)}`);
            expectRefused(await ask(page, media, asked, 'a sample\'s media, without a session'), 'a sample\'s media, without a session');
        });
    });

    test('the resizer refuses every other file the app serves as it is: public/ but the logo, and /favicon.ico', async ({ page }) => {
        const asked = await signInPageAsked(page);
        const publicFiles = publicFilesButTheLogo();
        console.log(`[resizer] files in public/ but the logo: ${publicFiles.length ? publicFiles.join(', ') : 'none'}`);
        const favicon = await retryOnReset(() => page.request.get('/favicon.ico'));
        expect(favicon.status(), 'the app serves /favicon.ico itself').toBe(200);
        for (const source of [...publicFiles, '/favicon.ico']) expectRefused(await ask(page, source, asked, source), source);
    });

    test('the resizer refuses the logo with a query string', async ({ page }) => {
        const source = `${LOGO}?v=1`;
        expectRefused(await ask(page, source, await signInPageAsked(page), source), source);
    });

    test('the resizer refuses a remote address', async ({ page }) => {
        const source = 'http://localhost:3000/media/x';
        expectRefused(await ask(page, source, await signInPageAsked(page), source), source);
    });
});

// --- Signed in: the header ---

test.describe('signed in, under the header', () => {
    test.use({ storageState: AUTH_STATE });

    test('the header\'s logo loads at its natural size', async ({ page }) => {
        await page.goto('/');
        await expectLoaded(headerLogo(page), 'the header\'s logo');
    });

    test('the resizer refuses a real sample\'s media asked with the signed-in session\'s cookie', async ({ page }) => {
        await withSample(async sampleId => {
            const asked = await headerAsked(page);
            const me = await retryOnReset(() => page.request.get('/api/auth/me'));
            expect(me.status(), 'this page is signed in: GET /api/auth/me').toBe(200);
            const media = `/api/samples/${sampleId}/media`;
            const direct = await read(await retryOnReset(() => page.request.get(media)));
            console.log(`[resizer] the sample's media itself, signed in: GET ${media} -> ${shown(direct)}`);
            expect(direct.status, `the sample's media is a real image this session may see: ${shown(direct)}`).toBe(200);
            expect(direct.type, 'the sample\'s media is an image').toMatch(/^image\//);
            expectRefused(await ask(page, media, asked, 'a sample\'s media, signed in'), 'a sample\'s media, signed in');
        });
    });
});
