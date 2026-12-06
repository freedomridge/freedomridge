import { test, expect, type Page, type Locator } from '@playwright/test';
import { generateColor } from '../lib/annotation-utils';
import { asked, gray, gridMasksRead, inRect, png } from './masks-list-build-png';

// How the page reads a mask picture's numbers (contract g13, rules 1.3, 4.3 and 9.10), the builder's own tests: each
// kind of picture, for a mask that is a file of its own and for packed masks (pixel_value), on the snapshot browser
// with a mocked API, as mask-overlay.spec.ts.

const W = 40;
const H = 30;
const IMAGE = png({ width: W, height: H, colorType: 2, samples: () => [90, 90, 90] });

interface Saved { id: number; metadata: Record<string, unknown> }

async function mock(page: Page, samples: Saved[], files: Record<string, Buffer>) {
    const requests: string[] = [];
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        const media = url.pathname.match(/^\/api\/samples\/(\d+)\/media$/);
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({
                json: {
                    id: 41, name: 'masks', sample_count: samples.length, include_metadata: true, snapshot_format: 3,
                    created_at: '2026-12-03T12:00:00Z',
                    dataset_snapshot: {
                        name: 'Masks', media_fields: ['filepath'], grid_media_field: 'filepath', modal_media_field: 'filepath',
                        segmentation_config: {},
                        fields: [{ field_name: 'instances', field_type: 'list', overlay_config: { opacity: 1 } }],
                    },
                },
            });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            await route.fulfill({
                json: { items: samples.map(s => ({ ...s, version_id: 41, filepath: `${s.id}.png`, media_type: 'image', tags: [] })), total: samples.length },
            });
        } else if (media) {
            requests.push(`${url.pathname}${url.search}`);
            if (!url.searchParams.get('field')) {
                await route.fulfill({ contentType: 'image/png', body: IMAGE });
                return;
            }
            const sample = samples.find(s => String(s.id) === media[1]);
            const list = (sample?.metadata.instances ?? []) as Record<string, unknown>[];
            const element = list.find(e => String(e.id) === url.searchParams.get('element'));
            await route.fulfill({ contentType: 'image/png', body: files[String(element?.maskPath)] });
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

const rgb = (hex: string) => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));

async function pixels(canvas: Locator): Promise<number[]> {
    return canvas.evaluate((c: HTMLCanvasElement) => Array.from(c.getContext('2d')!.getImageData(0, 0, c.width, c.height).data));
}

/** The picture a canvas must hold: each pixel the colour of the label `labelAt` names there, or nothing. */
function picture(labelAt: (x: number, y: number) => string | null): number[] {
    const want: number[] = [];
    for (let y = 0; y < H; y++) {
        for (let x = 0; x < W; x++) {
            const label = labelAt(x, y);
            want.push(...(label ? [...rgb(generateColor(label)), 255] : [0, 0, 0, 0]));
        }
    }
    return want;
}

/** Four bands of 10 columns, each a stored value; packed masks for the numbers 1, 2 and 3. */
const band = (x: number) => Math.floor(x / 10);
const PACKED = [
    { maskPath: 'p.png', label: 'one', id: 'one', pixel_value: 1 },
    { maskPath: 'p.png', label: 'two', id: 'two', pixel_value: 2 },
    { maskPath: 'p.png', label: 'three', id: 'three', pixel_value: 3 },
];
const NUMBERS = ['one', 'two', 'three'];

// Each picture, what it stores in the four bands, and the number the page must read in each (rule 1.3).
const CASES: { name: string; file: Buffer; read: (number | null)[] }[] = [
    { name: '8-bit gray', file: gray(W, H, x => [1, 2, 3, 0][band(x)]), read: [1, 2, 3, null] },
    { name: 'gray with a gamma and chromaticities', file: gray(W, H, x => [1, 2, 3, 0][band(x)], true), read: [1, 2, 3, null] },
    {
        name: 'RGB with a gamma and chromaticities',
        file: png({ width: W, height: H, colorType: 2, samples: x => [[1, 2, 3, 0][band(x)], 0, 0], tagged: true }),
        read: [1, 2, 3, null],
    },
    // 1 bit: its 1 reads as 255, so no packed number is found.
    { name: '1-bit gray', file: png({ width: W, height: H, colorType: 0, bitDepth: 1, samples: x => [[1, 0, 1, 0][band(x)]] }), read: [null, null, null, null] },
    // A palette picture: the red of each index's colour, never the index.
    {
        name: 'palette',
        file: png({
            width: W, height: H, colorType: 3, samples: x => [[1, 3, 2, 0][band(x)]],
            palette: [[0, 0, 0], [128, 0, 0], [0, 128, 0], [1, 0, 0]],
        }),
        read: [null, 1, null, null],
    },
    // 16 bits: the top byte.
    { name: '16-bit gray', file: png({ width: W, height: H, colorType: 0, bitDepth: 16, samples: x => [[1, 256, 512, 768][band(x)]] }), read: [null, 1, 2, 3] },
    // RGBA: a fully transparent pixel has no number.
    {
        name: 'RGBA',
        file: png({ width: W, height: H, colorType: 6, samples: x => [[[1, 0, 0, 255], [2, 0, 0, 0], [3, 0, 0, 255], [0, 0, 0, 255]][band(x)]].flat() }),
        read: [1, null, 3, null],
    },
];

