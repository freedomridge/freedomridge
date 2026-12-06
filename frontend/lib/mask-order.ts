// Which mask of a field is on top at each pixel (contract g13, rules 4.3 and 4.4), as plain arrays in and out: no
// browser interface, so the sample view and the grid share it and a test drives it without a page.
//
// The order (rule 4.3): the mask with the smaller count on the 256 by 256 grid is on top; for two with the same count,
// the one with the smaller share of its own picture inside, on its whole decode; for the same share too, the later in
// the list. A mask arrives with its count, and its share when the caller has it. It takes each pixel where it is
// inside and comes before the mask there, so the picture is the same whatever order the masks arrive in, and a pixel
// only ever changes to a mask before the one it had: never back. Where two masks of the same count both claim a pixel
// and a share is not known yet, the pixel keeps what it has and WAITS until both are given; it is never painted with
// one first and corrected after.

/** A rectangle of pixels, its corners included. */
export interface PixelBox {
    x0: number;
    y0: number;
    x1: number;
    y1: number;
}

type TopArray = Uint8Array | Uint16Array | Uint32Array;

/** The source pixel each pixel takes when a picture of `from` pixels is stretched to `to` (the one whose span holds the
 * pixel's centre, a tie going to the lower: as an unsmoothed drawImage does), one axis at a time. */
export function nearestPixels(from: number, to: number): Int32Array {
    const map = new Int32Array(to);
    for (let x = 0; x < to; x++) map[x] = Math.min(from - 1, Math.max(0, Math.ceil(((x + 0.5) * from) / to) - 1));
    return map;
}

export class MaskTops {
    readonly width: number;
    readonly height: number;
    /** For each pixel, the list position + 1 of the mask on top there; 0 for none. */
    readonly top: TopArray;
    private readonly counts: Float64Array;
    private readonly shares: Float64Array;
    private readonly boxes: Int32Array;
    private readonly arrived: Uint8Array;
    private readonly hidden: Uint8Array;
    /** Pixels whose order waits for a share: the masks that claim it and are not yet known to come after its top. */
    private readonly waiting = new Map<number, number[]>();
    private dirty: PixelBox | null = null;

    constructor(width: number, height: number, masks: number) {
        this.width = width;
        this.height = height;
        const size = width * height;
        this.top = masks < 0xff ? new Uint8Array(size) : masks < 0xffff ? new Uint16Array(size) : new Uint32Array(size);
        this.counts = new Float64Array(masks).fill(NaN);
        this.shares = new Float64Array(masks).fill(NaN);
        this.boxes = new Int32Array(masks * 4).fill(-1);
        this.arrived = new Uint8Array(masks);
        this.hidden = new Uint8Array(masks);
    }

    /** Whether mask `a` comes before (lies on) mask `b`; null while that waits for a share. */
    before(a: number, b: number): boolean | null {
        const ca = this.counts[a], cb = this.counts[b];
        if (ca !== cb) return ca < cb;
        const sa = this.shares[a], sb = this.shares[b];
        if (Number.isNaN(sa) || Number.isNaN(sb)) return null;
        return sa !== sb ? sa < sb : a > b;
    }

    /** The mask on top at a pixel (its list position), or -1. */
    topAt(pixel: number): number {
        return this.top[pixel] - 1;
    }

    /** Whether any pixel waits for a share. */
    get waits(): boolean {
        return this.waiting.size > 0;
    }

    /** The masks a waiting pixel waits on: those of its claimants and its top whose share is not known yet. */
    unknownShares(): number[] {
        const found = new Set<number>();
        for (const [pixel, claims] of this.waiting) {
            for (const index of [this.top[pixel] - 1, ...claims]) {
                if (index >= 0 && Number.isNaN(this.shares[index])) found.add(index);
            }
        }
        return [...found].sort((a, b) => a - b);
    }

    /** The box of an arrived mask on the pixel grid, or null. */
    box(index: number): PixelBox | null {
        const b = this.boxes;
        return b[index * 4] < 0 ? null : { x0: b[index * 4], y0: b[index * 4 + 1], x1: b[index * 4 + 2], y1: b[index * 4 + 3] };
    }

