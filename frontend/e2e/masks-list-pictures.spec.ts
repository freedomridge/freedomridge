// "Inside" (contract g13, rule 1.3): which pixels of a picture belong to a mask, for a mask that is a file of its own
// (no pixel_value: every pixel not fully transparent with a channel not zero) and for a packed mask (pixel_value: the
// pixels whose number, the red value, is its pixel_value), on the pictures the rule names, written byte by byte here:
// 8-bit gray, 1-bit gray, palette, 16-bit gray, RGBA, and gray and RGB pictures tagged with a gamma and chromaticities
// holding 1, 2 and 3. Also the rules of 1.7 about packed pictures, the page's check of itself failing (rule 1.3, review
// 4 and 6), and the same masks as files of their own and packed drawing the same picture. Written from the contract,
// not from the code; helpers and assumptions in masks-list-helpers.ts. Run in Chromium, the browser of the specs.
//
// Each picture is 120 x 20 in six stripes of 20 pixels, stripe k holding one value; the sample's image is 120 x 20 too.
// Each element is the only element of a field of its own (`whole`, `pv_<n>`), so that what one canvas shows is that
// element alone, read at the middle of each stripe.
//
// What section 9 of the contract settles, as these tests use it: the pictures are rule 1.3's five and the two tagged
// ones (9.13); the page's check of itself runs once a page load on the main thread, through `window.createImageBitmap`
// and a 2D canvas (9.2), so a test stands both in: one stand-in decodes with the browser's colour conversion whatever
// the page asks (which reads the check's tagged 1, 2, 3 as 0 in Chromium), one blends on every scaling step (smoothing
// forced on at high quality, also for `resizeQuality: 'pixelated'`); a packed element's mark then says "cannot be read
// exactly in this browser" (9.2); a null pixel_value is as none and 3.0 is 3 (9.4); two elements naming the same file
// and number, the later on top (9.10).
//
// Read this way where the contract leaves it open:
// - A 1-bit picture's 1 "reads as 255" (rule 1.3): so pixel_value 255 takes its 1 pixels, and pixel_value 1 none.
import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import {
    GAMMA_AND_CHROMATICITIES, blocks, centre, dot, elementRow, expectColors, image, markOf, markText, maskFile,
    masksCanvas, openSampleView, plantDataset, png, removeDataset, routeMedia, showField,
    type Metadata, type Picture, type Planted, type Rect, type Size,
} from './masks-list-helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'wait' });
});

const RED = '#ff0000', GREEN = '#00ff00', BLUE = '#0000ff';
const STRIPES: Size = { width: 120, height: 20 };
const STRIPE = (k: number): [number, number] => [20 * k + 10, 10];

function striped(values: (number | number[])[], more: Partial<Picture> = {}): Buffer {
    return png({ ...STRIPES, ...more, at: x => values[Math.floor(x / 20)] });
}

interface Case {
    picture: Buffer;
    // field: [its element's pixel_value (undefined: none), the stripes inside it]
    fields: Record<string, [unknown, number[]]>;
}

const GRAY8 = striped([0, 1, 2, 3, 127, 255]);

const CASES: Record<string, Case> = {
    '8-bit gray': {
        picture: GRAY8,
        fields: {
            whole: [undefined, [1, 2, 3, 4, 5]],
            pv_1: [1, [1]], pv_2: [2, [2]], pv_3: [3, [3]], pv_127: [127, [4]], pv_255: [255, [5]],
        },
    },
    '1-bit gray': {
        picture: striped([0, 1, 0, 1, 1, 0], { bitDepth: 1 }),
        fields: { whole: [undefined, [1, 3, 4]], pv_1: [1, []], pv_255: [255, [1, 3, 4]] },
    },
    'palette': {
        picture: striped([0, 1, 2, 3, 4, 5], {
            colorType: 3, palette: [[0, 0, 0], [128, 0, 0], [0, 128, 0], [0, 0, 7], [5, 6, 7], [255, 255, 255]],
        }),
        fields: {
            whole: [undefined, [1, 2, 3, 4, 5]],
            pv_1: [1, []], pv_2: [2, []], pv_128: [128, [1]], pv_5: [5, [4]], pv_255: [255, [5]],
        },
    },
    '16-bit gray': {
        picture: striped([0, 1, 255, 256, 384, 65535], { bitDepth: 16 }),
        fields: { whole: [undefined, [3, 4, 5]], pv_1: [1, [3, 4]], pv_255: [255, [5]] },
    },
    'RGBA': {
        picture: striped([[0, 0, 0, 255], [3, 0, 0, 255], [3, 0, 0, 0], [0, 5, 0, 255], [7, 0, 0, 255], [200, 9, 9, 255]],
            { colorType: 6 }),
        fields: { whole: [undefined, [1, 3, 4, 5]], pv_3: [3, [1]], pv_7: [7, [4]], pv_200: [200, [5]] },
    },
    'gray tagged with a gamma and chromaticities': {
        picture: striped([0, 1, 2, 3, 128, 255], { chunks: GAMMA_AND_CHROMATICITIES }),
        fields: { whole: [undefined, [1, 2, 3, 4, 5]], pv_1: [1, [1]], pv_2: [2, [2]], pv_3: [3, [3]] },
    },
    'RGB tagged with a gamma and chromaticities': {
        picture: striped([[0, 0, 0], [1, 0, 0], [2, 0, 0], [3, 0, 0], [0, 0, 1], [128, 0, 0]],
            { colorType: 2, chunks: GAMMA_AND_CHROMATICITIES }),
        fields: { whole: [undefined, [1, 2, 3, 4, 5]], pv_1: [1, [1]], pv_2: [2, [2]], pv_3: [3, [3]], pv_128: [128, [5]] },
    },
};

