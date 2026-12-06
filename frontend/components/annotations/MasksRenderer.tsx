'use client';

import { useEffect, useRef, useState } from 'react';
import { maskElementUrl, maskFiles, maskPixelValue, maskProblems, type MaskFile } from '@/lib/masks-list';
import { decodeMaskPicture, maskSelfCheck, type MaskPicture } from '@/lib/mask-read';
import { MaskTops, type PixelBox } from '@/lib/mask-order';
import { MaskReadQueue, retryAfterMs } from '@/lib/mask-reads';

/** A refusal (429, 503) is asked for again after the wait it names, this many times; a network error once (rule 5.4). */
const MASK_REFUSAL_RETRIES = 3;
const MASK_NETWORK_RETRIES = 1;

/** Whether the page reads packed pictures exactly (rule 1.3): null until its one check of a page load has run. */
export function useMaskSelfCheck(wanted: boolean): boolean | null {
    const [ok, setOk] = useState<boolean | null>(null);
    useEffect(() => {
        if (!wanted) return;
        let live = true;
        void maskSelfCheck().then(result => { if (live) setOk(result); });
        return () => { live = false; };
    }, [wanted]);
    return ok;
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
    return new Promise((resolve, reject) => {
        const timer = setTimeout(resolve, ms);
        signal.addEventListener('abort', () => { clearTimeout(timer); reject(signal.reason); }, { once: true });
    });
}

/** Lets the page draw and answer between two masks: no long task on the main thread. */
const yieldToPage = () => new Promise<void>(resolve => setTimeout(resolve, 0));

/** A mask's file; a 429 or 503 asked for again after its Retry-After, a network error once. Throws when the answer is
 * no file after those. */
async function fetchMask(url: string, signal: AbortSignal, cache?: RequestCache): Promise<Blob> {
    let refusals = 0;
    let errors = 0;
    for (;;) {
        let response: Response;
        try {
            response = await fetch(url, { signal, cache });
        } catch (error) {
            if (signal.aborted || errors++ >= MASK_NETWORK_RETRIES) throw error;
            continue;
        }
        if ((response.status === 429 || response.status === 503) && refusals++ < MASK_REFUSAL_RETRIES) {
            await pause(retryAfterMs(response.headers.get('Retry-After')), signal);
            continue;
        }
        if (!response.ok) throw new Error(`The mask's file answered ${response.status}`);
        return await response.blob();
    }
}

interface Measure {
    count: number;
    inside: number;
    x0: number;
    y0: number;
    x1: number;
    y1: number;
}

/** For each wanted number (null: a whole picture's mask, every pixel not transparent and not black), its count on the
 * grid, its pixels inside on the whole decode and their box there (rule 1.3's reading). */
function measure(picture: MaskPicture, wanted: readonly (number | null)[]): Map<number | null, Measure> {
    const found = new Map<number | null, Measure>();
    for (const key of wanted) found.set(key, { count: 0, inside: 0, x0: Infinity, y0: Infinity, x1: -1, y1: -1 });
    const whole = found.get(null);
    const byValue: (Measure | undefined)[] = new Array(256);
    for (const key of wanted) if (key !== null) byValue[key] = found.get(key);
    const { grid, pixels, width, height } = picture;
    for (let p = 0; p < grid.length; p += 4) {
        if (grid[p + 3] === 0) continue;
        const valued = byValue[grid[p]];
        if (valued) valued.count++;
        if (whole && (grid[p] | grid[p + 1] | grid[p + 2])) whole.count++;
    }
    const hit = (m: Measure, x: number, y: number) => {
        m.inside++;
        if (x < m.x0) m.x0 = x;
        if (x > m.x1) m.x1 = x;
        if (y < m.y0) m.y0 = y;
        if (y > m.y1) m.y1 = y;
    };
    for (let y = 0, p = 0; y < height; y++) {
        for (let x = 0; x < width; x++, p += 4) {
            if (pixels[p + 3] === 0) continue;
            const valued = byValue[pixels[p]];
            if (valued) hit(valued, x, y);
            if (whole && (pixels[p] | pixels[p + 1] | pixels[p + 2])) hit(whole, x, y);
        }
    }
    return found;
}

