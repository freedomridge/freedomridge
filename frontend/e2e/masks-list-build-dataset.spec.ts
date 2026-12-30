import { test, expect, type Locator } from '@playwright/test';
import { generateColor } from '../lib/annotation-utils';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { openDataset, openSettings } from './access-helpers';
import { AUTH_STATE } from './helpers';
import { asked, gray, inRect, png } from './masks-list-build-png';

// A masks list on a real dataset (contract g13, rules 2, 4.2, 5 and 9.14), the builder's own test: the sidebar's one
// Overlays row and the eye on `<field>.label`, the grid's cell and the sample view drawing it, and the settings' colour
// and opacity editors listing it. The pictures are made here and served for its media requests.
test.use({ storageState: AUTH_STATE });

const W = 40;
const H = 30;

async function at(canvas: Locator, x: number, y: number): Promise<number[]> {
    return canvas.evaluate((c: HTMLCanvasElement, [px, py]) => Array.from(c.getContext('2d')!.getImageData(px, py, 1, 1).data), [x, y]);
}

test('a masks list is one Overlays row with its label eye, drawn in the sample view, and listed by the editors', async ({ page }) => {
    const cookie = await adminLogin();
    const stamp = Date.now();
    const dataset = await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-masks-list-${stamp}` }) });
    try {
        const instances = [
            { maskPath: `cup-${stamp}.png`, label: 'cup', id: 'a' },
            { maskPath: `coffee-${stamp}.png`, label: 'coffee', id: 2 },
        ];
        await apiFetch(cookie, `/datasets/${dataset.id}/samples`, {
            method: 'POST',
            body: JSON.stringify({ samples: [{ filepath: `masks-${stamp}.jpg`, metadata: { instances } }] }),
        });
        await expect.poll(async () => {
            const fields = await apiFetch(cookie, `/datasets/${dataset.id}/field-stats`);
            return fields.filter((field: { name: string }) => field.name === 'instances').map((field: { type: string }) => field.type);
        }, { timeout: 30_000 }).toEqual(['masks']);

        const files: Record<string, Buffer> = {
            [`cup-${stamp}.png`]: gray(W, H, (x, y) => (inRect(0, 0, 29, 29)(x, y) ? 255 : 0)),
            [`coffee-${stamp}.png`]: gray(W, H, (x, y) => (inRect(5, 5, 14, 14)(x, y) ? 255 : 0)),
        };
        const masksAsked: string[] = [];
        await page.route('**/api/samples/*/media**', route => {
            const url = new URL(route.request().url());
            if (url.searchParams.get('field') !== 'instances.maskPath') {
                return route.fulfill({ contentType: 'image/png', body: png({ width: W, height: H, colorType: 2, samples: () => [90, 90, 90] }) });
            }
            masksAsked.push(url.search);
            const element = instances.find(e => String(e.id) === url.searchParams.get('element'));
            return route.fulfill({ contentType: 'image/png', body: files[String(element?.maskPath)] });
        });

        await openDataset(page, dataset.id);
        const sidebar = page.getByTestId('panel-filters');
        await expect(sidebar.getByTestId('overlay-toggle-instances')).toHaveCount(1);
        const labelEye = sidebar.getByTestId('overlay-toggle-instances.label');
        await expect(labelEye).toHaveCount(1);
        await labelEye.click();
        await expect(sidebar.getByTestId('overlay-toggle-instances')).toHaveAttribute('aria-pressed', 'true');

        // The grid draws the masks in its cell too, in the label's colour, asking once a file under the same address.
        const cell = page.getByTestId('grid-cell').first();
        await expect(cell.locator('img')).toBeVisible();
        const inCell = cell.getByTestId('masks-canvas-instances');
        await expect(inCell).toHaveAttribute('data-masks', 'done', { timeout: 20_000 });
        await expect.poll(async () => (await at(inCell, 10, 10)).slice(3)).toEqual([Math.round(0.6 * 255)]);
        expect(asked(masksAsked)).toEqual(['?field=instances.maskPath&element=2', '?field=instances.maskPath&element=a']);
        masksAsked.splice(0);

        await cell.click();
        const modal = page.getByRole('dialog');
        const canvas = modal.getByTestId('masks-canvas-instances');
        const alpha = Math.round(0.6 * 255);
        const wanted = [1, 3, 5].map(i => parseInt(generateColor('coffee').slice(i, i + 2), 16));
        // The page paints file by file, as each arrives: first the cup is waited for, where it lies alone, then the
        // coffee's colour on it. Both files are in then, nothing more is to come, and the list of requests is read once.
        await expect.poll(async () => (await at(canvas, 20, 20)).slice(3)).toEqual([alpha]);
        await expect.poll(async () => {
            const coffee = await at(canvas, 10, 10);
            return coffee[3] === alpha && coffee.slice(0, 3).every((v, i) => Math.abs(v - wanted[i]) <= 2);
        }).toBe(true);
        expect(asked(masksAsked)).toEqual(['?field=instances.maskPath&element=2', '?field=instances.maskPath&element=a']);
        await page.keyboard.press('Escape');
        await expect(modal).toHaveCount(0);

        // The settings' per-label colour editor and the opacity editor list the masks list (rule 4.2, 9.6).
        const settings = await openSettings(page);
        await settings.getByRole('button', { name: 'Visualization', exact: true }).click();
        await expect(settings.getByTestId('overlay-colors-instances')).toBeVisible();
        await expect(settings.getByTestId('overlay-colors-instances')).toContainText('coffee');
        await expect(settings.getByText('Mask Overlays')).toBeVisible();
        await expect(settings.getByText('instances', { exact: true }).first()).toBeVisible();
    } finally {
        await deleteDatasetAndWait(cookie, dataset.id);
    }
});
