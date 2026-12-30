import { test, expect } from '@playwright/test';
import { generateColor } from '../lib/annotation-utils';
import { gray, grayRect, inRect } from './masks-list-build-png';
import { canvasPixels, cell, mockVersion, openVersion, rgb, type Saved } from './masks-grid-build-mock';

// The grid's masks (contract g13, section 5), the builder's own tests, on the version page's own grid (every overlay
// on, whole images) with a mocked API: what a cell asks for and draws.

const PRODUCTION = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';
const W = 40;
const H = 30;
const CUP = inRect(0, 0, 29, 29);
const COFFEE = inRect(5, 5, 14, 14);
const SAUCER = inRect(32, 0, 39, 29);
const FILES = {
    'cup.png': gray(W, H, (x, y) => (CUP(x, y) ? 255 : 0)),
    'coffee.png': gray(W, H, (x, y) => (COFFEE(x, y) ? 1 : 0)),
    'saucer.png': gray(W, H, (x, y) => (SAUCER(x, y) ? 7 : 0)),
    'p1.png': gray(W, H, (x, y) => (CUP(x, y) ? 1 : SAUCER(x, y) ? 2 : 0)),
    'p2.png': gray(W, H, (x, y) => (COFFEE(x, y) ? 1 : 0)),
};

/** The picture a cell of the image's size must hold: the coffee on its cup, the saucer apart. */
function cupPicture(labels: Record<string, string> = {}): number[] {
    const colour = (label: string) => rgb(labels[label] ?? generateColor(label));
    const want: number[] = [];
    for (let y = 0; y < H; y++) {
        for (let x = 0; x < W; x++) {
            const label = COFFEE(x, y) ? 'coffee' : CUP(x, y) ? 'cup' : SAUCER(x, y) ? 'saucer' : null;
            want.push(...(label ? [...colour(label), 255] : [0, 0, 0, 0]));
        }
    }
    return want;
}

/** Each address asked for, sorted: exactly under the production build, each once under `next dev` (9.9). */
function asked(list: string[]): string[] {
    const sorted = [...list].sort();
    return PRODUCTION ? sorted : [...new Set(sorted)];
}

test('a cell draws its masks list in one canvas of its picture size, the part on its whole, each file asked for once', async ({ page }) => {
    const cupFirst = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'coffee.png', label: 'coffee', id: 2 },
        { maskPath: 'saucer.png', label: 'saucer', id: 'c' },
    ];
    const packed = [
        { maskPath: 'p1.png', label: 'cup', id: 'a', pixel_value: 1 },
        { maskPath: 'p2.png', label: 'coffee', id: 2, pixel_value: 1 },
        { maskPath: 'p1.png', label: 'saucer', id: 'c', pixel_value: 2 },
    ];
    const media = await mockVersion(page, [
        { id: 7, metadata: { instances: cupFirst } },
        { id: 8, metadata: { instances: [...cupFirst].reverse() } },
        { id: 9, metadata: { instances: packed } },
        { id: 10, metadata: { other: 'no mask here' } },
    ], FILES, { colors: { instances: { valueColors: { cup: '#ff00ff' } } } });
    await openVersion(page);
    const want = cupPicture({ cup: '#ff00ff' });
    for (const id of [7, 8, 9]) {
        const canvas = cell(page, id).getByTestId('masks-canvas-instances');
        await expect.poll(() => canvasPixels(canvas)).toEqual(want);
        expect(await canvas.evaluate((c: HTMLCanvasElement) => [c.width, c.height, getComputedStyle(c).pointerEvents, getComputedStyle(c).objectFit]))
            .toEqual([W, H, 'none', 'contain']);
    }
    await expect(cell(page, 10).locator('canvas')).toHaveCount(0);
    expect(asked(media.asked)).toEqual(['7 2', '7 a', '7 c', '8 2', '8 a', '8 c', '9 2', '9 a']);
    await expect(page.getByTestId('cell-mask-missing')).toHaveCount(0);
});

test('a file that fails leaves its cell the masks that arrived and a mark, and is not asked for again', async ({ page }) => {
    const list = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'gone.png', label: 'gone', id: 'g' },
    ];
    const media = await mockVersion(page, [{ id: 7, metadata: { instances: list } }, { id: 8, metadata: { instances: [list[0]] } }],
        { 'cup.png': FILES['cup.png'], 'gone.png': 500 });
    await openVersion(page);
    const mark = cell(page, 7).getByTestId('cell-mask-missing');
    await expect(mark).toHaveCount(1);
    await expect(mark).toHaveAttribute('title', /could not be loaded/);
    await expect.poll(async () => (await canvasPixels(cell(page, 7).getByTestId('masks-canvas-instances')))[(20 * W + 20) * 4 + 3]).toBe(255);
    // The other cell finished after it: the failed file was still asked for once only.
    await expect.poll(async () => (await canvasPixels(cell(page, 8).getByTestId('masks-canvas-instances')))[(20 * W + 20) * 4 + 3]).toBe(255);
    expect(media.asked.filter(a => a === '7 g').length).toBe(PRODUCTION ? 1 : media.asked.filter(a => a === '7 g').length);
    expect(new Set(media.asked.filter(a => a === '7 g')).size).toBe(1);
});