/** The source pixel each pixel of the image takes when a picture of `from` pixels is stretched to `to` (the one whose
 * span holds the pixel's centre, a tie going to the lower: as an unsmoothed drawImage). */
function nearest(from: number, to: number): Int32Array {
    const map = new Int32Array(to);
    for (let x = 0; x < to; x++) map[x] = Math.min(from - 1, Math.max(0, Math.ceil(((x + 0.5) * from) / to) - 1));
    return map;
}

function hexColor(hex: string): [number, number, number] {
    const value = /^#[0-9a-fA-F]{6}$/.test(hex) ? hex : '#888888';
    return [parseInt(value.slice(1, 3), 16), parseInt(value.slice(3, 5), 16), parseInt(value.slice(5, 7), 16)];
}

interface Painter {
    tops: MaskTops;
    out: ImageData;
    ctx: CanvasRenderingContext2D;
    colors: [number, number, number][];
    alpha: number;
    hidden: Set<number>;
    fileOf: Map<number, MaskFile>;
    url: (file: MaskFile) => string;
    signal: AbortSignal;
    /** Every read of the field's files, loading and reading again, six at a time (rule 10.6). */
    reads: MaskReadQueue<MaskFile>;
    /** The masks' work, one step at a time: what changes `tops` never runs beside another such step. */
    chain: Promise<void>;
}

function paint(painter: Painter, box: PixelBox | null): void {
    if (!box) return;
    const { tops, out, colors, alpha } = painter;
    const data = out.data;
    for (let y = box.y0; y <= box.y1; y++) {
        for (let x = box.x0; x <= box.x1; x++) {
            const pixel = y * tops.width + x;
            const top = tops.top[pixel];
            const o = pixel * 4;
            if (top === 0) {
                data[o] = data[o + 1] = data[o + 2] = data[o + 3] = 0;
            } else {
                const [r, g, b] = colors[top - 1];
                data[o] = r;
                data[o + 1] = g;
                data[o + 2] = b;
                data[o + 3] = alpha;
            }
        }
    }
    painter.ctx.putImageData(out, 0, 0, box.x0, box.y0, box.x1 - box.x0 + 1, box.y1 - box.y0 + 1);
}

/** Mask `index`, read from its decoded picture, arrives on the field's pixels (rule 4.4's step). */
function arrive(painter: Painter, index: number, element: unknown, picture: MaskPicture, measured: Measure): void {
    const { tops } = painter;
    const { width: W, height: H } = tops;
    if (measured.x1 < 0) return;  // nothing inside: listed, nothing to draw
    const columns = nearest(picture.width, W);
    const rows = nearest(picture.height, H);
    let x0 = 0, x1 = W - 1, y0 = 0, y1 = H - 1;
    while (x0 < W && columns[x0] < measured.x0) x0++;
    while (x1 >= 0 && columns[x1] > measured.x1) x1--;
    while (y0 < H && rows[y0] < measured.y0) y0++;
    while (y1 >= 0 && rows[y1] > measured.y1) y1--;
    if (x0 > x1 || y0 > y1) return;  // too thin to reach a pixel of the image
    const value = maskPixelValue(element);
    const { pixels } = picture;
    const boxWidth = x1 - x0 + 1;
    const inside = new Uint8Array(boxWidth * (y1 - y0 + 1));
    for (let y = y0; y <= y1; y++) {
        const source = rows[y] * picture.width;
        const row = (y - y0) * boxWidth - x0;
        for (let x = x0; x <= x1; x++) {
            const p = (source + columns[x]) * 4;
            if (pixels[p + 3] === 0) continue;
            if (value === null ? (pixels[p] | pixels[p + 1] | pixels[p + 2]) !== 0 : pixels[p] === value) inside[row + x] = 1;
        }
    }
    const share = measured.inside / (picture.width * picture.height);
    paint(painter, tops.arrive(index, measured.count, { x0, y0, x1, y1 }, inside, share));
}

