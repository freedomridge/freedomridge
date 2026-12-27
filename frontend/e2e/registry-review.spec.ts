import { test, expect, type Page } from '@playwright/test';
import { adminLogin, apiFetch, promoteField } from './api';
import { AUTH_STATE, expectTotal, expandField, fulfillFieldStats } from './helpers';
import { scatterColours } from './scatter-picture';
import { plantMetadata } from './stored-values';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'wait' });
});

async function withColors(run: (datasetId: number) => Promise<void>) {
    const cookie = await adminLogin();
    const dataset = await apiFetch(cookie, '/datasets', {
        method: 'POST', body: JSON.stringify({ name: `e2e-review-registry-${Date.now()}` }),
    });
    try {
        await apiFetch(cookie, `/datasets/${dataset.id}/samples`, {
            method: 'POST', body: JSON.stringify({ samples: ['red', 'reddish', 'infrared', 'blue', 'green'].map(color => ({
                filepath: `s3://registry-review/${color}.jpg`, metadata: { color },
            })) }),
        });
        await run(dataset.id);
    } finally {
        await apiFetch(cookie, `/datasets/${dataset.id}`, { method: 'DELETE' });
    }
}

async function incompleteColorPreview(page: Page, datasetId: number, values: string[], fieldType = 'string') {
    for (const endpoint of ['field-stats', 'schema']) {
        // An error passes through as is: a filtered, expanded field's own request can still be in
        // flight when the test deletes the dataset (404 {detail}).
        await page.route(`**/api/datasets/${datasetId}/${endpoint}**`, route => fulfillFieldStats(route, field => field.name === 'color'
            ? { ...field, type: fieldType, declared_type: 'string', values, values_complete: false }
            : field));
    }
}

test('incomplete categorical sidebar selections stay exact and support multiple values', async ({ page }) => {
    await withColors(async datasetId => {
        await incompleteColorPreview(page, datasetId, ['red', 'blue']);
        await page.goto(`/datasets/${datasetId}`);
        await expectTotal(page, 5);
        await expandField(page, 'color');
        const picker = page.getByTestId('panel-filters').getByPlaceholder(/color/i);
        await picker.fill('red');
        await page.locator('[data-searchable-dropdown]').getByText('red', { exact: true }).click();
        await page.getByTestId('apply-filters').click();
        await expectTotal(page, 1);
        await page.getByRole('button', { name: 'Clear All' }).click();
        await expectTotal(page, 5);
        await picker.fill('red');
        await page.locator('[data-searchable-dropdown]').getByText('red', { exact: true }).click();
        await picker.fill('blue');
        await page.locator('[data-searchable-dropdown]').getByText('blue', { exact: true }).click();
        await page.getByTestId('apply-filters').click();
        await expectTotal(page, 2);
    });
});

for (const operator of ['=', 'in']) {
    test(`cacheless query-builder strings offer server-backed ${operator} selections`, async ({ page }) => {
        await withColors(async datasetId => {
            await incompleteColorPreview(page, datasetId, []);
            await page.goto(`/datasets/${datasetId}`);
            await expectTotal(page, 5);
            await page.getByRole('button', { name: 'Add Filter' }).click();
            await page.getByPlaceholder('Search fields to filter by...').fill('color');
            await page.locator('[data-radix-popper-content-wrapper]').getByRole('button', { name: /^color/i }).first().click();
            const editor = page.locator('[data-radix-popper-content-wrapper]');
            const operators = editor.locator('select').nth(1);
            await expect(operators.locator(`option[value="${operator}"]`)).toHaveCount(1);
            await operators.selectOption(operator);
            const picker = editor.getByPlaceholder(operator === 'in' ? '+ color' : 'Select color...', { exact: true });
            await expect(picker).toBeVisible();
            await picker.fill('red');
            await page.locator('[data-searchable-dropdown]').getByText('red', { exact: true }).click();
            await editor.getByRole('button', { name: 'Apply', exact: true }).click();
            await expectTotal(page, 1);
        });
    });
}

