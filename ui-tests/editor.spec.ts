import { expect, test } from '@jupyterlab/galata';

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

test('Colab Python File runs the saved script and then a selection in one linked console', async ({ page, tmpPath }) => {
  const card = page.locator('.jp-LauncherCard[data-category="Other"]').filter({ hasText: 'Colab Python File' });
  const checkpoint = page.waitForResponse(r => r.url().includes('/untitled.py/checkpoints') && r.request().method() === 'POST');
  await card.click();
  expect((await checkpoint).ok()).toBe(true);
  const tab = page.activity.getTabLocator().locator('.lm-TabBar-tabLabel');
  await expect(tab).toHaveText(/\.py$/);
  // Both shlex quoting and IPython's own expression expansion must preserve the filename.
  const name = "Ada's {2+3} $HOME.py";
  expect(await page.contents.renameFile(`${tmpPath}/${await tab.innerText()}`, `${tmpPath}/${name}`)).toBe(true);
  await expect(tab).toHaveText(name);
  const editor = page.locator('.jp-FileEditor .cm-content:visible');
  await editor.click();
  await page.keyboard.insertText([
    'from pathlib import Path',
    'answer = 37',
    'script = Path(__file__)',
    "(script.parent / 'from-file.txt').write_text(script.name)",
    "print('script result:', answer)"
  ].join('\n'));
  const initial = await page.request.get(`${api}/state`);
  expect(await initial.json()).toMatchObject({ signedIn: false, requests: [], runtimes: [] });

  const run = page.getByRole('button', { name: 'Run in Colab', exact: true });
  await page.screenshot({path:'.smoke/editor-light.png'});
  await page.theme.setDarkTheme();
  await page.screenshot({path:'.smoke/editor-dark.png'});
  await run.click();
  const dialog = page.getByRole('dialog', { name: 'Connect to Google Colab' });
  await dialog.getByRole('button', { name: 'Sign in with Google' }).click();
  await expect(dialog.getByText('Signed in to Google Colab.')).toBeVisible();
  await page.screenshot({path:'.smoke/consent-dark.png'});
  await dialog.getByRole('combobox', { name: 'Runtime type' }).selectOption('CPU');
  await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(dialog).toBeHidden();
  const consoles = page.locator('.jp-CodeConsole');
  const output = consoles.locator('.jp-OutputArea-output');
  await expect(output.last()).toHaveText('script result: 37', { timeout: 20000 });
  await expect.poll(async () => {
    const file = await page.request.get(`/api/contents/${tmpPath}/from-file.txt`);
    return file.ok() ? (await file.json()).content : null;
  }).toBe(name);

  // The unselected line must not run. The selected line needs the first run's namespace.
  await editor.click();
  await page.keyboard.press('Control+End');
  await page.keyboard.insertText("\nraise RuntimeError('not selected')\nprint('selection result:', answer + 5)");
  await page.keyboard.press('Shift+Home');
  await run.click();
  await expect(output.last()).toHaveText('selection result: 42', { timeout: 15000 });
  await expect(consoles).toHaveCount(1);
  const { runtimes } = await (await page.request.get(`${api}/state`)).json();
  expect(runtimes).toHaveLength(1);
  expect(runtimes[0].kernels).toHaveLength(1);
});