/** Read a file and let the given masks of it arrive, one at a time with the page answering between them. */
async function readAndArrive(
    painter: Painter,
    file: MaskFile,
    indices: number[],
    elements: readonly unknown[],
    cache?: RequestCache,
): Promise<void> {
    const picture = await decodeMaskPicture(await fetchMask(painter.url(file), painter.signal, cache));
    const done = painter.chain.then(async () => {
        const measured = measure(picture, indices.map(index => maskPixelValue(elements[index]) ?? null));
        await yieldToPage();
        for (const index of indices) {
            if (painter.signal.aborted) return;
            arrive(painter, index, elements[index], picture, measured.get(maskPixelValue(elements[index]) ?? null) as Measure);
            await yieldToPage();
        }
    });
    painter.chain = done.catch(() => undefined);
    await done;
}

interface Props {
    sampleId: number;
    versionId?: number;
    fieldName: string;
    /** The field's list: a masks list, or a box field whose boxes may name masks (`boxes`). */
    elements: readonly unknown[];
    boxes?: boolean;
    imageSize: { width: number; height: number };
    /** Each element's colour (#rrggbb), in list order. */
    colors: readonly string[];
    opacity: number;
    hiddenIndices?: Set<number>;
    /** The list positions whose file could not be loaded, each time one more fails. */
    onFailures?: (fieldName: string, failed: number[]) => void;
    /** Hands up the field's lookup for hover: the mask on top under a pointer (list position), or -1. */
    registerLookup?: (fieldName: string, lookup: ((clientX: number, clientY: number) => number) | null) => void;
}

/**
 * One field's masks in the sample view, in ONE canvas of the image's natural size (contract g13, rule 4.4): each file
 * asked for once, decoded once and let go; each pixel takes the mask on top by rule 4.3's order, so the picture is the
 * same whatever order the files arrive in. The canvas takes no pointer: hover is read on the image's container through
 * `registerLookup`. Hiding a mask reads again only the masks whose boxes meet its own. Every read, loading or reading
 * again, takes its turn in one queue of six (MaskReadQueue): a read holds its decoded picture until its masks are
 * painted, so at most six pictures are held at any moment.
 */