test('a refused mask is asked for again after its Retry-After, and drawn', async ({ page }) => {
    let refusals = 0;
    await mockVersion(page, [{ id: 7, metadata: { instances: [{ maskPath: 'cup.png', label: 'cup', id: 'a' }] } }], {
        'cup.png': async route => {
            if (refusals++ < 2) await route.fulfill({ status: 429, headers: { 'Retry-After': '1' }, body: '' });
            else await route.fulfill({ contentType: 'image/png', body: FILES['cup.png'] });
        },
    });
    await openVersion(page);
    await expect.poll(async () => (await canvasPixels(cell(page, 7).getByTestId('masks-canvas-instances')))[(20 * W + 20) * 4 + 3],
        { timeout: 15_000 }).toBe(255);
    expect(refusals).toBeGreaterThanOrEqual(3);
    await expect(page.getByTestId('cell-mask-missing')).toHaveCount(0);
});

test('a page asks for at most 16 masks at once across its cells, and draws them all', async ({ page }) => {
    const samples = Array.from({ length: 20 }, (_, i) => ({
        id: 100 + i,
        metadata: { instances: ['cup', 'coffee', 'saucer'].map((label, k) => ({ maskPath: `${label}.png`, label, id: `${i}-${k}` })) },
    }));
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    await expect.poll(() => media.held.length).toBe(16);
    expect(new Set(media.asked).size).toBe(16);
    for (let round = 0; round < 60 && new Set(media.asked).size < 60; round++) {
        await expect.poll(() => media.held.length).toBeGreaterThan(0);
        await media.release();
    }
    await media.release();
    expect(new Set(media.asked).size).toBe(60);
    if (PRODUCTION) expect(media.most()).toBe(16);
    const want = cupPicture();
    for (const sample of samples) await expect.poll(() => canvasPixels(cell(page, sample.id).getByTestId('masks-canvas-instances'))).toEqual(want);
});

test('a cell that goes drops what it had waiting, and gives up what it asked for', async ({ page }) => {
    const samples = Array.from({ length: 61 }, (_, i) => ({ id: 200 + i, metadata: { instances: [{ maskPath: 'cup.png', label: 'cup', id: `m${i}` }] } }));
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    await expect.poll(() => media.held.length).toBe(16);
    const before = new Set(media.asked);
    await page.getByRole('button', { name: 'Next page' }).click();
    await expect(cell(page, 260)).toBeVisible();
    await expect.poll(() => media.asked.includes('260 m60')).toBe(true);
    await media.release();
    await expect.poll(() => canvasPixels(cell(page, 260).getByTestId('masks-canvas-instances'))).toEqual(
        Array.from({ length: W * H }, (_, p) => (CUP(p % W, Math.floor(p / W)) ? [...rgb(generateColor('cup')), 255] : [0, 0, 0, 0])).flat(),
    );
    // Nothing the first page's cells had waiting was asked for once they went.
    expect(asked(media.asked.filter(a => !before.has(a)))).toEqual(['260 m60']);
});

test('a cell masks lie on an image that is not square as the image does, at the size of its picture', async ({ page }) => {
    const wide = { 'wide.png': gray(80, 30, x => (x >= 60 ? 255 : 0)) };
    await mockVersion(page, [{ id: 7, width: 80, height: 30, metadata: { instances: [{ maskPath: 'wide.png', label: 'cup', id: 'a' }] } }], wide);
    await openVersion(page);
    const canvas = cell(page, 7).getByTestId('masks-canvas-instances');
    await expect.poll(async () => (await canvasPixels(canvas))[(10 * 80 + 70) * 4 + 3]).toBe(255);
    const [image, drawn] = await cell(page, 7).evaluate(node => {
        const img = node.querySelector('img') as HTMLImageElement;
        const c = node.querySelector('[data-testid="masks-canvas-instances"]') as HTMLCanvasElement;
        const box = (e: Element) => { const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].map(Math.round); };
        return [{ size: [img.naturalWidth, img.naturalHeight], box: box(img), fit: getComputedStyle(img).objectFit },
            { size: [c.width, c.height], box: box(c), fit: getComputedStyle(c).objectFit }];
    });
    expect(drawn).toEqual(image);
    expect(image.size).toEqual([80, 30]);
});

test('a box field mask is drawn in its box colour in the cell, under the box', async ({ page }) => {
    const boxes = [{ label: 'car', bbox: [5, 5, 10, 10], id: 'b1', maskPath: 'cup.png' }, { label: 'truck', bbox: [30, 5, 5, 5], id: 'b2' }];
    const media = await mockVersion(page, [{ id: 7, metadata: { boxes } }], FILES);
    await openVersion(page);
    const canvas = cell(page, 7).getByTestId('masks-canvas-boxes');
    await expect.poll(async () => (await canvasPixels(canvas)).slice((20 * W + 20) * 4, (20 * W + 20) * 4 + 4)).toEqual([...rgb(generateColor('car')), 255]);
    expect(asked(media.asked)).toEqual(['7 b1']);
    const below = await cell(page, 7).evaluate(node => {
        const c = node.querySelector('[data-testid="masks-canvas-boxes"]')!;
        const box = node.querySelector('svg rect')!;
        return Boolean(c.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING);
    });
    expect(below).toBe(true);
});

test('when the page cannot read packed pictures exactly, a cell draws its other masks and marks the packed one', async ({ page }) => {
    await page.addInitScript(() => {
        const decode = window.createImageBitmap.bind(window) as (blob: Blob) => Promise<ImageBitmap>;
        window.createImageBitmap = ((blob: Blob) => decode(blob)) as typeof window.createImageBitmap;
    });
    const list = [{ maskPath: 'cup.png', label: 'cup', id: 'a' }, { maskPath: 'p1.png', label: 'saucer', id: 'c', pixel_value: 2 }];
    const media = await mockVersion(page, [{ id: 7, metadata: { instances: list } }], FILES);
    await openVersion(page);
    const mark = cell(page, 7).getByTestId('cell-mask-missing');
    await expect(mark).toHaveAttribute('title', /cannot be read exactly in this browser/);
    await expect.poll(async () => (await canvasPixels(cell(page, 7).getByTestId('masks-canvas-instances')))[(20 * W + 20) * 4 + 3]).toBe(255);
    expect((await canvasPixels(cell(page, 7).getByTestId('masks-canvas-instances')))[(10 * W + 35) * 4 + 3]).toBe(0);
    expect(asked(media.asked)).toEqual(['7 a']);
});

