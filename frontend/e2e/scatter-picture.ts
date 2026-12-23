import type { Locator, Page } from '@playwright/test';

/** The colours of the embeddings scatter's picture around each place (px from the canvas's top-left corner): the 3 by 3
 * pixels at it, each as [red, green, blue].
 *
 * Read from a screenshot of the canvas: the scatter is drawn with WebGL (or with Canvas 2D where there is none), and a
 * WebGL canvas has no 2D context to read pixels from. Nine pixels, because a point is 2 px wide: it covers one of them
 * whole wherever it falls between pixels, and the Canvas 2D drawing softens the ones it covers in part. */
export async function scatterColours(page: Page, canvas: Locator, places: number[][]): Promise<number[][][]> {
    const png = (await canvas.screenshot()).toString('base64');
    return page.evaluate(async ({ png, places }) => {
        const image = new Image();
        image.src = `data:image/png;base64,${png}`;
        await image.decode();
        const copy = document.createElement('canvas');
        copy.width = image.width;
        copy.height = image.height;
        const context = copy.getContext('2d')!;
        context.drawImage(image, 0, 0);
        return places.map(([x, y]) => {
            const block = context.getImageData(Math.round(x) - 1, Math.round(y) - 1, 3, 3).data;
            return Array.from({ length: 9 }, (_, i) => Array.from(block.slice(i * 4, i * 4 + 3)));
        });
    }, { png, places });
}
