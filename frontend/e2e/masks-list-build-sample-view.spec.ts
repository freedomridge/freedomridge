import { test, expect, type Page, type Locator } from '@playwright/test';
import { generateColor } from '../lib/annotation-utils';
import { asked, gray, gridMasksRead, inRect, png } from './masks-list-build-png';

// A field that holds a list of instance masks, in the sample view (contract g13, section 4), the builder's own tests.
// Mocked API on the snapshot browser, as mask-overlay.spec.ts: a version's sample opens with every overlay on, and its
// masks are asked for with the version's id.

const W = 40;
const H = 30;
const IMAGE = png({ width: W, height: H, colorType: 2, samples: () => [90, 90, 90] });

type Element = Record<string, unknown>;
interface Saved { id: number; metadata: Record<string, unknown> }

// Masks drawn fully opaque, so their colours read back exactly; the first test keeps a single mask's default opacity.
const OPAQUE = { opacity: 1 };

function snapshot(colorScheme: Record<string, unknown>, overlay: Record<string, unknown> | null) {
    return {
        id: 41,
        name: 'masks',
        sample_count: 1,
        include_metadata: true,
        snapshot_format: 3,
        created_at: '2026-12-03T12:00:00Z',
        dataset_snapshot: {
            name: 'Masks',
            media_fields: ['filepath'],
            grid_media_field: 'filepath',
            modal_media_field: 'filepath',
            segmentation_config: { color_scheme: { fields: colorScheme } },
            fields: ['instances', 'boxes'].map(name => ({ field_name: name, field_type: 'list', overlay_config: overlay })),
        },
    };
}

/** The version's samples and the mask files by path (a number: that status instead). Every media request is kept. */
async function mock(
    page: Page,
    samples: Saved[],
    files: Record<string, Buffer | number>,
    colorScheme = {},
    overlay: Record<string, unknown> | null = OPAQUE,
) {
    const requests: string[] = [];
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        const media = url.pathname.match(/^\/api\/samples\/(\d+)\/media$/);
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({ json: snapshot(colorScheme, overlay) });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            await route.fulfill({
                json: { items: samples.map(s => ({ ...s, version_id: 41, filepath: `${s.id}.png`, media_type: 'image', tags: [] })), total: samples.length },
            });
        } else if (media) {
            requests.push(`${url.pathname}${url.search}`);
            const field = url.searchParams.get('field');
            if (!field) {
                await route.fulfill({ contentType: 'image/png', body: IMAGE });
                return;
            }
            const sample = samples.find(s => String(s.id) === media[1]);
            const list = (sample?.metadata[field.replace(/\.maskPath$/, '')] ?? []) as Element[];
            const named = list.filter(e => e && typeof e === 'object' && String(e.id) === url.searchParams.get('element'));
            const file = named.length === 1 ? files[String(named[0].maskPath)] : undefined;
            if (file === undefined || typeof file === 'number') {
                await route.fulfill({ status: typeof file === 'number' ? file : 404, json: { detail: `Sample ${media[1]} has no value for field '${field}'` } });
            } else {
                await route.fulfill({ contentType: 'image/png', body: file });
            }
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
    return requests;
}

/** The sample view of a saved sample, opened once the grid's cells holding masks (`cells`) have read theirs; the
 * requests they made are left out of `requests`. */