test('a cell and the sample view put the same mask on top at every pixel', async ({ page }) => {
    // Masks of nearly one size that overlap, in pictures of two sizes, listed both ways round.
    const files = {
        'left.png': gray(W, H, (x, y) => (inRect(4, 4, 23, 23)(x, y) ? 255 : 0)),
        'right.png': gray(2 * W, 2 * H, (x, y) => (inRect(30, 10, 69, 49)(x, y) ? 255 : 0)),
        'part.png': gray(2 * W, 2 * H, (x, y) => (inRect(36, 16, 45, 25)(x, y) ? 255 : 0)),
    };
    const list = [
        { maskPath: 'right.png', label: 'cake', id: 'r' },
        { maskPath: 'left.png', label: 'plate', id: 'l' },
        { maskPath: 'part.png', label: 'cherry', id: 'p' },
    ];
    await mockVersion(page, [{ id: 7, metadata: { instances: list } }], files);
    await openVersion(page);
    const inCell = cell(page, 7).getByTestId('masks-canvas-instances');
    await expect.poll(async () => (await canvasPixels(inCell))[(10 * W + 20) * 4 + 3]).toBe(255);
    await expect.poll(async () => (await canvasPixels(inCell))[(10 * W + 10) * 4 + 3]).toBe(255);
    const cellPicture = await canvasPixels(inCell);
    await cell(page, 7).click();
    const viewCanvas = page.getByRole('dialog').getByTestId('masks-canvas-instances');
    await expect.poll(() => canvasPixels(viewCanvas)).toEqual(cellPicture);
});

test('a mirror cell of more than 150 files draws all of them, a refusal passed on asked for again after its wait', async ({ page }) => {
    // A mirror asks its primary for each file; the primary's media limits refuse beyond a burst, and the mirror passes a
    // refusal on as a 429 with its wait (docs/FOLLOWERS.md). Here the 151st to 158th files asked for are refused the first
    // time each (counted by first asks, so a retry never takes one of those places).
    const tiles = Array.from({ length: 160 }, (_, i) => ({ x0: (i % 16) * 20, y0: Math.floor(i / 16) * 20, x1: (i % 16) * 20 + 19, y1: Math.floor(i / 16) * 20 + 19 }));
    const files: Record<string, (route: import('@playwright/test').Route) => Promise<void>> = {};
    const seen = new Set<number>();
    const refused = new Set<number>();
    tiles.forEach((tile, i) => {
        const body = grayRect(320, 200, tile);
        files[`t${i}.png`] = async route => {
            const first = !seen.has(i);
            seen.add(i);
            if (first && seen.size > 150 && seen.size <= 158) {
                refused.add(i);
                await route.fulfill({ status: 429, headers: { 'Retry-After': '1' }, json: { detail: 'The primary is busy: ask again in 1 s' } });
            } else {
                await route.fulfill({ contentType: 'image/png', body });
            }
        };
    });
    const list = tiles.map((_, i) => ({ maskPath: `t${i}.png`, label: `thing ${i % 9}`, id: i }));
    await mockVersion(page, [{ id: 7, width: 320, height: 200, metadata: { instances: list } }], files);
    await openVersion(page);
    const canvas = cell(page, 7).getByTestId('masks-canvas-instances');
    const centres = tiles.map(t => (t.y0 + 10) * 320 + t.x0 + 10);
    await expect.poll(async () => {
        const data = await canvasPixels(canvas);
        return centres.filter(p => data[p * 4 + 3] !== 255).length;
    }, { timeout: 30_000 }).toBe(0);
    expect(refused.size).toBe(8);
    await expect(page.getByTestId('cell-mask-missing')).toHaveCount(0);
});

test('a cell marks a mask its element cannot draw, counted by kind, beside one whose file failed', async ({ page }) => {
    const list = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'saucer.png', label: 'noid' },  // no id: cannot be drawn, known from the list at once
        { maskPath: 'gone.png', label: 'gone', id: 'g' },
    ];
    await mockVersion(page, [{ id: 7, metadata: { instances: list } }], { 'cup.png': FILES['cup.png'], 'saucer.png': FILES['saucer.png'], 'gone.png': 500 });
    await openVersion(page);
    const mark = cell(page, 7).getByTestId('cell-mask-missing');
    await expect(cell(page, 7).getByTestId('masks-canvas-instances')).toHaveAttribute('data-masks', 'done');
    await expect(mark).toHaveCount(1);
    await expect(mark).toHaveAttribute('title', '2 masks not drawn: 1 could not be loaded, 1 cannot be drawn. Open the sample to see why.');
    expect((await canvasPixels(cell(page, 7).getByTestId('masks-canvas-instances')))[(20 * W + 20) * 4 + 3]).toBe(255);
});