test('query-builder contains keeps the typed substring rather than picking an exact value', async ({ page }) => {
    await withColors(async datasetId => {
        await incompleteColorPreview(page, datasetId, []);
        await page.goto(`/datasets/${datasetId}`);
        await expectTotal(page, 5);
        await page.getByRole('button', { name: 'Add Filter' }).click();
        await page.getByPlaceholder('Search fields to filter by...').fill('color');
        await page.locator('[data-radix-popper-content-wrapper]').getByRole('button', { name: /^color/i }).first().click();
        const editor = page.locator('[data-radix-popper-content-wrapper]');
        await editor.locator('select').nth(1).selectOption('contains');
        await editor.getByPlaceholder('Value...', { exact: true }).fill('red');
        await editor.getByRole('button', { name: 'Apply', exact: true }).click();
        await expectTotal(page, 3);
    });
});

for (const failure of ['network', 'http']) {
    test(`a ${failure} value-search failure is not presented as a timeout or exhaustive no-match result`, async ({ page }) => {
        await withColors(async datasetId => {
            await incompleteColorPreview(page, datasetId, ['red']);
            await page.route(`**/fields/color/autocomplete`, route => failure === 'network'
                ? route.abort() : route.fulfill({ status: 500, json: { detail: 'Search unavailable' } }));
            await page.goto(`/datasets/${datasetId}`);
            await expectTotal(page, 5);
            await expandField(page, 'color');
            await page.getByTestId('panel-filters').getByPlaceholder(/color/i).fill('missing-from-preview');
            const dropdown = page.locator('[data-searchable-dropdown]');
            await expect(dropdown.getByTestId('autocomplete-search-failed')).toBeVisible();
            await expect(dropdown.getByText('No matches', { exact: true })).toHaveCount(0);
        });
    });
}

test('value-search typing is debounced and changing the query cancels an in-flight request', async ({ page }) => {
    await withColors(async datasetId => {
        await incompleteColorPreview(page, datasetId, ['green']);
        const requested: string[] = [];
        const aborted: string[] = [];
        let releaseSlow = () => {};
        const slow = new Promise<void>(resolve => { releaseSlow = resolve; });
        page.on('requestfailed', request => {
            if (request.url().endsWith('/fields/color/autocomplete')) aborted.push(request.postDataJSON().q);
        });
        await page.route(`**/fields/color/autocomplete`, async route => {
            const query = route.request().postDataJSON().q;
            requested.push(query);
            if (query === 'red') await slow;
            await route.fulfill({ json: { values: [{ value: query, count: 1 }], exhaustive: true } }).catch(() => {});
        });
        try {
            await page.goto(`/datasets/${datasetId}`);
            await expectTotal(page, 5);
            await expandField(page, 'color');
            const picker = page.getByTestId('panel-filters').getByPlaceholder(/color/i);
            await picker.pressSequentially('red', { delay: 40 });
            await expect.poll(() => requested).toEqual(['red']);
            await picker.fill('blue');
            await expect.poll(() => aborted).toContain('red');
            await expect(page.locator('[data-searchable-dropdown]').getByText('blue', { exact: true })).toBeVisible();
            expect(requested).toEqual(['red', 'blue']);
        } finally {
            releaseSlow();
        }
    });
});

