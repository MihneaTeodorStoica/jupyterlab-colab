import { test, expect } from '@jupyterlab/galata';

test('native kernel requests consent and cancellation does not allocate', async ({page}) => {
  page.on('pageerror', error => console.error(error.message));
  page.on('response', r => {
    if (!r.ok() && r.url().includes('api/jupyterlab-colab')) {
      console.error(new URL(r.url()).pathname, r.status());
    }
  });
  const card = page.locator('.jp-LauncherCard').filter({hasText:'Python (Google Colab)'});
  await expect(card).toHaveCount(2);
  await card.first().click();
  const dialog = page.getByRole('dialog').filter({hasText: 'Runtime type'});
  await expect(dialog).toBeVisible({timeout: 10000});
  await expect(dialog.getByText('Sign in with Google')).toBeVisible();
  await expect(dialog).toContainText('Sign-in and sign-out apply to all projects for this Linux user.');
  const hardware = dialog.getByRole('combobox', {name:'Runtime type'});
  await hardware.selectOption('L4');
  await expect(dialog.getByRole('checkbox', {name:/High RAM/})).toBeDisabled();
  await hardware.selectOption('T4');
  await expect(dialog.getByRole('checkbox', {name:/High RAM/})).toBeEnabled();
  await page.screenshot({path: '.smoke/consent.png'});
  await dialog.getByRole('button',{name:'Cancel'}).click();
  await expect(dialog).toBeHidden();
  const state = await page.request.get('/api/jupyterlab-colab/state');
  expect(await state.json()).toMatchObject({signedIn:false, requests:[], runtimes:[]});
});