test('an open sample goes first: the grid starts no further mask request until its masks are drawn', async ({ page }) => {
    const samples = Array.from({ length: 20 }, (_, i) => ({
        id: 100 + i,
        metadata: { instances: ['cup', 'coffee', 'saucer'].map((label, k) => ({ maskPath: `${label}.png`, label, id: `${i}-${k}` })) },
    }));
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    await expect.poll(() => media.held.length).toBe(16);
    // A sample whose cell has asked for nothing yet: what is asked for its masks now is the sample view's.
    const open = samples.map(sample => sample.id).reverse().find(id => !media.asked.some(a => a.startsWith(`${id} `)))!;
    const first = Number(media.asked[0].split(' ')[0]);
    await cell(page, open).click();
    await expect(page.getByRole('dialog')).toBeVisible();
    await expect.poll(() => new Set(media.asked.filter(a => a.startsWith(`${open} `))).size).toBe(3);
    const before = new Set(media.asked);
    // The grid's sixteen on their way finish and their cells draw; no further grid request starts meanwhile.
    const isOpenSample = (url: URL) => url.pathname === `/api/samples/${open}/media`;
    await media.release(url => !isOpenSample(url));
    // (Under the open dialog the grid is hidden from the accessibility tree: found by its label.)
    await expect(page.locator(`button[aria-label="Open saved sample ${first}"] [data-testid="masks-canvas-instances"]`)).toHaveAttribute('data-masks', 'done');
    expect(media.asked.filter(a => !before.has(a))).toEqual([]);
    // Its masks drawn, the grid goes on where it was.
    await media.release(isOpenSample);
    await expect.poll(() => canvasPixels(page.getByRole('dialog').getByTestId('masks-canvas-instances'))).toEqual(cupPicture());
    await expect.poll(() => media.asked.filter(a => !before.has(a)).length).toBeGreaterThan(0);
    const others = () => new Set(media.asked.filter(a => !a.startsWith(`${open} `))).size;
    for (let round = 0; round < 60 && others() < 57; round++) {
        await expect.poll(() => media.held.length).toBeGreaterThan(0);
        await media.release();
    }
    expect(others()).toBe(57);
});

test('a sample closed before its masks were answered lets the grid go on; one with no masks holds nothing', async ({ page }) => {
    const samples = Array.from({ length: 20 }, (_, i) => ({
        id: 100 + i,
        metadata: i === 0 ? { other: 'no mask here' }
            : { instances: ['cup', 'coffee', 'saucer'].map((label, k) => ({ maskPath: `${label}.png`, label, id: `${i}-${k}` })) },
    }));
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    await expect.poll(() => media.held.length).toBe(16);
    const open = samples.map(sample => sample.id).reverse().find(id => !media.asked.some(a => a.startsWith(`${id} `)))!;
    await cell(page, open).click();
    await expect.poll(() => new Set(media.asked.filter(a => a.startsWith(`${open} `))).size).toBe(3);
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    // Closed with its masks unanswered: the grid's next requests start as its sixteen finish.
    const before = new Set(media.asked);
    await media.release(url => url.pathname !== `/api/samples/${open}/media`);
    await expect.poll(() => media.asked.filter(a => !before.has(a)).length).toBeGreaterThan(0);
    // A sample with no mask to draw holds nothing.
    await cell(page, 100).click();
    await expect(page.getByRole('dialog')).toBeVisible();
    // Every other cell with masks (18 of them, 3 files each) is asked for.
    const others = () => new Set(media.asked.filter(a => !a.startsWith(`${open} `))).size;
    for (let round = 0; round < 60 && others() < 54; round++) {
        await expect.poll(() => media.held.length).toBeGreaterThan(0);
        await media.release();
    }
    expect(others()).toBe(54);
});

test('the open sample holds the grid by its eyes now: one field turned off and another on, the grid goes on without closing', async ({ page }) => {
    const samples: { id: number; metadata: Record<string, unknown> }[] = Array.from({ length: 20 }, (_, i) => ({
        id: 100 + i,
        metadata: { instances: ['cup', 'coffee', 'saucer'].map((label, k) => ({ maskPath: `${label}.png`, label, id: `${i}-${k}` })) },
    }));
    const open = 120;
    samples.push({
        id: open,
        metadata: {
            instances: [{ maskPath: 'cup.png', label: 'cup', id: 'i' }],
            other: [{ maskPath: 'saucer.png', label: 'saucer', id: 'o' }],
            boxes: [{ label: 'car', bbox: [5, 5, 10, 10], id: 'b', maskPath: 'coffee.png' }],
        },
    });
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    await expect.poll(() => media.held.length).toBe(16);
    expect(media.asked.some(a => a.startsWith(`${open} `))).toBe(false);
    await cell(page, open).click();
    const dialog = page.getByRole('dialog');
    const eye = (field: string) => dialog.getByRole('button', { name: `Toggle ${field} overlay`, exact: true });
    const drawnAt = (field: string, x: number, y: number) => async () => (await canvasPixels(dialog.getByTestId(`masks-canvas-${field}`)))[(y * W + x) * 4 + 3];
    const isOpen = (url: URL) => url.pathname === `/api/samples/${open}/media`;
    // Two fields load (the third turned off first).
    await eye('boxes').click();
    await expect(eye('boxes')).toHaveAttribute('aria-pressed', 'false');
    await expect.poll(() => ['i', 'o'].every(e => media.asked.includes(`${open} ${e}`))).toBe(true);
    await media.release(isOpen);
    await expect.poll(drawnAt('instances', 20, 20)).toBe(255);
    await expect.poll(drawnAt('other', 35, 10)).toBe(255);
    // One turned off, another on: the one turned on holds the grid until its masks are drawn.
    await eye('instances').click();
    await eye('boxes').click();
    await expect(eye('boxes')).toHaveAttribute('aria-pressed', 'true');
    await expect.poll(() => media.held.some(route => isOpen(new URL(route.request().url())))).toBe(true);
    await media.release(isOpen);
    await expect.poll(drawnAt('boxes', 10, 10)).toBe(255);
    // The grid goes on, the sample still open: its sixteen answered, further requests start.
    const before = new Set(media.asked);
    await media.release(url => !isOpen(url));
    await expect.poll(() => media.asked.filter(a => !before.has(a)).length).toBeGreaterThan(0);
    await expect(dialog).toBeVisible();
});

