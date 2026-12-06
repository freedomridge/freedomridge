// Where masks lie over each other (contract g13, rule 4.3 and the addendum, as section 8's "(review 6)" names it for
// the sample view): sizes counted on ONE grid of 256 x 256 over the image's frame whatever the pictures' sizes; equal
// counts decided by the share of each picture inside on its whole decode; a mask that counts 0 drawn, hovered and on
// top; a box for hiding grown by one grid pixel. Written from the contract, not from the code; the grid's sampling is
// the one rule 4.3 states (the source pixel whose span holds the grid pixel's centre), and every picture here is sized
// so that no grid pixel's centre falls on a source pixel's edge (no picture side is a multiple of 512). The cell's side
// of these rules (a cell and the sample view agreeing) is pull request (b)'s.
//
// The image is 384 x 384 and the canvas is read at the image's pixels: these tests need the canvas's buffer to be the
// image's natural size (masks-list-helpers.ts), since their masks have parts one pixel wide.
//
// On a picture of 384, grid pixel x samples source column floor((x + 0.5) * 1.5): columns 3j and 3j + 2, never 3j + 1.
// On one of 256 it samples column x; on one of 64, column floor(x / 4).
import { test, expect } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import {
    dot, elementRow, expectColors, hoverAt, image, markOf, masksCanvas, openSampleView, png, routeMedia, showField,
    tooltip, withDataset, type Metadata, type Size,
} from './masks-list-helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'wait' });
});

const RED = '#ff0000', GREEN = '#00ff00';
const FRAME: Size = { width: 384, height: 384 };

/** An 8-bit gray picture of the given side, 255 where `inside` holds and 0 elsewhere. */
function picture(side: number, inside: (x: number, y: number) => boolean): Buffer {
    return png({ width: side, height: side, at: (x, y) => (inside(x, y) ? 255 : 0) });
}

function list(...masks: [string, string][]): Metadata[] {
    return masks.map(([id, label]) => ({ maskPath: `m/${id}.png`, label, id }));
}

test('two masks that meet and tie on the grid, in pictures of two sizes: the smaller share on its whole decode is on top, whichever is listed first', async ({ page }) => {
    // a: on a picture of 384, columns and rows 192..251 less those of the form 3j + 1: 40 x 40 on the grid (grid pixels
    //    128..167), 1600 pixels of 147,456 on its whole decode.
    // b: on a picture of 256, columns and rows 148..187: 40 x 40 on the grid (148..187), 1600 pixels of 65,536.
    // They meet on grid pixels 148..167 and tie at 1600; a's share is the smaller, so a is on top where both are.
    const a = picture(384, (x, y) => x >= 192 && x < 252 && y >= 192 && y < 252 && x % 3 !== 1 && y % 3 !== 1);
    const b = picture(256, (x, y) => x >= 148 && x < 188 && y >= 148 && y < 188);
    const metadata = { ab: list(['a', 'tie-a'], ['b', 'tie-b']), ba: list(['b', 'tie-b'], ['a', 'tie-a']) };
    const colors = { 'tie-a': RED, 'tie-b': GREEN };
    await withDataset('tie', [{ filepath: '/e2e-masks/tie.png', metadata }], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: { [ids[0]]: metadata }, image: image(FRAME), files: { 'm/a.png': a, 'm/b.png': b } });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        for (const field of ['ab', 'ba']) {
            await showField(dialog, field);
            await expectColors(masksCanvas(dialog, field), FRAME, [
                [225, 225, RED],    // both inside: a, the smaller share, on top
                [200, 200, RED],    // a alone
                [226, 226, GREEN],  // a's gap (3j + 1), b under it
                [270, 270, GREEN],  // b alone
                [100, 100, null],
            ]);
        }
    }, { colors: { ab: colors, ba: colors } });
});

