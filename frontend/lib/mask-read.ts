// How the page reads a mask picture's numbers (contract g13, rules 1.3 and 4.3), on the page's main thread: one
// decode with no colour conversion, read through a 2D canvas whole, and taken to the grid of 256 by 256 over the
// image's frame by an unsmoothed drawImage. And the page's check of itself, once a page load.

/** The side of the grid every mask of an image is counted on (rule 4.3). */
export const MASK_GRID = 256;

/** A decoded mask picture: its pixels whole (RGBA, as getImageData gives them) and on the grid. */
export interface MaskPicture {
    width: number;
    height: number;
    pixels: Uint8ClampedArray;
    grid: Uint8ClampedArray;
}

function context(width: number, height: number): CanvasRenderingContext2D {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    if (!ctx) throw new Error('No 2D canvas');
    return ctx;
}

/** Decode a mask picture with no colour conversion, and read it whole and on the grid. The canvases are let go. */
export async function decodeMaskPicture(blob: Blob): Promise<MaskPicture> {
    const bitmap = await window.createImageBitmap(blob, { colorSpaceConversion: 'none', premultiplyAlpha: 'none' });
    try {
        const { width, height } = bitmap;
        const whole = context(width, height);
        whole.drawImage(bitmap, 0, 0);
        const pixels = whole.getImageData(0, 0, width, height).data;
        whole.canvas.width = 0;
        const small = context(MASK_GRID, MASK_GRID);
        small.imageSmoothingEnabled = false;
        small.drawImage(bitmap, 0, 0, MASK_GRID, MASK_GRID);
        const grid = small.getImageData(0, 0, MASK_GRID, MASK_GRID).data;
        small.canvas.width = 0;
        return { width, height, pixels, grid };
    } finally {
        bitmap.close();
    }
}

// An 8-bit gray PNG of 5 by 3 tagged with a gamma (1/2.2) and chromaticities, which a browser that converts colours
// reads shifted (1, 2 and 3 as 0): what it holds, row by row. Its numbers are far apart, so a blend shows on the grid.
const PROBE_PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAUAAAADCAAAAAB+XZokAAAABGdBTUEAALGPC/xhBQAAACBjSFJNAAB6JgAAgIQAAPoAAACA6AAAdTAAAOpg'
    + 'AAA6mAAAF3CculE8AAAAGklEQVR42mNg/MVUwcygwXyCMYqBaQHjL2YAJngEZ6OCTGIAAAAASUVORK5CYII=';
const PROBE_VALUES = [1, 250, 2, 120, 3, 40, 3, 200, 1, 90, 2, 160, 1, 250, 3];

async function checkReading(): Promise<boolean> {
    const bytes = Uint8Array.from(atob(PROBE_PNG), c => c.charCodeAt(0));
    const picture = await decodeMaskPicture(new Blob([bytes], { type: 'image/png' }));
    if (picture.width !== 5 || picture.height !== 3) return false;
    const exact = PROBE_VALUES.every((value, i) => {
        const p = i * 4;
        return picture.pixels[p] === value && picture.pixels[p + 1] === value && picture.pixels[p + 2] === value
            && picture.pixels[p + 3] === 255;
    });
    if (!exact) return false;
    // The grid at a scale that is no whole number (51.2 by 85.3): every pixel one of the picture's own numbers.
    const held = new Set(PROBE_VALUES);
    for (let p = 0; p < picture.grid.length; p += 4) {
        if (!held.has(picture.grid[p]) || picture.grid[p + 3] !== 255) return false;
    }
    return true;
}

let checked: Promise<boolean> | null = null;

/** Whether this browser reads a packed picture's numbers exactly (rule 1.3): run once a page load, on the main thread
 * through window.createImageBitmap and a 2D canvas, as the masks are read. When it is false, packed masks are marked and
 * not drawn; masks that are a file of their own are drawn as ever. */
export function maskSelfCheck(): Promise<boolean> {
    checked ??= checkReading().catch(() => false);
    return checked;
}