test('a grid worker that stops: the files it had count as failed and are marked, a new worker takes its place', async ({ page }) => {
    // The first worker started fails once it has given its first answer and has another file in hand (each file reaches
    // it when its request is answered, so none may be there yet at that answer): an error thrown out of the worker, as a
    // worker that dies sends. It answers nothing from then on.
    let workerScripts = 0;
    await page.route('**/_next/**', async route => {
        if (!route.request().url().includes('turbopack-worker') || workerScripts++ > 0) return route.fallback();
        const response = await route.fetch();
        const stop = `(() => {
            let stopped = false, files = 0, answered = 0;
            const post = self.postMessage.bind(self);
            const stopWithOneInHand = () => {
                if (stopped || answered === 0 || files === answered) return;
                stopped = true;
                setTimeout(() => { throw new Error('the worker stops'); });
            };
            self.postMessage = (message, transfer) => {
                if (stopped) return;
                post(message, transfer);
                if (message && message.type !== 'checked') { answered++; stopWithOneInHand(); }
            };
            self.addEventListener('message', event => {
                if (event.data && event.data.type === 'file') { files++; stopWithOneInHand(); }
            });
        })();\n`;
        return route.fulfill({ response, body: stop + await response.text() });
    });
    const made = await countWorkersMade(page);
    let created = 0;
    let closed = 0;
    page.on('worker', worker => { created++; worker.on('close', () => { closed++; }); });
    const samples = Array.from({ length: 12 }, (_, i) => ({
        id: 100 + i,
        metadata: { instances: ['cup', 'coffee', 'saucer'].map((label, k) => ({ maskPath: `${label}.png`, label, id: `${i}-${k}` })) },
    }));
    await mockVersion(page, samples, FILES);
    await openVersion(page);
    // Every cell ends: none is left loading, whatever its worker did.
    for (const sample of samples) {
        await expect(cell(page, sample.id).getByTestId('masks-canvas-instances')).toHaveAttribute('data-masks', 'done', { timeout: 20_000 });
    }
    const marks = page.getByTestId('cell-mask-missing');
    expect(await marks.count()).toBeGreaterThanOrEqual(1);
    for (const title of await marks.evaluateAll(nodes => nodes.map(node => node.getAttribute('title') ?? ''))) {
        expect(title).toMatch(/^\d+ masks? not drawn: \d+ could not be loaded\. Open the sample to see why\.$/);
    }
    // The cells with no mark are drawn whole, those that moved to the new worker included.
    const want = cupPicture();
    for (const sample of samples) {
        if (await cell(page, sample.id).getByTestId('cell-mask-missing').count() > 0) continue;
        await expect.poll(() => canvasPixels(cell(page, sample.id).getByTestId('masks-canvas-instances'))).toEqual(want);
    }
    // One worker stopped and one more was started: as many at work as before.
    const slots = await page.evaluate(() => Math.min(4, Math.max(2, Math.floor((navigator.hardwareConcurrency || 2) / 2))));
    await expect.poll(() => closed).toBe(1);
    expect(await made()).toBe(slots + 1);
    await expect.poll(() => created).toBe(slots + 1);
    expect(page.workers().length).toBe(slots);
});

/** Put `codeFor(n)` in front of the n-th grid worker script the page fetches (1, 2, ...), where it gives one. */
async function standInWorkers(page: import('@playwright/test').Page, codeFor: (n: number) => string | null) {
    let fetched = 0;
    await page.route('**/_next/**', async route => {
        if (!route.request().url().includes('turbopack-worker')) return route.fallback();
        const code = codeFor(++fetched);
        if (code === null) return route.fallback();
        const response = await route.fetch();
        return route.fulfill({ response, body: `${code}\n${await response.text()}` });
    });
}

/** A worker that fails, by an error thrown out of it, once it has posted its `paints`-th painted piece. */
function diesAfterPaints(paints: number): string {
    return `(() => {
        let painted = 0;
        const post = self.postMessage.bind(self);
        self.postMessage = (message, transfer) => {
            post(message, transfer);
            if (message && message.type === 'painted' && ++painted === ${paints}) setTimeout(() => { throw new Error('the worker stops'); });
        };
    })();`;
}

// A worker that answers its check of itself, and fails on the first file that reaches it, leaving it unanswered.
const DIES_ON_FIRST_FILE_AFTER_CHECK = `(() => {
    let handler = null, dying = false, checked = false, onChecked = null;
    const post = self.postMessage.bind(self);
    self.postMessage = (message, transfer) => {
        post(message, transfer);
        if (message && message.type === 'checked') { checked = true; if (onChecked) onChecked(); }
    };
    const die = () => setTimeout(() => { throw new Error('the worker stops'); });
    Object.defineProperty(self, 'onmessage', { configurable: true, get: () => handler, set: value => { handler = value; } });
    self.addEventListener('message', event => {
        if (dying) return;
        if (event.data && event.data.type === 'file') {
            dying = true;
            if (checked) die(); else onChecked = die;
            return;
        }
        if (handler) handler.call(self, event);
    });
})();`;

// A worker that answers nothing, and fails on the first message that carries a file: an error thrown in its message
// handler, before its check of itself has reported.
const DIES_UNANSWERED = `(() => {
    let handler = null, stopped = false;
    self.postMessage = () => undefined;
    Object.defineProperty(self, 'onmessage', { configurable: true, get: () => handler, set: value => { handler = value; } });
    self.addEventListener('message', event => {
        if (!stopped && event.data && event.data.type === 'file') { stopped = true; throw new Error('the worker stops'); }
        if (handler && !stopped) handler.call(self, event);
    });
})();`;