async function open(page: Page, id: number, requests?: string[], cells = 1) {
    await page.goto('/datasets/1/versions/41');
    await gridMasksRead(page, cells);
    requests?.splice(0);
    await page.getByRole('button', { name: `Open saved sample ${id}` }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    return dialog;
}

async function pixels(canvas: Locator): Promise<number[]> {
    return canvas.evaluate((c: HTMLCanvasElement) => Array.from(c.getContext('2d')!.getImageData(0, 0, c.width, c.height).data));
}

/** Colours equal within what a canvas keeps of a partly transparent colour. */
function near(actual: number[], wanted: number[]): boolean {
    return actual.length === wanted.length && actual.every((v, i) => Math.abs(v - wanted[i]) <= 2);
}

function rgb(hex: string): number[] {
    return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
}

/** The colour at an image pixel of the canvas, with its alpha. */
async function at(canvas: Locator, x: number, y: number): Promise<number[]> {
    return canvas.evaluate((c: HTMLCanvasElement, [px, py]) => Array.from(c.getContext('2d')!.getImageData(px, py, 1, 1).data), [x, y]);
}

/** Where on the screen an image pixel's centre is (the canvas is the image's natural size, shown contained). */
async function screenPoint(canvas: Locator, x: number, y: number) {
    const box = (await canvas.boundingBox())!;
    const scale = Math.min(box.width / W, box.height / H);
    return { x: box.x + (box.width - W * scale) / 2 + (x + 0.5) * scale, y: box.y + (box.height - H * scale) / 2 + (y + 0.5) * scale };
}

const CUP = inRect(0, 0, 29, 29);  // the whole
const COFFEE = inRect(5, 5, 14, 14);  // its part
const SAUCER = inRect(32, 0, 39, 29);  // apart
const FILES = {
    'cup.png': gray(W, H, (x, y) => (CUP(x, y) ? 255 : 0)),
    // A mask need not be the image's size: stretched onto it, as a single mask is.
    'coffee.png': gray(W / 2, H / 2, (x, y) => (COFFEE(2 * x, 2 * y) ? 1 : 0)),
    'saucer.png': gray(W, H, (x, y) => (SAUCER(x, y) ? 7 : 0)),
};

test('a masks list is drawn in one canvas, the smaller over the larger, coloured by label, hovered and hidden', async ({ page }) => {
    const cupFirst = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'coffee.png', label: 'coffee', id: 2, confidence: 0.8 },
        { maskPath: 'saucer.png', label: 'saucer', id: 'c' },
    ];
    const requests = await mock(page, [{ id: 7, metadata: { instances: cupFirst } }], FILES, {
        instances: { valueColors: { cup: '#ff00ff' } },
    }, null);
    const dialog = await open(page, 7, requests);
    const canvas = dialog.getByTestId('masks-canvas-instances');
    await expect(canvas).toHaveCount(1);
    expect(await canvas.evaluate((c: HTMLCanvasElement) => [c.width, c.height, getComputedStyle(c).pointerEvents])).toEqual([W, H, 'none']);
    // A single mask's opacity, the field having none of its own (a canvas keeps such a colour within 1 or 2).
    const alpha = Math.round(0.6 * 255);
    const coffee = [...rgb(generateColor('coffee')), alpha];
    const cup = [...rgb('#ff00ff'), alpha];  // the label's colour setting
    // The page paints file by file, as each arrives. The coffee is looked for last: the cup is in by then, so what shows
    // where both lie is final.
    await expect.poll(async () => near(await at(canvas, 20, 20), cup)).toBe(true);
    await expect.poll(async () => near(await at(canvas, 35, 10), [...rgb(generateColor('saucer')), alpha])).toBe(true);
    await expect.poll(async () => near(await at(canvas, 10, 10), coffee)).toBe(true);
    expect((await at(canvas, 31, 10))[3]).toBe(0);
    // Each file once, named by its element's id, with the version's id.
    expect(asked(requests.filter(r => r.includes('maskPath')))).toEqual([
        '/api/samples/7/media?version_id=41&field=instances.maskPath&element=2',
        '/api/samples/7/media?version_id=41&field=instances.maskPath&element=a',
        '/api/samples/7/media?version_id=41&field=instances.maskPath&element=c',
    ]);
    await expect(dialog.getByRole('button', { name: 'Toggle instances overlay' })).toHaveCount(1);
    await expect(dialog.getByTestId('mask-mark')).toHaveCount(0);

    // Hover names the mask on top there, with its confidence as a box shows it; nothing where no mask is.
    const tooltip = page.getByTestId('annotation-tooltip');
    let point = await screenPoint(canvas, 10, 10);
    await page.mouse.move(point.x, point.y);
    await expect(tooltip).toHaveText('coffee 80%');
    point = await screenPoint(canvas, 20, 25);
    await page.mouse.move(point.x, point.y);
    await expect(tooltip).toHaveText('cup');
    point = await screenPoint(canvas, 31, 10);
    await page.mouse.move(point.x, point.y);
    await expect(tooltip).toHaveCount(0);

    // Hiding the part shows its whole there; only the masks whose boxes meet its own are read again (here the cup).
    const before = requests.length;
    await dialog.getByRole('button', { name: 'Hide coffee 2' }).click();
    await expect.poll(async () => near(await at(canvas, 10, 10), cup)).toBe(true);
    expect(requests.slice(before)).toEqual(['/api/samples/7/media?version_id=41&field=instances.maskPath&element=a']);
    point = await screenPoint(canvas, 10, 10);
    await page.mouse.move(point.x, point.y);
    await expect(tooltip).toHaveText('cup');
    await dialog.getByRole('button', { name: 'Show coffee 2' }).click();
    await expect.poll(async () => near(await at(canvas, 10, 10), coffee)).toBe(true);
});

