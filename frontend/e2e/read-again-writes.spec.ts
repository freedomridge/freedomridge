// A request that writes is never asked again by the page (contract g18, rule 8 and section 0.3). Written from the
// contract, not from the code. Its section 2's test 6: a write lost once on the network, one for each method the page
// writes with (POST, PUT, PATCH, DELETE), is made exactly once and shows its error as today. All pass today: pins.
//
// The writes: the Groups section of User Management, where one section makes all four: Create Group (POST /api/groups),
// Add members (PUT /api/groups/<id>/members/<user>), rename (PATCH /api/groups/<id>) and Delete (DELETE
// /api/groups/<id>). They are cheap: each is lost before it reaches the server, so nothing is written; the group and
// the person they act on are made through the API and removed afterwards.
import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { adminLogin, apiFetch } from './api';
import { createGroup, deleteGroup, stamp } from './access-helpers';
import { Asks, NO_FURTHER_ASK_MS, endRoutes, ignore, watchPage } from './read-again-helpers';

test.use({ storageState: AUTH_STATE });

const S = stamp();
let cookie = '';
let group: { id: number; name: string };
let person: { id: number; username: string };

test.beforeAll(async () => {
    cookie = await adminLogin();
    group = await createGroup(cookie, `e2e-read-again-${S}`);
    const username = `e2e_read_again_${S}`;
    const { id } = await apiFetch(cookie, '/users', {
        method: 'POST', body: JSON.stringify({ username, password: 'E2e-Read-Again-Pw-2026!', role: 'power_user' }),
    });
    person = { id, username };
});

test.afterAll(async () => {
    if (group) await deleteGroup(cookie, group.id);
    if (person) await apiFetch(cookie, `/users/${person.id}`, { method: 'DELETE' });
});

test.beforeEach(async ({ page }) => {
    await watchPage(page);  // accepts the page's confirm before a delete
});

test.afterEach(async ({ page }) => {
    await endRoutes(page);
});

/** Every request to /api/groups that writes is lost on the network (and counted); reads go to the server. */
async function loseGroupWrites(page: Page): Promise<Asks> {
    const writes = new Asks();
    await page.route(url => url.pathname.startsWith('/api/groups'), route => {
        if (route.request().method() === 'GET') return route.continue().catch(ignore);
        writes.note(`${route.request().method()} ${new URL(route.request().url()).pathname}`);
        return route.abort('failed').catch(ignore);
    });
    return writes;
}

const region = (page: Page) => page.getByRole('region', { name: 'Groups' });
const groupItem = (page: Page) => region(page).getByRole('listitem', { name: `Group ${group.name}`, exact: true });

async function openGroups(page: Page) {
    await page.goto('/users');
    await expect(groupItem(page)).toBeVisible({ timeout: 20_000 });
}

/** The write was made exactly once, and no second try follows. */
async function expectMadeOnce(page: Page, writes: Asks, key: string) {
    await page.waitForTimeout(NO_FURTHER_ASK_MS);  // a second try, if one came, would have come by now
    expect(writes.all.map(write => write.key), 'the write, made once').toEqual([key]);
}

test('a POST lost on the network is made exactly once and shows its error as today', async ({ page }) => {
    // Test 6, rule 8 (POST: Create Group).
    const writes = await loseGroupWrites(page);
    await openGroups(page);
    const name = `e2e-read-again-new-${S}`;
    await region(page).getByRole('textbox', { name: 'New group name' }).fill(name);
    await region(page).getByRole('button', { name: 'Create Group' }).click();
    await expect(region(page).getByRole('alert')).toHaveText('Failed to fetch', { timeout: 10_000 });
    await expectMadeOnce(page, writes, 'POST /api/groups');
});

test('a PUT lost on the network is made exactly once and shows its error as today', async ({ page }) => {
    // Test 6, rule 8 (PUT: adding a member).
    const writes = await loseGroupWrites(page);
    await openGroups(page);
    const item = groupItem(page);
    await item.getByRole('button', { name: `Add members to ${group.name}`, exact: true }).click();
    await item.getByRole('textbox', { name: `Find a user to add to ${group.name}` }).fill(person.username);
    await item.getByRole('group', { name: `Users to add to ${group.name}` }).getByRole('checkbox', { name: person.username, exact: true }).check();
    await item.getByRole('button', { name: `Add the selected users to ${group.name}` }).click();
    await expect(item.getByRole('alert')).toHaveText(`Could not add ${person.username}: Failed to fetch`, { timeout: 10_000 });
    await expectMadeOnce(page, writes, `PUT /api/groups/${group.id}/members/${person.id}`);
});

test('a PATCH lost on the network is made exactly once and shows its error as today', async ({ page }) => {
    // Test 6, rule 8 (PATCH: renaming the group).
    const writes = await loseGroupWrites(page);
    await openGroups(page);
    const item = groupItem(page);
    await item.getByRole('button', { name: `Rename group ${group.name}`, exact: true }).click();
    await item.getByRole('textbox', { name: `New name for group ${group.name}` }).fill(`${group.name}-renamed`);
    await item.getByRole('button', { name: 'Save' }).click();
    await expect(region(page).getByRole('alert')).toHaveText('Failed to fetch', { timeout: 10_000 });
    await expectMadeOnce(page, writes, `PATCH /api/groups/${group.id}`);
});

test('a DELETE lost on the network is made exactly once and shows its error as today', async ({ page }) => {
    // Test 6, rule 8 (DELETE: deleting the group, its confirm accepted).
    const writes = await loseGroupWrites(page);
    await openGroups(page);
    await groupItem(page).getByRole('button', { name: `Delete group ${group.name}`, exact: true }).click();
    await expect(region(page).getByRole('alert')).toHaveText('Failed to fetch', { timeout: 10_000 });
    await expect(groupItem(page), 'the group stays').toBeVisible();
    await expectMadeOnce(page, writes, `DELETE /api/groups/${group.id}`);
});