test('changing draft filters restarts a pending value search instead of leaving a stuck spinner', async ({ page }) => {
    test.setTimeout(180_000);  // up to 120 s of it for the wait below, the usual 60 s for the rest
    await withColors(async datasetId => {
        // media_type shows checkboxes only once its values are known complete. On a new dataset, two
        // sidebar requests at once (the dev server mounts the page twice) can leave the page's answer
        // incomplete, a search box instead: ask first, so the page's requests read the cached answer.
        //
        // The wait is for the values as well, because of a known fault of the SERVER, not of this test: after a new
        // dataset's first upload, /field-stats can answer that media_type's list is complete and EMPTY, for some
        // seconds, until the dataset's next statistics run. (A run that measured the dataset while it was still empty
        // keeps its empty list as complete.) A page opened then draws no checkbox and doesn't ask again. This wait is
        // why the test doesn't fail by that fault; once the server is mended, `values_complete` alone is enough here.
        // The 120 s are a ceiling for that next run on a busy server; the failure shows the last answer.
        const cookie = await adminLogin();
        const sidebarFilter = { logic: 'AND', filters: [{ field: 'media_type', operator: '!=', value: 'object' }] };
        await expect.poll(async () => {
            const fields = await apiFetch(cookie, `/datasets/${datasetId}/field-stats`, {
                method: 'POST', body: JSON.stringify({ filters: sidebarFilter }),
            });
            return fields.find((field: { name: string }) => field.name === 'media_type');
        }, { timeout: 120_000, message: "/field-stats never gave media_type's complete list of what the dataset holds" })
            .toMatchObject({ values: ['image'], values_complete: true });
        await incompleteColorPreview(page, datasetId, ['red'], 'enum');
        let requests = 0;
        await page.route(`**/fields/color/autocomplete`, async route => {
            requests += 1;
            if (requests === 1) await new Promise(resolve => setTimeout(resolve, 1500));
            await route.fulfill({ json: { values: [{ value: 'blue', count: 1 }], exhaustive: true } }).catch(() => {});
        });
        await page.goto(`/datasets/${datasetId}`);
        await expectTotal(page, 5);
        const sidebar = page.getByTestId('panel-filters');
        await expandField(page, 'media_type');
        await expandField(page, 'color');
        await sidebar.getByRole('checkbox', { name: 'image', exact: true }).check();
        const picker = sidebar.getByPlaceholder(/color/i);
        await picker.click();
        await page.locator('[data-searchable-dropdown]').getByText('red', { exact: true }).click();
        await picker.fill('blue');
        await expect.poll(() => requests).toBe(1);
        await sidebar.getByRole('checkbox', { name: 'image', exact: true }).press('Space');
        await expect.poll(() => requests).toBe(2);
        await expect(page.locator('[data-searchable-dropdown]').getByText('blue', { exact: true })).toBeVisible();
        await expect(page.locator('[data-searchable-dropdown]').getByText('Searching...', { exact: true })).toHaveCount(0);
    });
});

async function openFieldSettings(page: Page, datasetId: number) {
    await page.goto(`/datasets/${datasetId}`);
    await expectTotal(page, 5);
    await page.getByRole('button', { name: 'Dataset Settings', exact: true }).click();
    const dialog = page.getByRole('dialog');
    const tab = dialog.getByRole('button', { name: 'Fields', exact: true });
    await expect(tab).toBeVisible();
    await tab.click();
    return dialog;
}

test('measured fields with incompatible bounds stay visible without a pending promise', async ({ page }) => {
    await withColors(async datasetId => {
        await page.route(`**/api/datasets/${datasetId}/field-stats**`, route => fulfillFieldStats(route, field => field.name === 'color'
            ? { ...field, type: 'number', declared_type: 'number', min: null, max: null, stats_pending: false }
            : field));
        await page.goto(`/datasets/${datasetId}`);
        await expectTotal(page, 5);
        const sidebar = page.getByTestId('panel-filters');
        const field = sidebar.getByTestId('field-section-color');
        await expect(field).toBeVisible();
        await expect(field.getByText('No compatible range available', { exact: true })).toBeVisible();
        await expect(sidebar.getByTestId('pending-field')).toHaveCount(0);
    });
});

