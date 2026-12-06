// A worker of the grid's masks (contract g13, rules 5.3, 5.4 and 9.2): it decodes a cell's mask files, counts each mask
// on the grid of 256 by 256, paints the cell's picture by rule 4.4's step and hands back only the piece of the picture
// that changed and each mask's count. It keeps, for each cell it is painting, which mask is on top at each of its
// pixels and the picture; no decode is kept. When it starts it checks itself on the very calls it uses, and draws no
// packed mask when it does not read the probe exactly.
import { MaskTops, type PixelBox } from './mask-order';
import { GRID, cellAxes, cellMask, paintCell, shareOf } from './mask-cell';
import { probeBlob, probeReadExactly } from './mask-probe';

/** A message to the worker. */
export type ToWorker =
    | { type: 'begin'; cell: string; width: number; height: number; masks: number; colors: number[]; alpha: number }
    | {
        type: 'file';
        cell: string;
        file: number;
        blob: Blob;
        /** The masks of the file to draw (list position and number; null: the whole picture). */
        masks: { index: number; value: number | null }[];
        /** Read only for these masks' shares (a tie waits on them): nothing arrives again. */
        sharesOnly: boolean;
    }
    | { type: 'end'; cell: string };

/** A message from the worker. */
export type FromWorker =
    | { type: 'checked'; exact: boolean }
    | {
        type: 'painted';
        cell: string;
        file: number;
        /** The cell pixels that changed and their RGBA, row by row; none when nothing changed. */
        box: PixelBox | null;
        pixels: Uint8ClampedArray | null;
        counts: { index: number; count: number }[];
        /** Packed masks not drawn: this worker does not read packed pictures exactly. */
        unchecked: number[];
        /** Masks of files read before whose shares a tie now waits on. */
        needShares: number[];
    }
    | { type: 'failed'; cell: string; file: number; message: string };

interface Cell {
    tops: MaskTops;
    out: Uint8ClampedArray;
    colors: number[];
    alpha: number;
    axes: { columns: Int32Array; rows: Int32Array };
}

const scope = self as unknown as {
    onmessage: ((event: MessageEvent<ToWorker>) => void) | null;
    postMessage(message: FromWorker, transfer?: Transferable[]): void;
};
const cells = new Map<string, Cell>();
let grid: OffscreenCanvasRenderingContext2D | null = null;

/** Decode with no colour conversion and take the picture to the grid by an unsmoothed drawImage. */
async function decode(blob: Blob): Promise<{ bitmap: ImageBitmap; grid: Uint8ClampedArray }> {
    const bitmap = await createImageBitmap(blob, { colorSpaceConversion: 'none', premultiplyAlpha: 'none' });
    grid ??= new OffscreenCanvas(GRID, GRID).getContext('2d', { willReadFrequently: true });
    if (!grid) throw new Error('No 2D canvas in this worker');
    grid.imageSmoothingEnabled = false;
    grid.clearRect(0, 0, GRID, GRID);
    grid.drawImage(bitmap, 0, 0, GRID, GRID);
    return { bitmap, grid: grid.getImageData(0, 0, GRID, GRID).data };
}

/** The whole decode read back: only for a share a tie needs. */
function readWhole(bitmap: ImageBitmap): Uint8ClampedArray {
    const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
    const context = canvas.getContext('2d', { willReadFrequently: true });
    if (!context) throw new Error('No 2D canvas in this worker');
    context.drawImage(bitmap, 0, 0);
    const pixels = context.getImageData(0, 0, bitmap.width, bitmap.height).data;
    canvas.width = 0;
    return pixels;
}

async function checkItself(): Promise<boolean> {
    try {
        const { bitmap, grid: probeGrid } = await decode(probeBlob());
        try {
            return probeReadExactly({ width: bitmap.width, height: bitmap.height, pixels: readWhole(bitmap), grid: probeGrid });
        } finally {
            bitmap.close();
        }
    } catch {
        return false;
    }
}

function union(a: PixelBox | null, b: PixelBox | null): PixelBox | null {
    if (!a) return b;
    if (!b) return a;
    return { x0: Math.min(a.x0, b.x0), y0: Math.min(a.y0, b.y0), x1: Math.max(a.x1, b.x1), y1: Math.max(a.y1, b.y1) };
}

async function paintFile(message: Extract<ToWorker, { type: 'file' }>, exact: boolean): Promise<void> {
    const cell = cells.get(message.cell);
    // The cell went: answered all the same, so the page lets go of what waited on this file.
    if (!cell) throw new Error('The cell went');
    const { bitmap, grid: pictureGrid } = await decode(message.blob);
    try {
        const counts: { index: number; count: number }[] = [];
        const unchecked: number[] = [];
        const values = new Map<number, number | null>();
        let dirty: PixelBox | null = null;
        for (const { index, value } of message.masks) {
            if (value !== null && !exact) {
                unchecked.push(index);
                continue;
            }
            values.set(index, value);
            if (message.sharesOnly) continue;
            const mask = cellMask(pictureGrid, value, cell.axes);
            counts.push({ index, count: mask.count });
            if (mask.box) dirty = union(dirty, cell.tops.arrive(index, mask.count, mask.box, mask.inside));
        }
        // A pixel two masks of one count claim waits for both shares: this file's are read from the decode in hand.
        const wanted = message.sharesOnly ? [...values.keys()] : cell.tops.unknownShares().filter(index => values.has(index));
        if (wanted.length > 0) {
            const whole = readWhole(bitmap);
            for (const index of wanted) {
                dirty = union(dirty, cell.tops.giveShare(index, shareOf(whole, bitmap.width, bitmap.height, values.get(index) ?? null)));
            }
        }
        const pixels = dirty ? paintCell(cell.tops, cell.out, cell.colors, cell.alpha, dirty) : null;
        scope.postMessage(
            {
                type: 'painted',
                cell: message.cell,
                file: message.file,
                box: dirty,
                pixels,
                counts,
                unchecked,
                needShares: cell.tops.unknownShares(),
            },
            pixels ? [pixels.buffer] : [],
        );
    } finally {
        bitmap.close();
    }
}

const checked = checkItself();
void checked.then(exact => scope.postMessage({ type: 'checked', exact }));
let chain: Promise<void> = Promise.resolve();

scope.onmessage = event => {
    const message = event.data;
    if (message.type === 'begin') {
        cells.set(message.cell, {
            tops: new MaskTops(message.width, message.height, message.masks),
            out: new Uint8ClampedArray(message.width * message.height * 4),
            colors: message.colors,
            alpha: message.alpha,
            axes: cellAxes(message.width, message.height),
        });
        return;
    }
    if (message.type === 'end') {
        cells.delete(message.cell);
        return;
    }
    // One file at a time: at most one decode held by this worker.
    chain = chain.then(async () => {
        try {
            await paintFile(message, await checked);
        } catch (error) {
            scope.postMessage({ type: 'failed', cell: message.cell, file: message.file, message: String(error) });
        }
    });
};
