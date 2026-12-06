'use client';

import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { maskProblems } from '@/lib/masks-list';

/** A field's masks a cell does not draw, by kind (contract g13, rule 11.3): only final states, never one on its way. */
export interface CellMissing {
    /** Its file could not be loaded, after its last try. */
    failed: number;
    /** Its element cannot be drawn (rule 1.7, known from the list at once). */
    undrawable: number;
    /** Packed, and the page's or the worker's check of itself failed. */
    unchecked: number;
}

/** The hover text of a cell's one mark, in the sample view's words: how many are not drawn, each kind with its count,
 * and where to see why (rule 11.3). */
export function cellMissingText(missing: CellMissing): string {
    const total = missing.failed + missing.undrawable + missing.unchecked;
    const kinds = [
        missing.failed ? `${missing.failed} could not be loaded` : '',
        missing.undrawable ? `${missing.undrawable} cannot be drawn` : '',
        missing.unchecked ? `${missing.unchecked} cannot be read exactly in this browser` : '',
    ].filter(Boolean).join(', ');
    return `${total} ${total === 1 ? 'mask' : 'masks'} not drawn: ${kinds}. Open the sample to see why.`;
}

function rgb(hex: string): [number, number, number] {
    const value = /^#[0-9a-fA-F]{6}$/.test(hex) ? hex : '#888888';
    return [parseInt(value.slice(1, 3), 16), parseInt(value.slice(3, 5), 16), parseInt(value.slice(5, 7), 16)];
}

interface Props {
    sampleId: number;
    versionId?: number;
    fieldName: string;
    elements: readonly unknown[];
    boxes?: boolean;
    /** The cell image's natural size: the thumbnail as the cell shows it. */
    imageSize: { width: number; height: number };
    colors: readonly string[];
    opacity: number;
    /** What of this field the cell does not draw, each time it changes; the cell shows one mark for all its fields. */
    onMissing?: (fieldName: string, missing: CellMissing) => void;
}

// One observer for every cell's canvas (rule 11.5's "on the screen"): each canvas's callback by its element.
let screenObserver: IntersectionObserver | null = null;
const onScreenChange = new WeakMap<Element, (visible: boolean) => void>();

function watchScreen(element: Element, change: (visible: boolean) => void): () => void {
    screenObserver ??= new IntersectionObserver(entries => {
        for (const entry of entries) onScreenChange.get(entry.target)?.(entry.isIntersecting);
    });
    onScreenChange.set(element, change);
    screenObserver.observe(element);
    return () => {
        screenObserver?.unobserve(element);
        onScreenChange.delete(element);
    };
}

/**
 * One field's masks in a grid cell (contract g13, section 5): ONE canvas of the cell picture's size, fitted as the
 * cell's image is, painted by the grid's workers (lib/mask-grid.ts). A mask it does not draw (its file failed, its
 * element cannot be drawn, or it is packed where a check failed) leaves the others drawn, and is told to the cell's
 * one mark (onMissing).
 */
function MasksCellImpl({ sampleId, versionId, fieldName, elements, boxes = false, imageSize, colors, opacity, onMissing }: Props) {
    const canvasRef = useRef<HTMLCanvasElement>(null);
    // Whether the cell meets the grid's visible box (rule 11.5): its masks are asked for before those of cells beyond
    // the screen. Read when a place frees, so a cell scrolled in or out takes its turn as it is then.
    const screen = useRef(false);
    useEffect(() => {
        const canvas = canvasRef.current;
        if (!canvas || typeof IntersectionObserver === 'undefined') {
            screen.current = true;
            return;
        }
        return watchScreen(canvas, visible => {
            screen.current = visible;
        });
    }, []);
    const [missing, setMissing] = useState<{ failed: number[]; unchecked: number[] }>({ failed: [], unchecked: [] });
    const [done, setDone] = useState(false);
    // The list as text, the key of a run: worked out again only when the list itself changes.
    const elementsKey = useMemo(() => JSON.stringify(elements), [elements]);
    // An element that cannot be drawn is known from the list at once (a box without a mask is no mask).
    const undrawable = useMemo(
        () => maskProblems(JSON.parse(elementsKey) as unknown[], boxes).filter(problem => problem !== null).length,
        [elementsKey, boxes],
    );
    const report = useRef(onMissing);
    useEffect(() => {
        report.current = onMissing;
    });
    useEffect(() => {
        report.current?.(fieldName, { failed: missing.failed.length, undrawable, unchecked: missing.unchecked.length });
    }, [fieldName, missing, undrawable]);
    const colorsKey = colors.join(',');
    const { width, height } = imageSize;

    useEffect(() => {
        const canvas = canvasRef.current;
        if (!canvas || width === 0 || height === 0) return;
        canvas.width = width;
        canvas.height = height;
        const context = canvas.getContext('2d');
        if (!context) return;
        // A new run of the cell starts with nothing missing, and not done.
        setMissing({ failed: [], unchecked: [] });
        setDone(false);
        // The grid's workers and queue load with the first cell that draws masks (they start workers: not at import).
        let run: { stop: () => void } | null = null;
        let gone = false;
        void import('@/lib/mask-grid').then(({ drawCellMasks }) => {
            if (gone) return;
            run = drawCellMasks({
                sampleId,
                versionId,
                field: fieldName,
                elements: JSON.parse(elementsKey) as unknown[],
                boxes,
                width,
                height,
                colors: colorsKey.split(',').map(rgb),
                alpha: Math.round(opacity * 255),
                priority: () => (screen.current ? 0 : 1),
                onPaint: (box, pixels) => {
                    // The worker's buffer, handed over: put on the canvas as it is, no copy.
                    const piece = new ImageData(pixels as Uint8ClampedArray<ArrayBuffer>, box.x1 - box.x0 + 1, box.y1 - box.y0 + 1);
                    context.putImageData(piece, box.x0, box.y0);
                },
                onMissing: setMissing,
                onDone: () => setDone(true),
            });
        });
        return () => {
            gone = true;
            run?.stop();
            context.clearRect(0, 0, canvas.width, canvas.height);
        };
    }, [sampleId, versionId, fieldName, elementsKey, boxes, width, height, colorsKey, opacity]);

    return (
        <canvas
            ref={canvasRef}
            data-testid={`masks-canvas-${fieldName}`}
            // Whether every file of the cell has been read (drawn, or failed and marked): for a reader or a test.
            data-masks={done ? 'done' : 'loading'}
            className="absolute inset-0 w-full h-full pointer-events-none"
            style={{ objectFit: 'contain', objectPosition: 'center', imageRendering: 'pixelated' }}
        />
    );
}

/** A cell's field draws again only when what it shows changes: the grid re-renders its cells as it scrolls, and a field
 * whose list, picture, colours and opacity are the same has nothing to do (the colours come as a new array each time). */
export const MasksCell = memo(MasksCellImpl, (a, b) =>
    a.sampleId === b.sampleId && a.versionId === b.versionId && a.fieldName === b.fieldName && a.elements === b.elements
    && a.boxes === b.boxes && a.imageSize.width === b.imageSize.width && a.imageSize.height === b.imageSize.height
    && a.opacity === b.opacity && a.onMissing === b.onMissing
    && a.colors.length === b.colors.length && a.colors.every((colour, i) => colour === b.colors[i]));