test('embedding colors keep digit-only string identifiers categorical while numbers use a scale', async ({ page }) => {
    await withColors(async datasetId => {
        const cookie = await adminLogin();
        const samples = await apiFetch(cookie, `/datasets/${datasetId}/samples/query`, {
            method: 'POST', body: JSON.stringify({ limit: 10 }),
        });
        const identifiers = ['001', '01', '1', '010', '10'];
        const sampleIds = samples.items.map((sample: { id: number }) => sample.id);
        for (const [index, sampleId] of sampleIds.entries()) {
            await apiFetch(cookie, `/datasets/${datasetId}/samples/${sampleId}`, {
                method: 'PATCH', body: JSON.stringify({ metadata: { color: identifiers[index], score: index } }),
            });
        }
        await apiFetch(cookie, `/datasets/${datasetId}/embeddings`, {
            method: 'POST', body: JSON.stringify(sampleIds.map((sampleId: number) => ({
                sample_id: sampleId, vector: [1, 0], field_name: 'registry_color_test',
            }))),
        });
        await apiFetch(cookie, `/datasets/${datasetId}/embeddings/coordinates?field_name=registry_color_test`, {
            method: 'POST', body: JSON.stringify(sampleIds.map((sampleId: number, index: number) => ({
                sample_id: sampleId, x: index, y: index % 2,
            }))),
        });
        await apiFetch(cookie, `/datasets/${datasetId}/embeddings/recompute-viz-rank?field_name=registry_color_test`, {
            method: 'POST',
        });
        await incompleteColorPreview(page, datasetId, []);
        await page.goto(`/datasets/${datasetId}`);
        await expectTotal(page, 5);
        const panel = page.getByTestId('panel-embeddings');
        await expect(panel.getByTestId('embeddings-point-count')).toHaveText(/^5.*points/);
        const colorPicker = panel.locator('select').filter({ has: page.locator('option[value=""]') });
        await colorPicker.selectOption('color');
        for (const identifier of identifiers) await expect(panel.locator(`span[title="${identifier}"]`)).toBeVisible();
        const colors = await Promise.all(identifiers.slice(0, 3).map(identifier => panel.locator(`span[title="${identifier}"]`)
            .evaluate(element => getComputedStyle(element.previousElementSibling!).backgroundColor)));
        expect(new Set(colors).size).toBe(3);
        await colorPicker.selectOption('score');
        await expect(panel.getByText('4.00', { exact: true })).toBeVisible();
        await expect(panel.getByText('0.00', { exact: true })).toBeVisible();
        for (const scores of [['N/A', 'Infinity', '', null, true], [0, 'N/A', 4, 'Infinity', '']]) {
            // Values a number field's write refuses now (a write keeps a field's type), as a database holds them until
            // its repair has run: put in by SQL (stored-values.ts), merged into each sample's metadata as a PATCH would.
            await plantMetadata(cookie, datasetId, sampleIds.map((sample: number, index: number) => ({
                sample, metadata: { score: scores[index] },
            })));
            await page.reload();
            await expectTotal(page, 5);
            await expect(panel.getByTestId('embeddings-point-count')).toHaveText(/^5.*points/);
            await colorPicker.selectOption('score');
            if (scores[0] === 'N/A') {
                await expect(panel.getByText('No compatible numeric values', { exact: true })).toBeVisible();
            } else {
                await expect(panel.getByText('4.00', { exact: true })).toBeVisible();
                await expect(panel.getByText('0.00', { exact: true })).toBeVisible();
                await expect(panel.getByText('No compatible numeric values', { exact: true })).toHaveCount(0);
            }
            await expect(panel.getByText(/^(Infinity|-Infinity|NaN)$/)).toHaveCount(0);
            // The second point (a quarter along the bottom row) is grey: it has no number to be coloured by.
            await expect.poll(async () => {
                const canvas = panel.getByTestId('embeddings-canvas');
                const box = (await canvas.boundingBox())!;
                const [around] = await scatterColours(page, canvas, [[20 + (box.width - 40) / 4, box.height - 20]]);
                return around.some(pixel => pixel[0] === pixel[1] && pixel[0] > 30 && pixel[2] > pixel[0]);
            }).toBe(true);
        }
    });
});