test('the same masks listed in another order, or packed into shared pictures, draw the same picture', async ({ page }) => {
    const cupFirst = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'coffee.png', label: 'coffee', id: 'b' },
        { maskPath: 'saucer.png', label: 'saucer', id: 'c' },
    ];
    // Masks that overlap go to different pictures: the cup and the saucer share one, the coffee has its own.
    const packed = [
        { maskPath: 'p1.png', label: 'cup', id: 'a', pixel_value: 1 },
        { maskPath: 'p2.png', label: 'coffee', id: 'b', pixel_value: 1 },
        { maskPath: 'p1.png', label: 'saucer', id: 'c', pixel_value: 2 },
    ];
    const requests = await mock(
        page,
        [
            { id: 7, metadata: { instances: cupFirst } },
            { id: 8, metadata: { instances: [...cupFirst].reverse() } },
            { id: 9, metadata: { instances: packed } },
        ],
        {
            ...FILES,
            'coffee.png': gray(W, H, (x, y) => (COFFEE(x, y) ? 1 : 0)),  // at the image's size: each pixel as listed
            'p1.png': gray(W, H, (x, y) => (CUP(x, y) ? 1 : SAUCER(x, y) ? 2 : 0)),
            'p2.png': gray(W, H, (x, y) => (COFFEE(x, y) ? 1 : 0)),
        },
    );
    // The picture each must draw: the coffee on its cup, the saucer apart.
    const want: number[] = [];
    for (let y = 0; y < H; y++) {
        for (let x = 0; x < W; x++) {
            const label = COFFEE(x, y) ? 'coffee' : CUP(x, y) ? 'cup' : SAUCER(x, y) ? 'saucer' : null;
            want.push(...(label ? [...rgb(generateColor(label)), 255] : [0, 0, 0, 0]));
        }
    }
    for (const id of [7, 8, 9]) {
        const dialog = await open(page, id, id === 7 ? undefined : requests, 3);
        await expect.poll(() => pixels(dialog.getByTestId('masks-canvas-instances'))).toEqual(want);
    }
    // The shared picture is asked for once, under the first element that names it.
    expect(asked(requests.filter(r => r.startsWith('/api/samples/9/') && r.includes('maskPath')))).toEqual([
        '/api/samples/9/media?version_id=41&field=instances.maskPath&element=a',
        '/api/samples/9/media?version_id=41&field=instances.maskPath&element=b',
    ]);
});

test('a mask that cannot be drawn or whose file failed is marked, and the others are drawn', async ({ page }) => {
    const list = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'saucer.png', label: 'noid' },
        { maskPath: 'saucer.png', label: 'twin', id: 't' },
        { maskPath: 'saucer.png', label: 'twin', id: 't' },
        { maskPath: 'p1.png', label: 'text', id: 'p', pixel_value: '3' },
        { maskPath: 'gone.png', label: 'gone', id: 'g' },
        { maskPath: 'big.png', label: 'big', id: 2 ** 53 + 2 },
    ];
    await mock(page, [{ id: 7, metadata: { instances: list } }], { ...FILES, 'gone.png': 500 });
    const dialog = await open(page, 7);
    const canvas = dialog.getByTestId('masks-canvas-instances');
    await expect.poll(() => at(canvas, 20, 20)).toEqual([...rgb(generateColor('cup')), 255]);
    expect((await at(canvas, 35, 10))[3]).toBe(0);  // the saucer's file is named only by masks that can't be drawn
    const mark = (index: number) => dialog.getByTestId(`list-element-instances-${index}`).getByTestId('mask-mark');
    await expect(mark(0)).toHaveCount(0);
    await expect(mark(1)).toContainText('no id');
    await expect(mark(2)).toContainText('an id another element');
    await expect(mark(3)).toContainText('an id another element');
    await expect(mark(4)).toContainText('pixel_value');
    await expect(mark(5)).toContainText('could not be loaded');
    await expect(mark(6)).toContainText('cannot hold exactly');
});

test('when the page cannot read packed pictures exactly, packed masks are marked and the others drawn', async ({ page }) => {
    // A browser that converts colours: the self-check's tagged picture then reads shifted.
    await page.addInitScript(() => {
        const decode = window.createImageBitmap.bind(window) as (blob: Blob) => Promise<ImageBitmap>;
        window.createImageBitmap = ((blob: Blob) => decode(blob)) as typeof window.createImageBitmap;
    });
    const list = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'p1.png', label: 'saucer', id: 'c', pixel_value: 2 },
    ];
    const requests = await mock(page, [{ id: 7, metadata: { instances: list } }], {
        ...FILES,
        'p1.png': gray(W, H, (x, y) => (SAUCER(x, y) ? 2 : 0)),
    });
    const dialog = await open(page, 7, requests);
    const canvas = dialog.getByTestId('masks-canvas-instances');
    await expect.poll(() => at(canvas, 20, 20)).toEqual([...rgb(generateColor('cup')), 255]);
    await expect(dialog.getByTestId('list-element-instances-1').getByTestId('mask-mark'))
        .toContainText('cannot be read exactly in this browser');
    await expect(dialog.getByTestId('list-element-instances-0').getByTestId('mask-mark')).toHaveCount(0);
    expect((await at(canvas, 35, 10))[3]).toBe(0);
    expect(requests.some(r => r.includes('element=c'))).toBe(false);  // a mask that is not drawn is not asked for
});