export function MasksRenderer({
    sampleId,
    versionId,
    fieldName,
    elements,
    boxes = false,
    imageSize,
    colors,
    opacity,
    hiddenIndices,
    onFailures,
    registerLookup,
}: Props) {
    const canvasRef = useRef<HTMLCanvasElement>(null);
    const painterRef = useRef<Painter | null>(null);
    const elementsKey = JSON.stringify(elements);
    const colorsKey = colors.join(',');
    const hiddenKey = hiddenIndices ? [...hiddenIndices].sort((a, b) => a - b).join(',') : '';
    // The latest of each, for the run that starts when the list or the image changes.
    const latest = useRef({ colors, opacity, hiddenKey, onFailures, registerLookup });
    useEffect(() => {
        latest.current = { colors, opacity, hiddenKey, onFailures, registerLookup };
    });
    const { width: W, height: H } = imageSize;

    useEffect(() => {
        const canvas = canvasRef.current;
        const list = JSON.parse(elementsKey) as unknown[];
        if (!canvas || W === 0 || H === 0) return;
        canvas.width = W;
        canvas.height = H;
        const ctx = canvas.getContext('2d');
        if (!ctx) return;
        const controller = new AbortController();
        const problems = maskProblems(list, boxes);
        const files = maskFiles(list, problems);
        const hidden = new Set(latest.current.hiddenKey ? latest.current.hiddenKey.split(',').map(Number) : []);
        const tops = new MaskTops(W, H, list.length);
        for (const index of hidden) tops.hide(index);
        const painter: Painter = {
            tops,
            out: ctx.createImageData(W, H),
            ctx,
            colors: latest.current.colors.map(hexColor),
            alpha: Math.round(latest.current.opacity * 255),
            hidden,
            fileOf: new Map(files.flatMap(file => file.elements.map(index => [index, file] as const))),
            url: file => maskElementUrl(sampleId, fieldName, file.address, versionId),
            signal: controller.signal,
            reads: new MaskReadQueue<MaskFile>(({ file, indices, again }) =>
                readAndArrive(painter, file, indices, list, again ? 'force-cache' : undefined)),
            chain: Promise.resolve(),
        };
        painterRef.current = painter;
        const failed = new Set<number>();
        latest.current.onFailures?.(fieldName, []);
        latest.current.registerLookup?.(fieldName, (clientX, clientY) => {
            const rect = canvas.getBoundingClientRect();
            const scale = Math.min(rect.width / W, rect.height / H);
            const x = Math.floor((clientX - rect.left - (rect.width - W * scale) / 2) / scale);
            const y = Math.floor((clientY - rect.top - (rect.height - H * scale) / 2) / scale);
            return x < 0 || y < 0 || x >= W || y >= H ? -1 : tops.topAt(y * W + x);
        });

        void (async () => {
            // A packed mask is drawn only where the page reads its picture's numbers exactly (rule 1.3); the check is
            // made (once a page load) when there is one.
            const packed = files.some(file => file.elements.some(index => maskPixelValue(list[index]) !== null));
            const exact = packed ? await maskSelfCheck() : true;
            if (controller.signal.aborted) return;
            for (const file of files) {
                const indices = file.elements.filter(index => exact || maskPixelValue(list[index]) === null);
                if (indices.length === 0) continue;
                painter.reads.request(file, indices).catch(() => {
                    if (controller.signal.aborted) return;
                    for (const index of indices) failed.add(index);
                    latest.current.onFailures?.(fieldName, [...failed].sort((a, b) => a - b));
                });
            }
        })();

        return () => {
            controller.abort();
            painter.reads.close(controller.signal.reason);
            painterRef.current = null;
            latest.current.registerLookup?.(fieldName, null);
            ctx.clearRect(0, 0, canvas.width, canvas.height);
        };
    }, [sampleId, versionId, fieldName, elementsKey, boxes, W, H]);

    // Colours and opacity: painted again from which mask is on top, nothing read again.
    useEffect(() => {
        const painter = painterRef.current;
        if (!painter) return;
        const next = colorsKey.split(',').map(hexColor);
        const alpha = Math.round(opacity * 255);
        if (alpha === painter.alpha && next.every((c, i) => c.join() === painter.colors[i]?.join())) return;
        painter.colors = next;
        painter.alpha = alpha;
        paint(painter, { x0: 0, y0: 0, x1: painter.tops.width - 1, y1: painter.tops.height - 1 });
    }, [colorsKey, opacity]);

    // Hiding one mask: its pixels go to the masks under it, read again (from the browser's kept answer) only where
    // their boxes meet its own. Showing it again is its arrival again.
    useEffect(() => {
        const painter = painterRef.current;
        if (!painter) return;
        const wanted = new Set(hiddenKey ? hiddenKey.split(',').map(Number) : []);
        // Each a step of the chain, which checks the wish again when it runs: a mask hidden and shown again before its
        // step ran is left as it is.
        const step = (change: () => void) => {
            painter.chain = painter.chain.then(change).catch(() => undefined);
        };
        // A read again takes its turn among the field's reads; a file already waiting takes these masks too.
        const reread = (file: MaskFile, indices: number[]) => {
            painter.reads.request(file, indices, true).catch(() => undefined);
        };
        for (const index of [...painter.hidden]) {
            if (wanted.has(index)) continue;
            painter.hidden.delete(index);
            step(() => {
                if (painter.hidden.has(index)) return;
                painter.tops.show(index);
                const file = painter.fileOf.get(index);
                if (file && painter.tops.box(index)) reread(file, [index]);
            });
        }
        for (const index of wanted) {
            if (painter.hidden.has(index)) continue;
            painter.hidden.add(index);
            step(() => {
                if (!painter.hidden.has(index)) return;
                const meeting = painter.tops.meeting(index);
                paint(painter, painter.tops.hide(index));
                const byFile = new Map<MaskFile, number[]>();
                for (const other of meeting) {
                    const file = painter.fileOf.get(other);
                    if (file) byFile.set(file, [...(byFile.get(file) ?? []), other]);
                }
                for (const [file, indices] of byFile) reread(file, indices);
            });
        }
    }, [hiddenKey, elementsKey]);

    return (
        <canvas
            ref={canvasRef}
            data-testid={`masks-canvas-${fieldName}`}
            className="absolute inset-0 w-full h-full pointer-events-none"
            style={{ objectFit: 'contain', objectPosition: 'center', imageRendering: 'pixelated' }}
        />
    );
}