function metadataOf(fields: Case['fields']): Metadata {
    return Object.fromEntries(Object.entries(fields).map(([field, [pixelValue]]) => [field, [{
        maskPath: 'p/picture.png', label: field, id: 'e1', ...(pixelValue === undefined ? {} : { pixel_value: pixelValue }),
    }]]));
}

const NAMES = Object.keys(CASES);
let planted: Planted;

test.beforeAll(async () => {
    const fields = new Set(NAMES.flatMap(name => Object.keys(CASES[name].fields)));
    planted = await plantDataset('inside',
        NAMES.map((name, k) => ({ filepath: `/e2e-masks/inside-${k}.png`, metadata: metadataOf(CASES[name].fields) })),
        { colors: Object.fromEntries([...fields].map(field => [field, { [field]: RED }])) });
});

test.afterAll(async () => {
    await removeDataset(planted);
});

for (const [k, name] of NAMES.entries()) {
    test(`inside, for a mask of its own file and for packed masks: ${name}`, async ({ page }) => {
        const { picture, fields } = CASES[name];
        const sampleId = planted.ids[k];
        await routeMedia(page, {
            metadata: { [sampleId]: metadataOf(fields) }, image: image(STRIPES), files: { 'p/picture.png': picture },
        });
        const dialog = await openSampleView(page, planted.datasetId, sampleId);
        for (const [field, [, insideStripes]] of Object.entries(fields)) {
            await showField(dialog, field);
            await expectColors(masksCanvas(dialog, field), STRIPES,
                [0, 1, 2, 3, 4, 5].map(stripe => [...STRIPE(stripe), insideStripes.includes(stripe) ? RED : null]));
            await expect(markOf(elementRow(dialog, field, 0)), field).toHaveCount(0);
        }
    });
}

// --- 1.7: elements on a packed picture ---

async function oneSample(page: Page, name: string, metadata: Metadata, files: Record<string, Buffer>,
    colors: Record<string, Record<string, string>>, size: Size = STRIPES) {
    const made = await plantDataset(name, [{ filepath: `/e2e-masks/${name}.png`, metadata }], { colors });
    await routeMedia(page, { metadata: { [made.ids[0]]: metadata }, image: image(size), files });
    return { made, dialog: await openSampleView(page, made.datasetId, made.ids[0]) };
}

test('an element without a pixel_value on a packed picture takes all its pixels that are not zero, the packed ones on top at theirs', async ({ page }) => {
    const metadata = { masks: [
        { maskPath: 'p/gray.png', label: 'whole', id: 'w' },
        { maskPath: 'p/gray.png', label: 'two', id: 'a', pixel_value: 2 },
        { maskPath: 'p/gray.png', label: 'three', id: 'b', pixel_value: 3 },
    ] };
    const { made, dialog } = await oneSample(page, 'packed-whole', metadata, { 'p/gray.png': GRAY8 },
        { masks: { whole: RED, two: GREEN, three: BLUE } });
    try {
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), STRIPES, [
            [...STRIPE(0), null], [...STRIPE(1), RED], [...STRIPE(2), GREEN], [...STRIPE(3), BLUE], [...STRIPE(4), RED], [...STRIPE(5), RED],
        ]);
    } finally {
        await removeDataset(made);
    }
});

