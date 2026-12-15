import { expect, test } from '@jupyterlab/galata';

// Exercise Jupyter's actual session and kernel handlers, including provisioning.
test.use({ kernels: null, sessions: null, terminals: null, mockUser: false });

const api = '/api/jupyterlab-colab';

test.afterEach(async ({ request }) => {
  const state = await (await request.get(`${api}/state`)).json();
  for (const { id } of state.runtimes) {
    await expect(await request.post(`${api}/runtimes/${id}/release`, { data: {} })).toBeOK();
  }
  if (state.signedIn) {
    await expect(await request.post(`${api}/logout`, { data: {} })).toBeOK();
  }
});

test('two Colab notebooks share one assignment but keep separate Python state', async ({ page }) => {
  const card = page.locator('.jp-LauncherCard[data-category="Notebook"]')
    .filter({ hasText: 'Python (Google Colab)' });
  const dialog = page.getByRole('dialog', { name: 'Connect to Google Colab' });
  const title = page.activity.getTabLocator().locator('.lm-TabBar-tabLabel');
  const notebook = page.locator('.jp-NotebookPanel').filter({ has: page.locator('.jp-CodeCell:visible') });
  const execute = async (source: string) => {
    await expect(notebook.locator('.jp-CodeCell').first()).toBeVisible({ timeout: 15000 });
    await expect(page.locator('#jp-main-statusbar')).toContainText('Idle', { timeout: 15000 });
    expect(await page.notebook.setCell(0, 'code', source)).toBe(true);
    expect(await page.notebook.runCell(0, { inplace: true })).toBe(true);
    const output = notebook.locator('.jp-OutputArea-output');
    await expect(output).toHaveText(/\S/);
    return (await output.innerText()).trim();
  };

  await card.click();
  await dialog.getByRole('button', { name: 'Sign in with Google' }).click();
  await expect(dialog.getByText('Signed in to Google Colab.')).toBeVisible();
  const hardware = dialog.getByRole('combobox', { name: 'Runtime type' });
  await expect(hardware).toHaveValue('T4');
  await hardware.selectOption('CPU');
  await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(dialog).toBeHidden();

  // Each simulated VM is a separate Jupyter Server, the parent of its IPython kernels.
  const first = await execute('import os; marker = 17; print(os.getppid(), marker)');
  expect(first).toMatch(/^\d+ 17$/);
  const [server] = first.split(' ');
  const firstTab = await title.innerText();

  await page.keyboard.press('Control+Shift+L');
  await card.click();
  await expect(title).not.toHaveText(firstTab);
  const second = await execute("import os; print(os.getppid(), 'marker' in globals()); marker = 23");
  expect(second).toBe(`${server} False`);
  await page.activity.getTabLocator(firstTab).click();
  expect(await execute('print(marker)')).toBe('17');

  const state = await (await page.request.get(`${api}/state`)).json();
  expect(state).toMatchObject({ signedIn: true, requests: [], runtimes: [{ hardware: 'CPU' }] });
  expect(new Set(state.runtimes[0].kernels).size).toBe(2);
  await page.keyboard.press('Control+Shift+C');
  await page.keyboard.type('Colab: Manage Runtimes');
  await page.keyboard.press('Enter');
  const management = page.getByRole('dialog', {name:'Manage Colab Runtimes'});
  await expect(management).toContainText(firstTab);
  await page.screenshot({path:'.smoke/manage.png'});
  await management.getByRole('button',{name:'Change Runtime'}).click();
  const change = page.getByRole('dialog').filter({hasText:'Change Colab runtime'});
  await expect(change).toContainText('Affected clients');
  await change.getByRole('button',{name:'Cancel'}).click();
  await expect(change).toBeHidden();
  expect(await execute('print(marker)')).toBe('17');
});