test('a declared type change converts the values that convert, and one that does not refuses it', async ({ page }) => {
    // Rule 1.12 of "a write keeps a field's type": the change keeps the rule for what is stored. It no longer changes
    // the record over values it leaves unconverted (what this test pinned before), which was a way to a stored value
    // that doesn't fit.
    await withColors(async datasetId => {
        const cookie = await adminLogin();
        const before = await apiFetch(cookie, `/datasets/${datasetId}/samples/query`, {
            method: 'POST', body: JSON.stringify({ limit: 10 }),
        });
        for (const [index, sample] of (before.items as { id: number }[]).entries()) {
            await apiFetch(cookie, `/datasets/${datasetId}/samples/${sample.id}`, {
                method: 'PATCH', body: JSON.stringify({ metadata: { code: String(index + 1) } }),
            });
        }
        const dialog = await openFieldSettings(page, datasetId);
        await expect(dialog.getByText('stored values that convert to it are converted', { exact: false })).toBeVisible();

        // Texts like "red" neither fit a number field nor convert to one: refused, its reason shown, nothing changed.
        const select = dialog.getByLabel('Declared type for color');
        await expect(select).toHaveValue('string');
        await select.selectOption('number');
        const refused = page.waitForResponse(response => response.url().endsWith('/fields/color/type')
            && response.request().method() === 'PATCH');
        await dialog.getByRole('button', { name: 'Save type for color' }).click();
        expect((await refused).status()).toBe(422);
        await expect(dialog.getByRole('alert')).toContainText('neither fit number nor convert to it');
        let schema = await apiFetch(cookie, `/datasets/${datasetId}/schema`);
        expect(schema.find((field: { name: string }) => field.name === 'color').declared_type).toBe('string');

        // Texts written as plain numbers convert: the type changes, and the values are numbers.
        const code = dialog.getByLabel('Declared type for code');
        await expect(code).toHaveValue('string');
        await code.selectOption('number');
        const saved = page.waitForResponse(response => response.url().endsWith('/fields/code/type')
            && response.request().method() === 'PATCH');
        await dialog.getByRole('button', { name: 'Save type for code' }).click();
        expect((await saved).ok()).toBeTruthy();
        expect((await (await saved).json()).converted).toBe(5);
        await expect(dialog.getByLabel('Declared type for code')).toHaveValue('number');
        schema = await apiFetch(cookie, `/datasets/${datasetId}/schema`);
        expect(schema.find((field: { name: string }) => field.name === 'code').declared_type).toBe('number');
        const samples = await apiFetch(cookie, `/datasets/${datasetId}/samples/query`, {
            method: 'POST', body: JSON.stringify({ limit: 10 }),
        });
        expect(samples.items.map((sample: { metadata: { code: unknown } }) => sample.metadata.code).sort())
            .toEqual([1, 2, 3, 4, 5]);
        expect(samples.items.map((sample: { metadata: { color: string } }) => sample.metadata.color).sort())
            .toEqual(['blue', 'green', 'infrared', 'red', 'reddish']);
    });
});

test('type correction requires removing an existing index first', async ({ page }) => {
    await withColors(async datasetId => {
        await promoteField(await adminLogin(), datasetId, 'color');
        const dialog = await openFieldSettings(page, datasetId);
        await expect(dialog.getByLabel('Declared type for color')).toBeDisabled();
        await expect(dialog.getByRole('button', { name: 'Save type for color' })).toBeDisabled();
        await expect(dialog.getByText(/Remove this field.*index/)).toBeVisible();
    });
});

test('type correction reports server rejection without claiming success', async ({ page }) => {
    await withColors(async datasetId => {
        await page.route(`**/datasets/${datasetId}/fields/color/type`, route => route.fulfill({
            status: 409, contentType: 'application/json', body: JSON.stringify({ detail: 'Remove the index first' }),
        }));
        const dialog = await openFieldSettings(page, datasetId);
        await dialog.getByLabel('Declared type for color').selectOption('number');
        await dialog.getByRole('button', { name: 'Save type for color' }).click();
        await expect(dialog.getByRole('alert')).toContainText('Remove the index first');
        const schema = await apiFetch(await adminLogin(), `/datasets/${datasetId}/schema`);
        expect(schema.find((field: { name: string }) => field.name === 'color').declared_type).toBe('string');
    });
});
