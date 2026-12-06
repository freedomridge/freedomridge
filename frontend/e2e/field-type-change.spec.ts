// A type change by hand keeps the rule for what is stored (contract g15, pull request B, rule 1.12), as the page meets
// it: Dataset Settings, Fields, the field's declared type, Save. A stored value that neither fits the new type nor
// converts refuses the change (422, `type_change_refused`) and nothing changes; texts that convert are numbers
// afterwards. Written from the contract, not from the code.
//
// Read this way where the contract leaves it open: it pins no wording for the page, so the page is asked to show the
// refusal's own `detail` (read from the PATCH's answer) somewhere in the dialog; "the type stays" is the schema's
// declared type afterwards; a change that converts answers 2xx, the type control shows the new type, and every value
// is a JSON number read back through the API. The datasets are small (a few samples), so the change is done in the
// request, not by a job.
import { test, expect, type Locator, type Page } from '@playwright/test';
import { adminLogin, apiFetch } from './api';
import { AUTH_STATE, expectTotal } from './helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'wait' });
});

async function withCodes(codes: unknown[], run: (datasetId: number) => Promise<void>) {
    const cookie = await adminLogin();
    const dataset = await apiFetch(cookie, '/datasets', {
        method: 'POST', body: JSON.stringify({ name: `e2e-type-change-${Date.now()}` }),
    });
    try {
        await apiFetch(cookie, `/datasets/${dataset.id}/samples`, {
            method: 'POST', body: JSON.stringify({ samples: codes.map((code, k) => ({
                filepath: `s3://type-change/${k}.jpg`, metadata: { code },
            })) }),
        });
        await run(dataset.id);
    } finally {
        await apiFetch(cookie, `/datasets/${dataset.id}`, { method: 'DELETE' });
    }
}

async function openFields(page: Page, datasetId: number, total: number) {
    await page.goto(`/datasets/${datasetId}`);
    await expectTotal(page, total);
    await page.getByRole('button', { name: 'Dataset Settings', exact: true }).click();
    const dialog = page.getByRole('dialog');
    const tab = dialog.getByRole('button', { name: 'Fields', exact: true });
    await expect(tab).toBeVisible();
    await tab.click();
    return dialog;
}

async function declaredType(datasetId: number): Promise<string> {
    const schema = await apiFetch(await adminLogin(), `/datasets/${datasetId}/schema`);
    return schema.find((field: { name: string }) => field.name === 'code').declared_type;
}

async function saveAsNumber(page: Page, dialog: Locator) {
    const select = dialog.getByLabel('Declared type for code');
    await expect(select).toHaveValue('string');
    await select.selectOption('number');
    const answered = page.waitForResponse(response => response.url().endsWith('/fields/code/type')
        && response.request().method() === 'PATCH');
    await dialog.getByRole('button', { name: 'Save type for code' }).click();
    return { select, response: await answered };
}

test('a type change the rule refuses shows the refusal and the field keeps its type', async ({ page }) => {
    await withCodes(['4', 'cheap', 7], async datasetId => {
        const dialog = await openFields(page, datasetId, 3);
        const { response } = await saveAsNumber(page, dialog);
        expect(response.status()).toBe(422);
        const body = await response.json();
        expect(body.code).toBe('type_change_refused');
        expect(typeof body.detail).toBe('string');
        await expect(dialog).toContainText(body.detail);
        expect(await declaredType(datasetId)).toBe('string');
    });
});

test('a type change whose texts all convert ends with the new type and the values as numbers', async ({ page }) => {
    await withCodes(['4', '4.50', 7], async datasetId => {
        const dialog = await openFields(page, datasetId, 3);
        const { select, response } = await saveAsNumber(page, dialog);
        expect(response.ok()).toBeTruthy();
        await expect(select).toHaveValue('number');
        expect(await declaredType(datasetId)).toBe('number');
        const samples = await apiFetch(await adminLogin(), `/datasets/${datasetId}/samples/query`, {
            method: 'POST', body: JSON.stringify({ limit: 10 }),
        });
        const codes = samples.items.map((sample: { metadata: { code: unknown } }) => sample.metadata.code);
        expect(codes.map((code: unknown) => typeof code)).toEqual(['number', 'number', 'number']);
        expect((codes as number[]).slice().sort((a, b) => a - b)).toEqual([4, 4.5, 7]);
    });
});