test('a pixel_value that is null is as none, and one written 3.0 is 3; neither is marked', async ({ page }) => {
    // Written as JSON text, so that 3.0 reaches the server as written.
    const raw = '[{"filepath": "/e2e-masks/pixel-values.png", "metadata": {'
        + '"null_value": [{"maskPath": "p/gray.png", "label": "nul", "id": "n", "pixel_value": null}], '
        + '"three": [{"maskPath": "p/gray.png", "label": "three", "id": "t", "pixel_value": 3.0}]}}]';
    const metadata = JSON.parse(raw)[0].metadata as Metadata;
    const made = await plantDataset('pixel-values', [], { rawSamples: raw, colors: { null_value: { nul: RED }, three: { three: GREEN } } });
    try {
        await routeMedia(page, { metadata: { [made.ids[0]]: metadata }, image: image(STRIPES), files: { 'p/gray.png': GRAY8 } });
        const dialog = await openSampleView(page, made.datasetId, made.ids[0]);
        for (const [field, colour, inside] of [['null_value', RED, [1, 2, 3, 4, 5]], ['three', GREEN, [3]]] as const) {
            await showField(dialog, field);
            await expectColors(masksCanvas(dialog, field), STRIPES,
                [0, 1, 2, 3, 4, 5].map(stripe => [...STRIPE(stripe), (inside as readonly number[]).includes(stripe) ? colour : null]));
            await expect(markOf(elementRow(dialog, field, 0)), field).toHaveCount(0);
        }
    } finally {
        await removeDataset(made);
    }
});

test('two elements naming the same file and number are both drawn: the later on top, the other shown once it is hidden', async ({ page }) => {
    const metadata = { masks: [
        { maskPath: 'p/gray.png', label: 'x', id: 'x', pixel_value: 2 },
        { maskPath: 'p/gray.png', label: 'y', id: 'y', pixel_value: 2 },
    ] };
    const { made, dialog } = await oneSample(page, 'same-number', metadata, { 'p/gray.png': GRAY8 }, { masks: { x: RED, y: GREEN } });
    try {
        await showField(dialog, 'masks');
        const canvas = masksCanvas(dialog, 'masks');
        await expectColors(canvas, STRIPES, [[...STRIPE(2), GREEN], [...STRIPE(1), null], [...STRIPE(3), null]]);
        await dot(dialog, 'Hide', 'y', 2).click();
        await expectColors(canvas, STRIPES, [[...STRIPE(2), RED]]);
        for (const index of [0, 1]) await expect(markOf(elementRow(dialog, 'masks', index))).toHaveCount(0);
    } finally {
        await removeDataset(made);
    }
});

// --- Rule 1.3 (review 4 and 6): the page's check of itself ---

const MISREADS = () => {
    const original = window.createImageBitmap.bind(window) as (...args: unknown[]) => Promise<ImageBitmap>;
    window.createImageBitmap = ((...args: unknown[]) => {
        const last = args[args.length - 1];
        if (last && typeof last === 'object' && Object.getPrototypeOf(last) === Object.prototype) {
            const options = { ...(last as Record<string, unknown>) };
            delete options.colorSpaceConversion;
            args[args.length - 1] = options;
        }
        return original(...args);
    }) as typeof window.createImageBitmap;
};

const BLENDS = () => {
    for (const proto of [CanvasRenderingContext2D.prototype, OffscreenCanvasRenderingContext2D.prototype]) {
        const smoothing = Object.getOwnPropertyDescriptor(proto, 'imageSmoothingEnabled')!;
        Object.defineProperty(proto, 'imageSmoothingEnabled', {
            configurable: true,
            get() { return true; },
            set(this: unknown) { smoothing.set!.call(this, true); },
        });
        const quality = Object.getOwnPropertyDescriptor(proto, 'imageSmoothingQuality')!;
        Object.defineProperty(proto, 'imageSmoothingQuality', {
            configurable: true,
            get() { return 'high'; },
            set(this: unknown) { quality.set!.call(this, 'high'); },
        });
    }
    const original = window.createImageBitmap.bind(window) as (...args: unknown[]) => Promise<ImageBitmap>;
    window.createImageBitmap = ((...args: unknown[]) => {
        const last = args[args.length - 1];
        if (last && typeof last === 'object' && Object.getPrototypeOf(last) === Object.prototype
            && (last as Record<string, unknown>).resizeQuality === 'pixelated') {
            args[args.length - 1] = { ...(last as Record<string, unknown>), resizeQuality: 'high' };
        }
        return original(...args);
    }) as typeof window.createImageBitmap;
};

