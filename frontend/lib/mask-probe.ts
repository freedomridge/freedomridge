// The picture the page, and each worker of the grid, checks itself on (contract g13, rules 1.3 and 9.2): an 8-bit gray
// PNG of 5 by 3 tagged with a gamma (1/2.2) and chromaticities, which a browser that converts colours reads shifted (1,
// 2 and 3 as 0). Its numbers are far apart, so a blend shows on the grid. No browser interface but Blob and atob.

const PROBE_PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAUAAAADCAAAAAB+XZokAAAABGdBTUEAALGPC/xhBQAAACBjSFJNAAB6JgAAgIQAAPoAAACA6AAAdTAAAOpg'
    + 'AAA6mAAAF3CculE8AAAAGklEQVR42mNg/MVUwcygwXyCMYqBaQHjL2YAJngEZ6OCTGIAAAAASUVORK5CYII=';
/** What the probe holds, row by row. */
const PROBE_VALUES = [1, 250, 2, 120, 3, 40, 3, 200, 1, 90, 2, 160, 1, 250, 3];

export function probeBlob(): Blob {
    return new Blob([Uint8Array.from(atob(PROBE_PNG), c => c.charCodeAt(0))], { type: 'image/png' });
}

/** Whether a decode of the probe read it exactly: whole (RGBA), and on the grid at a scale that is no whole number
 * (51.2 by 85.3), where every pixel must be one of the probe's own numbers, never a blend. */
export function probeReadExactly(picture: { width: number; height: number; pixels: ArrayLike<number>; grid: ArrayLike<number> }): boolean {
    if (picture.width !== 5 || picture.height !== 3) return false;
    const exact = PROBE_VALUES.every((value, i) => {
        const p = i * 4;
        return picture.pixels[p] === value && picture.pixels[p + 1] === value && picture.pixels[p + 2] === value
            && picture.pixels[p + 3] === 255;
    });
    if (!exact) return false;
    const held = new Set(PROBE_VALUES);
    for (let p = 0; p < picture.grid.length; p += 4) {
        if (!held.has(picture.grid[p]) || picture.grid[p + 3] !== 255) return false;
    }
    return true;
}
