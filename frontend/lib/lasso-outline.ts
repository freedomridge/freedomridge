// A lasso's outline on the 2D map, in canvas px: whether it is a lasso at all, and what is inside it. (A lasso on the
// 3D view is a cut, with its own test of the same kind: lib/scatter-camera.ts.)

export interface OutlinePoint { x: number; y: number }

/** Whether the outline goes around anything. That takes three different points: fewer is a click, also a Shift+Click
 * that slipped by a pixel and came back, which leaves an outline of three points that is back where it began. */
export function goesAround(outline: ReadonlyArray<OutlinePoint>): boolean {
    const different = new Set<string>();
    for (const { x, y } of outline) {
        different.add(`${x},${y}`);
        if (different.size >= 3) return true;
    }
    return false;
}

/** Whether (x, y) is inside the outline: inside is what its stroke goes around, however often (the winding number is
 * not 0). That is how the server reads the same outline (the database's ST_Contains for the filter, and the region
 * endpoint), so the points the panel marks and the ones the filter takes agree where the outline crosses itself: the
 * middle of a star drawn in one stroke is inside. */
export function insideOutline(x: number, y: number, outline: ReadonlyArray<OutlinePoint>): boolean {
    let winding = 0;
    for (let i = 0, j = outline.length - 1; i < outline.length; j = i++) {
        // The edge from j to i: counted when it passes the point's height with the point on its left going one way
        // (once around) or on its right going the other (once back).
        const { x: xj, y: yj } = outline[j], { x: xi, y: yi } = outline[i];
        const side = (xi - xj) * (y - yj) - (x - xj) * (yi - yj);
        if (yj <= y && y < yi && side > 0) winding++;
        else if (yi <= y && y < yj && side < 0) winding--;
    }
    return winding !== 0;
}