function workerCount(page: import('@playwright/test').Page) {
    return page.evaluate(() => Math.min(4, Math.max(2, Math.floor((navigator.hardwareConcurrency || 2) / 2))));
}

/**
 * Count the workers as the page makes them (called before the page opens); the function given back reads the count.
 * Playwright tells of a new worker in a message of its own, which can come after the lost one's 'close'. The page makes
 * a replacement in the same turn that ends the lost worker (`lose` in lib/mask-grid.ts), so the count read after that
 * 'close' is final for it: it shows a replacement that is missing, one made that should not be, and one too many.
 */
async function countWorkersMade(page: import('@playwright/test').Page): Promise<() => Promise<number>> {
    await page.addInitScript(() => {
        const counted = window as unknown as { workersMade: number };
        counted.workersMade = 0;
        window.Worker = class extends Worker {
            constructor(url: string | URL, options?: WorkerOptions) {
                super(url, options);
                counted.workersMade++;
            }
        };
    });
    return () => page.evaluate(() => (window as unknown as { workersMade: number }).workersMade);
}

/** 24 cells of three masks each, the requests held: answered as the test releases them. */
function heldCells(): Saved[] {
    return Array.from({ length: 24 }, (_, i) => ({
        id: 100 + i,
        metadata: { instances: ['cup', 'coffee', 'saucer'].map((label, k) => ({ maskPath: `${label}.png`, label, id: `${i}-${k}` })) },
    }));
}

/** Answer every held mask request, as the grid asks, until all 72 have been asked for and answered. */
async function releaseAll(media: Awaited<ReturnType<typeof mockVersion>>) {
    for (let round = 0; round < 60 && new Set(media.asked).size < 72; round++) {
        await expect.poll(() => media.held.length).toBeGreaterThan(0);
        await media.release();
    }
    await media.release();
}

/** The masks not drawn, summed over the cells' marks. */
async function notDrawn(page: import('@playwright/test').Page): Promise<number> {
    const titles = await page.getByTestId('cell-mask-missing').evaluateAll(nodes => nodes.map(node => node.getAttribute('title') ?? ''));
    for (const title of titles) expect(title).toMatch(/^\d+ masks? not drawn: \d+ could not be loaded\. Open the sample to see why\.$/);
    return titles.reduce((sum, title) => sum + Number(title.split(' ')[0]), 0);
}

test('a worker that fails on its first file, before its check has reported, is replaced: its cells move over, later files drawn', async ({ page }) => {
    const slots = await workerCount(page);
    await standInWorkers(page, n => (n === 1 ? DIES_UNANSWERED : null));
    let created = 0;
    let closed = 0;
    page.on('worker', worker => { created++; worker.on('close', () => { closed++; }); });
    const samples = heldCells();
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    // The first sixteen answered: the first worker takes a file and fails; a replacement starts in its place.
    await expect.poll(() => media.held.length).toBe(16);
    await media.release();
    await expect.poll(() => closed).toBe(1);
    await expect.poll(() => created).toBe(slots + 1);
    // Every later file is drawn, the lost worker's cells' too: only files it had in hand (of the first sixteen) failed.
    await releaseAll(media);
    for (const sample of samples) {
        await expect(cell(page, sample.id).getByTestId('masks-canvas-instances')).toHaveAttribute('data-masks', 'done', { timeout: 20_000 });
    }
    const failed = await notDrawn(page);
    expect(failed).toBeGreaterThanOrEqual(1);
    expect(failed).toBeLessThanOrEqual(16);
    const want = cupPicture();
    for (const sample of samples) {
        if (await cell(page, sample.id).getByTestId('cell-mask-missing').count() > 0) continue;
        await expect.poll(() => canvasPixels(cell(page, sample.id).getByTestId('masks-canvas-instances'))).toEqual(want);
    }
    expect(closed).toBe(1);
    expect(page.workers().length).toBe(slots);
});

test('a worker and its replacement both lost before answering anything: no third is started, their files fail marked', async ({ page }) => {
    const slots = await workerCount(page);
    // The first worker and the first replacement (the worker script fetched after the first ones) fail so, as a
    // worker whose script cannot run.
    await standInWorkers(page, n => (n === 1 || n === slots + 1 ? DIES_UNANSWERED : null));
    const made = await countWorkersMade(page);
    let created = 0;
    let closed = 0;
    page.on('worker', worker => { created++; worker.on('close', () => { closed++; }); });
    const samples = heldCells();
    const media = await mockVersion(page, samples, FILES, { hold: true });
    await openVersion(page);
    // All the files answered, in the grid's batches: the first worker fails on its first file and is replaced, and the
    // replacement fails on its first in turn (a later file of that place's cells: at most sixteen of its files can be
    // in the first batch, and the place has more). Only what does not hang on the moment is checked: the two lost,
    // and never a third started in their place (a third would be a worker script without the stand-in, and live).
    await expect.poll(() => media.held.length).toBe(16);
    await releaseAll(media);
    for (const sample of samples) {
        await expect(cell(page, sample.id).getByTestId('masks-canvas-instances')).toHaveAttribute('data-masks', 'done', { timeout: 20_000 });
    }
    await expect.poll(() => closed).toBe(2);
    expect(await made()).toBe(slots + 1);
    expect(created).toBe(slots + 1);
    expect(page.workers().length).toBe(slots - 1);
    // The place's cells' files failed as they came, marked; the other places' cells are drawn whole.
    expect(await notDrawn(page)).toBeGreaterThan(16);
    const want = cupPicture();
    for (const sample of samples) {
        if (await cell(page, sample.id).getByTestId('cell-mask-missing').count() > 0) continue;
        await expect.poll(() => canvasPixels(cell(page, sample.id).getByTestId('masks-canvas-instances'))).toEqual(want);
    }
});