test('a box with a mask: the mask in the box colour under the box, which is hovered and selected as before', async ({ page }) => {
    const boxes = [
        { label: 'car', bbox: [5, 5, 10, 10], id: 'b1', maskPath: 'cup.png', confidence: 0.9 },
        { label: 'truck', bbox: [30, 5, 5, 5], id: 'b2' },
    ];
    await mock(page, [{ id: 7, metadata: { boxes } }], FILES);
    const dialog = await open(page, 7);
    const canvas = dialog.getByTestId('masks-canvas-boxes');
    await expect.poll(() => at(canvas, 20, 20)).toEqual([...rgb(generateColor('car')), 255]);
    expect((await at(canvas, 35, 10))[3]).toBe(0);
    // The canvas lies under the boxes' drawing, and a click on the box where its mask lies selects it.
    const order = await dialog.evaluate(root => {
        const c = root.querySelector('[data-testid="masks-canvas-boxes"]')!;
        const box = root.querySelector('svg rect.cursor-pointer')!;
        return Boolean(c.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING);
    });
    expect(order).toBe(true);
    const point = await screenPoint(canvas, 10, 10);
    await page.mouse.click(point.x, point.y);
    await expect(dialog.getByTestId('list-element-boxes-0')).toHaveClass(/bg-blue-900/);
    await expect(page.getByTestId('annotation-tooltip')).toHaveCount(0);  // a box's own mask is not hovered apart
    // Hide labels hides the box and leaves its mask.
    await dialog.getByRole('button', { name: /Hide Labels/ }).click();
    await expect(dialog.locator('svg rect.cursor-pointer')).toHaveCount(0);
    expect(await at(canvas, 20, 20)).toEqual([...rgb(generateColor('car')), 255]);
    // Its dot hides the box and its mask together.
    await dialog.getByRole('button', { name: 'Hide car 1' }).click();
    await expect.poll(async () => (await at(canvas, 20, 20))[3]).toBe(0);
});

test('a primary from before this release answers 404: the image shows, without masks, each marked', async ({ page }) => {
    const list = [
        { maskPath: 'cup.png', label: 'cup', id: 'a' },
        { maskPath: 'saucer.png', label: 'saucer', id: 'c' },
    ];
    await mock(page, [{ id: 7, metadata: { instances: list } }], { 'cup.png': 404, 'saucer.png': 404 });
    const dialog = await open(page, 7);
    await expect(dialog.getByRole('img', { name: 'Sample' })).toBeVisible();
    await expect(dialog.getByTestId('media-unavailable')).toHaveCount(0);
    for (const index of [0, 1]) {
        await expect(dialog.getByTestId(`list-element-instances-${index}`).getByTestId('mask-mark')).toContainText('could not be loaded');
    }
    const canvas = dialog.getByTestId('masks-canvas-instances');
    expect((await pixels(canvas)).some(v => v !== 0)).toBe(false);
});

test('a refused mask file is asked for again after its Retry-After and drawn', async ({ page }) => {
    const list = [{ maskPath: 'cup.png', label: 'cup', id: 'a' }];
    let refusals = 0;
    await mock(page, [{ id: 7, metadata: { instances: list } }], FILES);
    // Routed after the mock, so it is asked first; it passes the third request on to the mock.
    await page.route('**/api/samples/7/media?*element=a*', async route => {
        if (refusals++ < 2) await route.fulfill({ status: 429, headers: { 'Retry-After': '0' }, body: '' });
        else await route.fallback();
    });
    // The grid's cell asks first, refused twice too; the sample view's own asking is counted from when it opens.
    await page.goto('/datasets/1/versions/41');
    await gridMasksRead(page, 1);
    expect(refusals).toBe(3);
    refusals = 0;
    await page.getByRole('button', { name: 'Open saved sample 7' }).click();
    const dialog = page.getByRole('dialog');
    const canvas = dialog.getByTestId('masks-canvas-instances');
    await expect.poll(() => at(canvas, 20, 20)).toEqual([...rgb(generateColor('cup')), 255]);
    expect(refusals).toBe(3);
    await expect(dialog.getByTestId('mask-mark')).toHaveCount(0);
});
