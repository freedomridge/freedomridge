import { test, expect } from '@playwright/test';
import { drawAll, mock } from './masks-list-build-sizes-helpers';

// 1, 40 and 100 masks of 1600 by 1200 on one image, all drawn in one canvas (contract g13, rules 4.4 and 9.9), the
// builder's own test. The timing of the page's main thread with 100 is in masks-build-long-tasks.fits.spec.ts.

for (const count of [1, 40, 100]) {
    test(`${count} masks of an image are all drawn, in one canvas`, async ({ page }) => {
        test.setTimeout(120_000);
        await mock(page, count);
        await drawAll(page, count);
        await expect(page.getByRole('dialog').locator('canvas')).toHaveCount(1);
    });
}