test('after a lost worker the replay asks for a tie\'s share again: the cell matches the sample view at every pixel', async ({ page }) => {
    const slots = await workerCount(page);
    // The first worker fails once it has given the tie's share (its third painted piece: A, B, A's share).
    await standInWorkers(page, n => (n === 1 ? diesAfterPaints(3) : null));
    let created = 0;
    let closed = 0;
    page.on('worker', worker => { created++; worker.on('close', () => { closed++; }); });
    // Two masks of one count on the grid (a shift of 10 pixels is 64 grid columns) that overlap: a tie.
    // A third, apart, kept waiting: the cell is not finished when its worker is lost, so it moves to the replacement.
    const files = {
        'a.png': gray(W, H, (x, y) => (inRect(4, 4, 23, 23)(x, y) ? 255 : 0)),
        'b.png': gray(W, H, (x, y) => (inRect(14, 4, 33, 23)(x, y) ? 255 : 0)),
        'c.png': gray(W, H, (x, y) => (inRect(36, 26, 39, 29)(x, y) ? 255 : 0)),
    };
    const list = [
        { maskPath: 'a.png', label: 'plate', id: 'a' },
        { maskPath: 'b.png', label: 'cake', id: 'b' },
        { maskPath: 'c.png', label: 'cherry', id: 'c' },
    ];
    const media = await mockVersion(page, [{ id: 7, metadata: { instances: list } }], files, { hold: true });
    await openVersion(page);
    const canvas = cell(page, 7).getByTestId('masks-canvas-instances');
    const element = (id: string) => (url: URL) => url.searchParams.get('element') === id;
    const held = (id: string) => media.held.filter(route => element(id)(new URL(route.request().url()))).length;
    const onlyA = async () => (await canvasPixels(canvas))[(10 * W + 6) * 4 + 3];
    // A, then B: B ties with A, the worker asks for A's share (A read again), gives it, and is lost.
    await expect.poll(() => held('a')).toBe(1);
    await media.release(element('a'));
    await expect.poll(onlyA).toBe(255);
    await expect.poll(() => held('b')).toBe(1);
    await media.release(element('b'));
    await expect.poll(() => held('a')).toBe(1);
    await media.release(element('a'));
    await expect.poll(() => closed).toBe(1);
    await expect.poll(() => created).toBe(slots + 1);
    // The replay, A first again: the new worker needs A's share once more, and it is asked for.
    await expect.poll(() => held('a') + held('b')).toBe(2);
    await media.release(element('a'));
    await expect.poll(onlyA).toBe(255);
    await media.release(element('b'));
    await expect.poll(() => held('a')).toBe(1);
    await media.release(element('a'));
    await media.release(element('c'));
    await expect(canvas).toHaveAttribute('data-masks', 'done');
    const cellPicture = await canvasPixels(canvas);
    await cell(page, 7).click();
    const viewCanvas = page.getByRole('dialog').getByTestId('masks-canvas-instances');
    await expect(viewCanvas).toHaveCount(1);
    await expect.poll(async () => { await media.release(); return canvasPixels(viewCanvas); }).toEqual(cellPicture);
});

test('a replacement that fails on its first file read again, after its check, is not replaced: one more worker than places', async ({ page }) => {
    const slots = await workerCount(page);
    // The first worker fails after its first painted piece; its replacement reports its check and fails on its first
    // file (one of its replay). Another would fail alike: no third is started.
    await standInWorkers(page, n => (n === 1 ? diesAfterPaints(1) : n === slots + 1 ? DIES_ON_FIRST_FILE_AFTER_CHECK : null));
    const made = await countWorkersMade(page);
    let created = 0;
    let closed = 0;
    page.on('worker', worker => { created++; worker.on('close', () => { closed++; }); });
    const samples = heldCells();
    await mockVersion(page, samples, FILES);
    await openVersion(page);
    for (const sample of samples) {
        await expect(cell(page, sample.id).getByTestId('masks-canvas-instances')).toHaveAttribute('data-masks', 'done', { timeout: 20_000 });
    }
    await expect.poll(() => closed).toBe(2);
    expect(await made()).toBe(slots + 1);
    expect(created).toBe(slots + 1);
    expect(page.workers().length).toBe(slots - 1);
    // That place's cells: every mask not drawn is marked and shows nothing; the other cells are drawn whole.
    const want = cupPicture();
    for (const sample of samples) {
        const pixels = await canvasPixels(cell(page, sample.id).getByTestId('masks-canvas-instances'));
        if (await cell(page, sample.id).getByTestId('cell-mask-missing').count() > 0) {
            await expect(cell(page, sample.id).getByTestId('cell-mask-missing'))
                .toHaveAttribute('title', '3 masks not drawn: 3 could not be loaded. Open the sample to see why.');
            expect(pixels.filter((v, i) => i % 4 === 3 && v !== 0).length).toBe(0);
        } else {
            expect(pixels).toEqual(want);
        }
    }
});

