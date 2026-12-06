// A grid cell's masks (contract g13, rules 4.3, 4.4 and 5.3), as plain arrays: each mask is counted on the grid of 256
// by 256 over the image's frame (the same count the sample view makes) and painted into the cell's picture from that
// grid, by the nearest pixel, never a blend; nothing is read back at the picture's full size but a share a tie needs.
// No browser interface: the grid's workers use it, and a test drives it without a page.
import { MaskTops, nearestPixels, type PixelBox } from './mask-order';

/** The side of the grid every mask of an image is counted on (rule 4.3). */
export const GRID = 256;

/** Whether a pixel (RGBA at `p`) is inside a mask: its number for a packed mask, else any colour, never transparent. */
function inside(pixels: ArrayLike<number>, p: number, value: number | null): boolean {
    if (pixels[p + 3] === 0) return false;
    return value === null ? (pixels[p] | pixels[p + 1] | pixels[p + 2]) !== 0 : pixels[p] === value;
}

/** A mask read from its picture's grid for a cell of `width` by `height`: its count on the grid, and the cell pixels it
 * covers (`inside`, row by row over `box`), or no box when it covers none. */
export interface CellMask {
    count: number;
    box: PixelBox | null;
    inside: Uint8Array;
}

/** The grid's pixel each cell pixel takes, one axis at a time (the grid stretched to the cell, by the nearest pixel). */
export function cellAxes(width: number, height: number): { columns: Int32Array; rows: Int32Array } {
    return { columns: nearestPixels(GRID, width), rows: nearestPixels(GRID, height) };
}

/** Rule 4.3's count and the cell's footprint of the mask `value` (null: the whole picture) on a decoded grid (RGBA,
 * 256 by 256). */
export function cellMask(grid: ArrayLike<number>, value: number | null, axes: { columns: Int32Array; rows: Int32Array }): CellMask {
    let count = 0, gx0 = GRID, gy0 = GRID, gx1 = -1, gy1 = -1;
    for (let gy = 0, p = 0; gy < GRID; gy++) {
        for (let gx = 0; gx < GRID; gx++, p += 4) {
            if (!inside(grid, p, value)) continue;
            count++;
            if (gx < gx0) gx0 = gx;
            if (gx > gx1) gx1 = gx;
            if (gy < gy0) gy0 = gy;
            if (gy > gy1) gy1 = gy;
        }
    }
    const { columns, rows } = axes;
    const width = columns.length, height = rows.length;
    if (gx1 < 0) return { count, box: null, inside: new Uint8Array(0) };
    let x0 = 0, x1 = width - 1, y0 = 0, y1 = height - 1;
    while (x0 < width && columns[x0] < gx0) x0++;
    while (x1 >= 0 && columns[x1] > gx1) x1--;
    while (y0 < height && rows[y0] < gy0) y0++;
    while (y1 >= 0 && rows[y1] > gy1) y1--;
    if (x0 > x1 || y0 > y1) return { count, box: null, inside: new Uint8Array(0) };
    const boxWidth = x1 - x0 + 1;
    const covered = new Uint8Array(boxWidth * (y1 - y0 + 1));
    let any = false;
    for (let y = y0; y <= y1; y++) {
        const source = rows[y] * GRID;
        const row = (y - y0) * boxWidth - x0;
        for (let x = x0; x <= x1; x++) {
            if (inside(grid, (source + columns[x]) * 4, value)) {
                covered[row + x] = 1;
                any = true;
            }
        }
    }
    return any ? { count, box: { x0, y0, x1, y1 }, inside: covered } : { count, box: null, inside: new Uint8Array(0) };
}

/** A mask's share of its own picture, on its whole decode (RGBA): pixels inside over width times height (rule 4.3's
 * tie). Read only for a mask whose count ties with another's where both claim a pixel. */
export function shareOf(pixels: ArrayLike<number>, width: number, height: number, value: number | null): number {
    let found = 0;
    for (let p = 0; p < width * height * 4; p += 4) if (inside(pixels, p, value)) found++;
    return found / (width * height);
}

/** Paint a box of the cell's picture (RGBA, `tops.width` wide) from which mask is on top: its colour at `alpha`, or
 * nothing. Answers the box's pixels, row by row, as the page puts them on the cell's canvas. */
export function paintCell(
    tops: MaskTops,
    out: Uint8ClampedArray,
    colors: ArrayLike<number>,
    alpha: number,
    box: PixelBox,
): Uint8ClampedArray {
    const width = box.x1 - box.x0 + 1;
    const piece = new Uint8ClampedArray(width * (box.y1 - box.y0 + 1) * 4);
    for (let y = box.y0; y <= box.y1; y++) {
        for (let x = box.x0; x <= box.x1; x++) {
            const pixel = y * tops.width + x;
            const top = tops.top[pixel];
            const o = pixel * 4;
            if (top === 0) {
                out[o] = out[o + 1] = out[o + 2] = out[o + 3] = 0;
            } else {
                out[o] = colors[(top - 1) * 3];
                out[o + 1] = colors[(top - 1) * 3 + 1];
                out[o + 2] = colors[(top - 1) * 3 + 2];
                out[o + 3] = alpha;
            }
            piece.set(out.subarray(o, o + 4), ((y - box.y0) * width + (x - box.x0)) * 4);
        }
    }
    return piece;
}
