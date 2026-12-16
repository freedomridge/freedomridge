import { test, expect } from '@playwright/test';
import { AUTH_STATE } from './helpers';

// Contract g14b, rule 11.3: Settings → Compute Workers says that a worker started with the kind named also computes
// image metrics, and its on-demand section says that on-demand machines take map re-fits only. The words are the
// build's: this holds only that image metrics are named on the page, and that the on-demand section says its
// machines take map re-fits only.
test.use({ storageState: AUTH_STATE });

test('the Compute Workers page names image metrics and says on-demand machines take map re-fits only', async ({ page }) => {
    await page.goto('/settings/workers');
    const onDemand = page.getByTestId('on-demand-workers');
    await expect(onDemand).toBeVisible();
    await expect(page.locator('body')).toContainText(/image metrics/i);
    await expect(onDemand).toContainText(/map re-fits only|only map re-fits/i);
});