for (const [name, standIn] of [['decodes with colour conversion', MISREADS], ['blends on the grid step', BLENDS]] as const) {
    test(`the page's check of itself failing (a stand-in that ${name}) marks packed masks only`, async ({ page }) => {
        await page.addInitScript(standIn);
        const own: Rect = { x: 20, y: 0, w: 20, h: 20 };  // stripe 1
        const metadata = { masks: [
            { maskPath: 'p/own.png', label: 'own', id: 'o' },
            { maskPath: 'p/gray.png', label: 'packed', id: 'p', pixel_value: 2 },  // stripe 2
        ] };
        const { made, dialog } = await oneSample(page, 'self-check', metadata,
            { 'p/own.png': maskFile(STRIPES, own), 'p/gray.png': GRAY8 }, { masks: { own: RED, packed: GREEN } });
        try {
            await showField(dialog, 'masks');
            await expectColors(masksCanvas(dialog, 'masks'), STRIPES, [[...STRIPE(1), RED], [...STRIPE(2), null]]);
            const mark = markOf(elementRow(dialog, 'masks', 1));
            await expect(mark).toBeVisible();
            expect((await markText(mark)).toLowerCase()).toContain('cannot be read exactly in this browser');
            await expect(markOf(elementRow(dialog, 'masks', 0))).toHaveCount(0);
        } finally {
            await removeDataset(made);
        }
    });
}

// --- Section 8 (owner 12-03): the same masks as files of their own and packed draw the same picture ---

test('the same masks as one file each and packed into pictures draw the same picture, pixel for pixel', async ({ page }) => {
    const size: Size = { width: 120, height: 80 };
    const rects: Record<string, Rect> = {
        a: { x: 10, y: 10, w: 60, h: 50 },
        b: { x: 20, y: 20, w: 20, h: 20 },   // inside a
        c: { x: 80, y: 10, w: 30, h: 30 },
        d: { x: 50, y: 40, w: 40, h: 30 },   // overlaps a
        e: { x: 95, y: 50, w: 20, h: 25 },
    };
    // Packed as the docs ask: masks that overlap go to different pictures.
    const packing: Record<string, [string, number]> = { a: ['p/one.png', 1], c: ['p/one.png', 2], e: ['p/one.png', 3], b: ['p/two.png', 1], d: ['p/two.png', 2] };
    const labels = Object.keys(rects);
    const metadata = {
        files: labels.map(label => ({ maskPath: `f/${label}.png`, label, id: label })),
        packed: labels.map(label => ({ maskPath: packing[label][0], label, id: label, pixel_value: packing[label][1] })),
    };
    const files: Record<string, Buffer> = Object.fromEntries(labels.map(label => [`f/${label}.png`, maskFile(size, rects[label])]));
    for (const picture of ['p/one.png', 'p/two.png']) {
        files[picture] = blocks(size, ...labels.filter(label => packing[label][0] === picture)
            .map(label => ({ rect: rects[label], value: packing[label][1] })));
    }
    const colours: Record<string, string> = { a: RED, b: GREEN, c: BLUE, d: '#ffff00', e: '#ff00ff' };
    const { made, dialog } = await oneSample(page, 'files-and-packed', metadata, files, { files: colours, packed: colours }, size);
    try {
        await showField(dialog, 'files');
        await showField(dialog, 'packed');
        const expected = labels.map(label => [...centre(rects[label]), colours[label]] as [number, number, string]);
        await expectColors(masksCanvas(dialog, 'files'), size, expected);
        await expectColors(masksCanvas(dialog, 'packed'), size, expected);
        const handle = await masksCanvas(dialog, 'packed').elementHandle();
        const compared = await masksCanvas(dialog, 'files').evaluate((first, second) => {
            const read = (node: Element) => {
                const source = node as HTMLCanvasElement;
                const copy = document.createElement('canvas');
                copy.width = source.width;
                copy.height = source.height;
                const context = copy.getContext('2d')!;
                context.drawImage(source, 0, 0);
                return { width: source.width, height: source.height, data: context.getImageData(0, 0, source.width, source.height).data };
            };
            const one = read(first), two = read(second as Element);
            let differing = 0, drawn = 0;
            for (let i = 0; i < one.data.length; i++) if (one.data[i] !== two.data[i]) differing++;
            for (let i = 3; i < one.data.length; i += 4) if (one.data[i] > 0) drawn++;
            return { sizes: [one.width, one.height, two.width, two.height], differing, drawn };
        }, handle);
        expect(compared.sizes.slice(0, 2)).toEqual(compared.sizes.slice(2));
        expect(compared.drawn).toBeGreaterThan(0);
        expect(compared.differing).toBe(0);
    } finally {
        await removeDataset(made);
    }
});
