// PNG files made in the test, chunk by chunk, so a test says exactly what a mask picture holds: its bit depth, its
// colour type, its numbers and any colour tag (contract g13, rule 1.3).
import { expect, type Page } from '@playwright/test';
import { crc32, deflateSync } from 'node:zlib';

function chunk(type: string, data: Buffer): Buffer {
    const head = Buffer.alloc(8);
    head.writeUInt32BE(data.length, 0);
    head.write(type, 4, 'ascii');
    const crc = Buffer.alloc(4);
    crc.writeUInt32BE(crc32(Buffer.concat([head.subarray(4), data])) >>> 0, 0);
    return Buffer.concat([head, data, crc]);
}

/** Colour types: 0 gray, 2 RGB, 3 palette, 4 gray + alpha, 6 RGBA. */
export interface PngSpec {
    width: number;
    height: number;
    colorType: 0 | 2 | 3 | 4 | 6;
    bitDepth?: 1 | 2 | 4 | 8 | 16;
    /** Each pixel's samples, row by row: one number per channel (palette: the index). */
    samples: (x: number, y: number) => number[];
    palette?: [number, number, number][];
    /** A gamma (1/2.2) and sRGB's chromaticities, which a browser that converts colours acts on. */
    tagged?: boolean;
}

export function png(spec: PngSpec): Buffer {
    const { width, height, colorType } = spec;
    const depth = spec.bitDepth ?? 8;
    const channels = { 0: 1, 2: 3, 3: 1, 4: 2, 6: 4 }[colorType];
    const rowBits = width * channels * depth;
    const rowBytes = Math.ceil(rowBits / 8);
    const raw = Buffer.alloc((rowBytes + 1) * height);
    for (let y = 0; y < height; y++) {
        const start = y * (rowBytes + 1) + 1;
        let bit = 0;
        for (let x = 0; x < width; x++) {
            for (const sample of spec.samples(x, y)) {
                if (depth === 16) {
                    raw.writeUInt16BE(sample, start + bit / 8);
                } else if (depth === 8) {
                    raw[start + bit / 8] = sample;
                } else {
                    const byte = start + Math.floor(bit / 8);
                    raw[byte] |= sample << (8 - depth - (bit % 8));
                }
                bit += depth;
            }
        }
    }
    const ihdr = Buffer.alloc(13);
    ihdr.writeUInt32BE(width, 0);
    ihdr.writeUInt32BE(height, 4);
    ihdr[8] = depth;
    ihdr[9] = colorType;
    const parts = [Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk('IHDR', ihdr)];
    if (spec.tagged) {
        const gamma = Buffer.alloc(4);
        gamma.writeUInt32BE(45455, 0);
        const chromaticities = Buffer.alloc(32);
        [31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000].forEach((v, i) => chromaticities.writeUInt32BE(v, i * 4));
        parts.push(chunk('gAMA', gamma), chunk('cHRM', chromaticities));
    }
    if (spec.palette) parts.push(chunk('PLTE', Buffer.from(spec.palette.flat())));
    parts.push(chunk('IDAT', deflateSync(raw)), chunk('IEND', Buffer.alloc(0)));
    return Buffer.concat(parts);
}

/** An 8-bit gray picture: `value(x, y)` at each pixel. */
export function gray(width: number, height: number, value: (x: number, y: number) => number, tagged = false): Buffer {
    return png({ width, height, colorType: 0, samples: (x, y) => [value(x, y)], tagged });
}

/** An 8-bit gray picture of a large size, quickly: `value` inside a rectangle (corners included), 0 elsewhere. */
export function grayRect(width: number, height: number, rect: { x0: number; y0: number; x1: number; y1: number }, value = 255): Buffer {
    const raw = Buffer.alloc((width + 1) * height);
    for (let y = rect.y0; y <= rect.y1; y++) raw.fill(value, y * (width + 1) + 1 + rect.x0, y * (width + 1) + 2 + rect.x1);
    const ihdr = Buffer.alloc(13);
    ihdr.writeUInt32BE(width, 0);
    ihdr.writeUInt32BE(height, 4);
    ihdr[8] = 8;
    return Buffer.concat([
        Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
        chunk('IHDR', ihdr),
        chunk('IDAT', deflateSync(raw)),
        chunk('IEND', Buffer.alloc(0)),
    ]);
}

/** A rectangle's test, its corners included. */
export function inRect(x0: number, y0: number, x1: number, y1: number) {
    return (x: number, y: number) => x >= x0 && x <= x1 && y >= y0 && y <= y1;
}

/** The requests as made: exactly under the production build, which the browser job names; under `next dev`, where
 * React mounts the sample view twice, an address may be asked for twice, so each is counted once (contract 9.9). */
export function asked(requests: string[]): string[] {
    const sorted = [...requests].sort();
    return process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1' ? sorted : [...new Set(sorted)];
}

/** The version page's own grid draws its cells' masks too (contract g13, rule 5.5), asking for the same files as the
 * sample view: wait until each of the `cells` cells holding masks has read all of its files (drawn, or failed and
 * marked), so what the sample view asks for afterwards can be counted alone. */
export async function gridMasksRead(page: Page, cells: number) {
    await expect.poll(() => page.evaluate(() => ({
        done: document.querySelectorAll('canvas[data-masks="done"]').length,
        loading: document.querySelectorAll('canvas[data-masks="loading"]').length,
    })), { timeout: 20_000 }).toEqual({ done: cells, loading: 0 });
}