test('a part in a picture of one size inside its whole in a picture of another is on top, whichever is listed first', async ({ page }) => {
    // whole: on a picture of 64, columns and rows 16..47 (the image's 96..287): 128 x 128 on the grid, 1,024 pixels on
    //        its whole decode. part: on a picture of 384, columns and rows 168..215: 32 x 32 on the grid, 2,304 pixels
    //        on its whole decode (more than the whole's: a count on the whole decode would put the whole on top).
    const whole = picture(64, (x, y) => x >= 16 && x < 48 && y >= 16 && y < 48);
    const part = picture(384, (x, y) => x >= 168 && x < 216 && y >= 168 && y < 216);
    const metadata = { whole_first: list(['whole', 'cup'], ['part', 'coffee']), part_first: list(['part', 'coffee'], ['whole', 'cup']) };
    const colors = { cup: RED, coffee: GREEN };
    await withDataset('part', [{ filepath: '/e2e-masks/part.png', metadata }], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: { [ids[0]]: metadata }, image: image(FRAME), files: { 'm/whole.png': whole, 'm/part.png': part } });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        for (const field of ['whole_first', 'part_first']) {
            await showField(dialog, field);
            await expectColors(masksCanvas(dialog, field), FRAME, [[192, 192, GREEN], [100, 100, RED], [300, 300, null]]);
        }
    }, { colors: { whole_first: colors, part_first: colors } });
});

test('a mask that counts 0 on the grid is listed, drawn, on top where it has a pixel, hovered, and never marked', async ({ page }) => {
    // zero: on a picture of 384, one-pixel lines at the columns 3j + 1 from 97 to 118, rows 96..287: no grid pixel
    //       samples them. big: a block of 60..329 under it.
    const zero = picture(384, (x, y) => x >= 96 && x < 120 && x % 3 === 1 && y >= 96 && y < 288);
    const big = picture(384, (x, y) => x >= 60 && x < 330 && y >= 60 && y < 330);
    const metadata = { masks: list(['zero', 'crumb'], ['big', 'cake']) };
    await withDataset('zero', [{ filepath: '/e2e-masks/zero.png', metadata }], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: { [ids[0]]: metadata }, image: image(FRAME), files: { 'm/zero.png': zero, 'm/big.png': big } });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), FRAME, [[97, 150, GREEN], [100, 200, GREEN], [98, 150, RED], [200, 200, RED]]);
        await expect(elementRow(dialog, 'masks', 0)).toBeVisible();
        await expect(markOf(elementRow(dialog, 'masks', 0))).toHaveCount(0);
        await hoverAt(page, dialog, FRAME, 97, 150);
        await expect(tooltip(page)).toContainText('crumb');
        await hoverAt(page, dialog, FRAME, 200, 200);
        await expect(tooltip(page)).toContainText('cake');
    }, { colors: { masks: { crumb: GREEN, cake: RED } } });
});

test('a thin edge between the grid samples shows again when the mask over it is hidden', async ({ page }) => {
    // thin: on a picture of 384, a body at columns 150..179 and an edge at column 181 (3j + 1: no grid pixel samples
    //       it), rows 150..239: its box on the grid ends at grid column 119, and the edge lies in grid column 120.
    // over: columns 181..219, rows 190..199: its box on the grid starts at grid column 121; it counts fewer than thin,
    //       so it lies over thin's edge at column 181. Only boxes grown by one grid pixel meet.
    const thin = picture(384, (x, y) => ((x >= 150 && x < 180) || x === 181) && y >= 150 && y < 240);
    const over = picture(384, (x, y) => x >= 181 && x < 220 && y >= 190 && y < 200);
    const metadata = { masks: list(['thin', 'thin'], ['over', 'over']) };
    await withDataset('thin', [{ filepath: '/e2e-masks/thin.png', metadata }], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: { [ids[0]]: metadata }, image: image(FRAME), files: { 'm/thin.png': thin, 'm/over.png': over } });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        const canvas = masksCanvas(dialog, 'masks');
        await expectColors(canvas, FRAME, [[181, 195, GREEN], [182, 195, GREEN], [181, 160, RED], [165, 195, RED], [180, 195, null]]);
        await dot(dialog, 'Hide', 'over', 2).click();
        await expectColors(canvas, FRAME, [[181, 195, RED], [182, 195, null], [181, 160, RED], [165, 195, RED]]);
        await dot(dialog, 'Show', 'over', 2).click();
        await expectColors(canvas, FRAME, [[181, 195, GREEN], [182, 195, GREEN]]);
    }, { colors: { masks: { thin: RED, over: GREEN } } });
});