    /**
     * Mask `index` arrives: `inside` holds, row by row over `box`, a value other than 0 at each pixel it covers. It takes
     * every pixel where it comes before the mask there. Answers the box of the pixels that changed, or null. A hidden
     * mask is recorded and takes nothing; a mask that arrives again (to fill pixels a hidden one left) changes only
     * what it now comes before.
     */
    arrive(index: number, count: number, box: PixelBox, inside: ArrayLike<number>, share?: number): PixelBox | null {
        this.counts[index] = count;
        if (share !== undefined) this.shares[index] = share;
        this.boxes.set([box.x0, box.y0, box.x1, box.y1], index * 4);
        this.arrived[index] = 1;
        this.dirty = null;
        if (this.hidden[index]) return null;
        const { top, counts, shares, width } = this;
        const own = index + 1;
        const boxWidth = box.x1 - box.x0 + 1;
        const ownShare = shares[index];
        for (let y = box.y0; y <= box.y1; y++) {
            const row = (y - box.y0) * boxWidth - box.x0;
            for (let x = box.x0; x <= box.x1; x++) {
                if (!inside[row + x]) continue;
                const pixel = y * width + x;
                const there = top[pixel] - 1;
                if (there === index) continue;
                let takes: boolean | null;
                if (there < 0) {
                    takes = true;
                } else if (count !== counts[there]) {
                    takes = count < counts[there];
                } else {
                    const thereShare = shares[there];
                    takes = Number.isNaN(ownShare) || Number.isNaN(thereShare) ? null
                        : ownShare !== thereShare ? ownShare < thereShare : index > there;
                }
                if (takes === true) {
                    top[pixel] = own;
                    this.mark(x, y);
                    if (this.waiting.has(pixel)) this.resolve(pixel);
                } else if (takes === null) {
                    this.wait(pixel, index);
                }
            }
        }
        return this.dirty;
    }

    /** Mask `index`'s share on its whole decode is known: the pixels that waited for it are decided. Answers the box of
     * the pixels that changed, or null. */
    giveShare(index: number, share: number): PixelBox | null {
        this.shares[index] = share;
        this.dirty = null;
        for (const [pixel, claims] of [...this.waiting]) {
            if (this.top[pixel] - 1 === index || claims.includes(index)) this.resolve(pixel);
        }
        return this.dirty;
    }

    /**
     * Hide mask `index`: the pixels it had are left empty, to be filled again by the masks `meeting` names arriving
     * again (only those can be inside there). Answers the box of the pixels that changed, or null.
     */
    hide(index: number): PixelBox | null {
        this.hidden[index] = 1;
        this.dirty = null;
        const box = this.box(index);
        if (!box) return null;
        const own = index + 1;
        for (let y = box.y0; y <= box.y1; y++) {
            for (let x = box.x0; x <= box.x1; x++) {
                const pixel = y * this.width + x;
                const claims = this.waiting.get(pixel);
                if (this.top[pixel] === own) {
                    this.top[pixel] = 0;
                    this.waiting.delete(pixel);
                    this.mark(x, y);
                } else if (claims?.includes(index)) {
                    this.unwait(pixel, claims, index);
                }
            }
        }
        return this.dirty;
    }

    /** Show a hidden mask again: it takes its pixels when it arrives again. */
    show(index: number): void {
        this.hidden[index] = 0;
    }

    isHidden(index: number): boolean {
        return this.hidden[index] === 1;
    }

    /** The arrived masks that are not hidden and whose boxes meet mask `index`'s: the ones to read again when it is
     * hidden. */
    meeting(index: number): number[] {
        const box = this.box(index);
        if (!box) return [];
        const found: number[] = [];
        for (let other = 0; other < this.arrived.length; other++) {
            if (other === index || !this.arrived[other] || this.hidden[other]) continue;
            const b = this.box(other) as PixelBox;
            if (b.x0 <= box.x1 && box.x0 <= b.x1 && b.y0 <= box.y1 && box.y0 <= b.y1) found.push(other);
        }
        return found;
    }

    private mark(x: number, y: number): void {
        const d = this.dirty;
        if (!d) {
            this.dirty = { x0: x, y0: y, x1: x, y1: y };
            return;
        }
        if (x < d.x0) d.x0 = x;
        if (x > d.x1) d.x1 = x;
        if (y < d.y0) d.y0 = y;
        if (y > d.y1) d.y1 = y;
    }

    private wait(pixel: number, index: number): void {
        const claims = this.waiting.get(pixel);
        if (!claims) this.waiting.set(pixel, [index]);
        else if (!claims.includes(index)) claims.push(index);
    }

    private unwait(pixel: number, claims: number[], index: number): void {
        claims.splice(claims.indexOf(index), 1);
        if (claims.length === 0) this.waiting.delete(pixel);
    }

    /** Decide what the shares known now allow at a waiting pixel: a claimant known to come before the top takes it, one
     * known to come after drops out, the rest wait on. */
    private resolve(pixel: number): void {
        const claims = this.waiting.get(pixel);
        if (!claims) return;
        let top = this.top[pixel] - 1;
        let changed = true;
        while (changed) {
            changed = false;
            for (const claim of [...claims]) {
                const order = top < 0 ? true : this.before(claim, top);
                if (order === null) continue;
                claims.splice(claims.indexOf(claim), 1);
                if (order) {
                    top = claim;
                    changed = true;
                }
            }
        }
        if (top + 1 !== this.top[pixel]) {
            this.top[pixel] = top + 1;
            this.mark(pixel % this.width, Math.floor(pixel / this.width));
        }
        if (claims.length === 0) this.waiting.delete(pixel);
    }
}