test('a lost worker\'s picture is cleared for its replacement: a file failing on being read again is not drawn, and marked', async ({ page }) => {
    // Three masks apart in each cell. The first worker fails after its first painted piece; every file asked for a
    // second time (the replay's reading again) fails.
    await standInWorkers(page, n => (n === 1 ? diesAfterPaints(1) : null));
    const regions = [inRect(0, 0, 9, 29), inRect(15, 0, 24, 29), inRect(30, 0, 39, 29)];
    const labels = ['left', 'middle', 'right'];
    const asks = new Map<string, number>();
    const answers: Record<string, (route: import('@playwright/test').Route, url: URL) => Promise<void>> = {};
    regions.forEach((region, k) => {
        const body = gray(W, H, (x, y) => (region(x, y) ? 255 : 0));
        answers[`r${k}.png`] = async (route, url) => {
            const key = `${url.pathname} ${url.searchParams.get('element')}`;
            const n = (asks.get(key) ?? 0) + 1;
            asks.set(key, n);
            if (n > 1) await route.fulfill({ status: 500, body: '' });
            else await route.fulfill({ contentType: 'image/png', body });
        };
    });
    const samples = Array.from({ length: 12 }, (_, i) => ({
        id: 100 + i,
        metadata: { instances: labels.map((label, k) => ({ maskPath: `r${k}.png`, label, id: `${i}-${k}` })) },
    }));
    await mockVersion(page, samples, answers);
    await openVersion(page);
    for (const sample of samples) {
        await expect(cell(page, sample.id).getByTestId('masks-canvas-instances')).toHaveAttribute('data-masks', 'done', { timeout: 20_000 });
    }
    // A file was read again (the replay), and failed.
    expect([...asks.values()].some(n => n > 1)).toBe(true);
    let marked = 0;
    for (const sample of samples) {
        const pixels = await canvasPixels(cell(page, sample.id).getByTestId('masks-canvas-instances'));
        // Each region is its mask's colour all over, or empty all over: drawn, or not drawn.
        let drawn = 0;
        regions.forEach((region, k) => {
            const colour = [...rgb(generateColor(labels[k])), 255];
            const inside = Array.from({ length: W * H }, (_, p) => p).filter(p => region(p % W, Math.floor(p / W)));
            const full = inside.every(p => colour.every((v, c) => pixels[p * 4 + c] === v));
            const empty = inside.every(p => pixels[p * 4 + 3] === 0);
            expect(full || empty).toBe(true);
            if (full) drawn++;
        });
        const mark = cell(page, sample.id).getByTestId('cell-mask-missing');
        const missing = await mark.count() > 0 ? Number((await mark.getAttribute('title'))!.split(' ')[0]) : 0;
        if (missing > 0) {
            marked++;
            await expect(mark).toHaveAttribute('title', new RegExp(`^${missing} masks? not drawn: ${missing} could not be loaded\\.`));
        }
        // What is marked is not drawn, and what is not marked is drawn: never both.
        expect(drawn + missing).toBe(3);
    }
    expect(marked).toBeGreaterThan(0);
});

test('a replay whose reading again is refused still ends: that replacement, lost later on a new file, is replaced', async ({ page }) => {
    const slots = await workerCount(page);
    // The first worker fails after its first painted piece; its replacement reports its check and fails on the first
    // file that reaches it: a new file, as its one replay file is refused on the way and never reaches it.
    await standInWorkers(page, n => (n === 1 ? diesAfterPaints(1) : n === slots + 1 ? DIES_ON_FIRST_FILE_AFTER_CHECK : null));
    const made = await countWorkersMade(page);
    let created = 0;
    let closed = 0;
    page.on('worker', worker => { created++; worker.on('close', () => { closed++; }); });
    // Each file answered the first time it is asked for; asked for again, refused.
    const asks = new Map<string, number>();
    const files = Object.fromEntries(Object.entries(FILES).map(([name, body]) => [name, async (route: import('@playwright/test').Route, url: URL) => {
        const key = `${url.pathname} ${url.searchParams.get('element')}`;
        const n = (asks.get(key) ?? 0) + 1;
        asks.set(key, n);
        if (n > 1) await route.fulfill({ status: 500, body: '' });
        else await route.fulfill({ contentType: 'image/png', body });
    }]));
    // Four cells, twelve files: fewer than the sixteen places, so the cell's reading again goes out while the rest wait.
    const samples = heldCells().slice(0, 4);
    const media = await mockVersion(page, samples, files, { hold: true });
    await openVersion(page);
    await expect.poll(() => media.held.length).toBe(12);
    // The first file only (the first cell's, on the first worker): painted, then the worker is lost; its replacement
    // starts, and that cell reads the file again.
    const first = new URL(media.held[0].request().url());
    const same = (url: URL) => url.pathname === first.pathname && url.searchParams.get('element') === first.searchParams.get('element');
    await media.release(same);
    await expect.poll(() => closed).toBe(1);
    await expect.poll(() => created).toBe(slots + 1);
    // The reading again is refused: that replay file fails on the way, and the replay is over.
    await expect.poll(() => media.held.filter(route => same(new URL(route.request().url()))).length).toBe(1);
    await media.release(same);
    await expect(cell(page, Number(first.pathname.split('/')[3])).getByTestId('cell-mask-missing'))
        .toHaveAttribute('title', /^1 mask not drawn: 1 could not be loaded\./);
    // Then the new files: the replacement is lost on the first that reaches it, and, its replay over, one more worker
    // takes the place.
    const done = () => page.locator('button [data-testid="masks-canvas-instances"][data-masks="done"]').count();
    await expect.poll(async () => { await media.release(); return done(); }, { timeout: 20_000 }).toBe(samples.length);
    await expect.poll(() => closed).toBe(2);
    expect(await made()).toBe(slots + 2);
    await expect.poll(() => created).toBe(slots + 2);
    expect(page.workers().length).toBe(slots);
});