for (const [i, { name, file, read }] of CASES.entries()) {
    test(`packed masks on a ${name} picture are the pixels of their numbers as the file holds them`, async ({ page }) => {
        await mock(page, [{ id: 10 + i, metadata: { instances: PACKED } }], { 'p.png': file });
        const dialog = await open(page, 10 + i);
        const want = picture(x => (read[band(x)] === null ? null : NUMBERS[(read[band(x)] as number) - 1]));
        await expect.poll(() => pixels(dialog.getByTestId('masks-canvas-instances'))).toEqual(want);
    });
}

test('a mask that is a file of its own is every pixel not transparent with any channel not zero', async ({ page }) => {
    const rgbFile = png({ width: W, height: H, colorType: 2, samples: x => [[0, 5, 0], [0, 0, 0], [3, 0, 0], [0, 0, 9]][band(x)] });
    const oneBit = png({ width: W, height: H, colorType: 0, bitDepth: 1, samples: x => [[1, 0, 1, 0][band(x)]] });
    // A packed picture named by an element without pixel_value: all its pixels that are not zero.
    const packed = gray(W, H, x => [1, 2, 0, 3][band(x)]);
    await mock(
        page,
        [
            { id: 20, metadata: { instances: [{ maskPath: 'rgb.png', label: 'own', id: 1 }] } },
            { id: 21, metadata: { instances: [{ maskPath: 'bit.png', label: 'own', id: 1 }] } },
            { id: 22, metadata: { instances: [{ maskPath: 'packed.png', label: 'own', id: 1 }] } },
        ],
        { 'rgb.png': rgbFile, 'bit.png': oneBit, 'packed.png': packed },
    );
    for (const [id, inside] of [[20, [0, 2, 3]], [21, [0, 2]], [22, [0, 1, 3]]] as const) {
        const dialog = await open(page, id, undefined, 3);
        const want = picture(x => ((inside as readonly number[]).includes(band(x)) ? 'own' : null));
        await expect.poll(() => pixels(dialog.getByTestId('masks-canvas-instances'))).toEqual(want);
    }
});

test('two elements naming one file and one number: the later on top, the other shown once it is hidden', async ({ page }) => {
    const twins = [
        { maskPath: 'p.png', label: 'first', id: 'f', pixel_value: 1 },
        { maskPath: 'p.png', label: 'second', id: 's', pixel_value: 1 },
    ];
    const requests = await mock(page, [{ id: 30, metadata: { instances: twins } }], { 'p.png': gray(W, H, x => (x < 20 ? 1 : 0)) });
    const dialog = await open(page, 30, requests);
    const canvas = dialog.getByTestId('masks-canvas-instances');
    await expect.poll(() => pixels(canvas)).toEqual(picture(x => (x < 20 ? 'second' : null)));
    expect(asked(requests.filter(r => r.includes('maskPath')))).toEqual(['/api/samples/30/media?version_id=41&field=instances.maskPath&element=f']);
    await dialog.getByRole('button', { name: 'Hide second 2' }).click();
    await expect.poll(() => pixels(canvas)).toEqual(picture(x => (x < 20 ? 'first' : null)));
});

test('a mask too small for the grid is drawn on top where it has a pixel, hovered, and never marked', async ({ page }) => {
    // An 800 by 600 picture: one pixel at (9, 9), between the grid's samples (columns and rows 7 and 10 of the 256 by
    // 256 grid's nearest pixels) but the one the image's pixel (0, 0) takes. Its count on the grid is 0.
    const tiny = gray(800, 600, (x, y) => (x === 9 && y === 9 ? 255 : 0));
    const big = gray(W, H, (x, y) => (inRect(0, 0, 19, 19)(x, y) ? 255 : 0));
    const list = [
        { maskPath: 'tiny.png', label: 'speck', id: 't' },
        { maskPath: 'big.png', label: 'field', id: 'b' },
    ];
    await mock(page, [{ id: 40, metadata: { instances: list } }], { 'tiny.png': tiny, 'big.png': big });
    const dialog = await open(page, 40);
    const canvas = dialog.getByTestId('masks-canvas-instances');
    await expect.poll(() => pixels(canvas)).toEqual(picture((x, y) => (x === 0 && y === 0 ? 'speck' : x < 20 && y < 20 ? 'field' : null)));
    await expect(dialog.getByTestId('mask-mark')).toHaveCount(0);
    const box = (await canvas.boundingBox())!;
    const scale = box.width / W;
    await page.mouse.move(box.x + 0.5 * scale, box.y + 0.5 * scale);
    await expect(page.getByTestId('annotation-tooltip')).toHaveText('speck');
    await page.mouse.move(box.x + 5.5 * scale, box.y + 5.5 * scale);
    await expect(page.getByTestId('annotation-tooltip')).toHaveText('field');
});
