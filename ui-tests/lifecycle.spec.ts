import { expect, galata, test, type IJupyterLabPageFixture as Page } from '@jupyterlab/galata';
import type { State } from '../src/connection';

test.use({ kernels: null, terminals: null, sessions: null, mockUser: false });
const api = '/api/jupyterlab-colab';
const timeout = 20000;

async function state({ request }: Pick<Page, 'request'>): Promise<State> {
  const response = await request.get(`${api}/state`);
  await expect(response).toBeOK();
  return response.json();
}

async function views(page: Page, ...kinds: string[]): Promise<State['views']> {
  await expect.poll(async () => (await state(page)).views.map(v => v.kind).sort(), { timeout })
    .toEqual(kinds.sort());
  return (await state(page)).views;
}

async function connect(page: Page): Promise<void> {
  const dialog = page.getByRole('dialog', { name: 'Connect to Google Colab' });
  await dialog.getByRole('button', { name: 'Sign in with Google' }).click();
  await expect(dialog.getByText('Signed in to Google Colab.')).toBeVisible();
  await dialog.getByRole('combobox', { name: 'Runtime type' }).selectOption('CPU');
  await dialog.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(dialog).toBeHidden();
}

async function notebook(page: Page): Promise<State['views'][number]> {
  await page.locator('.jp-LauncherCard[data-category="Notebook"]')
    .filter({ hasText: 'Python (Google Colab)' }).click();
  await connect(page);
  await expect(page.locator('#jp-main-statusbar')).toContainText('Idle', { timeout });
  return (await views(page, 'notebook'))[0];
}

function closeButton(page: Page, widget: string) {
  return page.locator(`[role="tab"][data-id="${widget}"] .lm-TabBar-tabCloseIcon`);
}

async function stopped(page: Page, kernel: string): Promise<void> {
  await expect.poll(async () => (await page.request.get(`/api/kernels/${kernel}`)).status(), { timeout }).toBe(404);
}

async function released(page: Page, kernel: string): Promise<void> {
  await expect.poll(async () => (await state(page)).runtimes, { timeout }).toEqual([]);
  expect((await state(page)).views).toEqual([]);
  await stopped(page, kernel);
}

test.afterEach(async ({ request }) => {
  const { runtimes, signedIn } = await state({ request });
  for (const { id } of runtimes) {
    await expect(await request.post(`${api}/runtimes/${id}/release`, { data: {} })).toBeOK();
  }
  if (signedIn) await expect(await request.post(`${api}/logout`, { data: {} })).toBeOK();
});

test('busy and native save cancellation leave the cell running; actual close syncs its interrupt handler', async ({ page, tmpPath }) => {
  const view = await notebook(page);
  expect(await page.notebook.setCell(0, 'code', [
    'import time',
    'from pathlib import Path',
    'try:',
    '    print("working", flush=True)',
    '    time.sleep(90)',
    'except KeyboardInterrupt:',
    '    Path("interrupted.txt").write_text("last write")',
    '    raise'
  ].join('\n'))).toBe(true);
  expect(await page.notebook.runCell(0, { inplace: true, wait: false })).toBe(true);
  const progress = page.locator('.jp-NotebookPanel .jp-OutputArea-output');
  await expect(progress).toHaveText('working');
  const close = closeButton(page, view.widget);
  const busy = page.getByRole('dialog', { name: 'Interrupt running Colab code?' });
  const interrupt = busy.getByRole('button', { name: 'Interrupt, sync and close' });
  const save = page.getByRole('dialog', { name: 'Save your work' });

  await close.click();
  await busy.getByRole('button', { name: 'Cancel' }).click();
  await expect(busy).toBeHidden();
  await expect(save).toBeHidden();
  expect((await state(page)).busy).toContain(view.kernel);

  await close.click();
  await interrupt.click();
  await save.getByRole('button', { name: 'Cancel' }).click();
  await expect(save).toBeHidden();
  await expect(progress).toHaveText('working');
  expect((await state(page)).busy).toContain(view.kernel);
  expect(await views(page, 'notebook')).toEqual([view]);

  await close.click();
  await interrupt.click();
  await save.getByRole('button', { name: /^Discard/ }).click();
  await expect(close).toHaveCount(0);
  await released(page, view.kernel);
  const file = await page.request.get(`/api/contents/${tmpPath}/interrupted.txt?format=text`);
  await expect(file).toBeOK();
  expect((await file.json()).content).toBe('last write');
});

test.describe('with native notebook shutdown on close enabled', () => {
  test.use({ mockSettings: {
    ...galata.DEFAULT_SETTINGS, '@jupyterlab/notebook-extension:tracker': { kernelShutdown: true }
  } });

  test('a second view and a native console keep the kernel; a terminal keeps only the VM', async ({ page, tmpPath }) => {
    test.setTimeout(75000);
    const original = await notebook(page);
    expect(await page.notebook.save()).toBe(true);
    await page.evaluate(async () => { await window.jupyterapp.commands.execute('docmanager:clone'); });
    const notebooks = await views(page, 'notebook', 'notebook');
    const copy = notebooks.find(view => view.id !== original.id)!;
    expect(copy.kernel).toBe(original.kernel);
    await closeButton(page, copy.widget).click();
    expect(await views(page, 'notebook')).toEqual([original]);
    await expect(await page.request.get(`/api/kernels/${original.kernel}`)).toBeOK();

    await page.activity.getTabLocator(/\.ipynb/).click();
    await page.evaluate(async () => { await window.jupyterapp.commands.execute('notebook:create-console'); });
    const shared = await views(page, 'notebook', 'console');
    const console = shared.find(view => view.kind === 'console')!;
    expect(console.kernel).toBe(original.kernel);
    await closeButton(page, original.widget).click();
    expect(await views(page, 'console')).toEqual([console]);
    await expect(await page.request.get(`/api/kernels/${original.kernel}`)).toBeOK();

    await page.getByRole('button', { name: 'New Launcher (Ctrl+Shift+L)' }).click();
    await page.locator('.jp-LauncherCard').filter({ hasText: 'Colab Terminal' }).click();
    const clients = await views(page, 'console', 'terminal');
    const terminal = clients.find(view => view.kind === 'terminal')!;
    await closeButton(page, console.widget).click();
    await expect.poll(async () => (await state(page)).runtimes, { timeout })
      .toMatchObject([{ kernels: [], terminals: [terminal.terminal] }]);
    await stopped(page, original.kernel);
    await page.locator('.xterm:visible').click();
    await page.keyboard.type('printf retained > retained.txt');
    await page.keyboard.press('Enter');
    await expect.poll(async () => {
      const response = await page.request.get(`/api/contents/${tmpPath}/retained.txt?format=text`);
      return response.ok() ? (await response.json()).content : null;
    }, { timeout }).toBe('retained');
    await closeButton(page, terminal.widget).click();
    await released(page, original.kernel);
  });
});

test('reload restores the live Python namespace and a later explicit close releases it', async ({ page, tmpPath }) => {
  const before = await notebook(page);
  expect(await page.notebook.setCell(0, 'code', 'answer = 42')).toBe(true);
  expect(await page.notebook.runCell(0, { inplace: true })).toBe(true);
  expect(await page.notebook.save()).toBe(true);
  const file = await page.activity.getTabLocator().locator('.lm-TabBar-tabLabel').innerText();
  await page.reload({ waitForIsReady: false });
  await page.evaluate(async path => {
    await window.jupyterapp.restored;
    await window.jupyterapp.commands.execute('docmanager:open', { path });
  }, `${tmpPath}/${file}`);
  await expect.poll(async () => (await state(page)).views.some(view =>
    view.browser !== before.browser && view.kernel === before.kernel), { timeout }).toBe(true);
  const [after] = await views(page, 'notebook');
  expect(after.browser).not.toBe(before.browser);
  expect(await page.notebook.setCell(0, 'code', 'print(answer)')).toBe(true);
  expect(await page.notebook.runCell(0, { inplace: true })).toBe(true);
  await expect(page.locator('.jp-NotebookPanel .jp-OutputArea-output')).toHaveText('42');
  expect(await page.notebook.save()).toBe(true);
  await closeButton(page, after.widget).click();
  await released(page, before.kernel);
});

test('closing a linked editor leaves its console running until the console closes', async ({ page }) => {
  await page.locator('.jp-LauncherCard').filter({ hasText: 'Colab Python File' }).click();
  await page.locator('.jp-FileEditor .cm-content:visible').click();
  await page.keyboard.insertText('print(123)');
  await page.getByRole('button', { name: 'Run in Colab', exact: true }).click();
  await connect(page);
  await expect(page.locator('.jp-CodeConsole .jp-OutputArea-output').last()).toHaveText('123', { timeout });
  const both = await views(page, 'editor', 'console');
  const editor = both.find(view => view.kind === 'editor')!;
  const console = both.find(view => view.kind === 'console')!;
  expect(editor.kernel).toBe(console.kernel);
  await closeButton(page, editor.widget).click();
  expect(await views(page, 'console')).toEqual([console]);
  await expect(await page.request.get(`/api/kernels/${console.kernel}`)).toBeOK();
  await closeButton(page, console.widget).click();
  await released(page, console.kernel);
});

test('switching focus and closing a local notebook leave both kernels running', async ({ page }) => {
  const colab = await notebook(page);
  expect(await page.notebook.save()).toBe(true);
  await page.getByRole('button', { name: 'New Launcher (Ctrl+Shift+L)' }).click();
  const created = page.waitForResponse(r =>
    new URL(r.url()).pathname === '/api/sessions' && r.request().method() === 'POST');
  await page.locator('.jp-LauncherCard[data-category="Notebook"]').filter({
    hasText: /Python/, hasNotText: 'Colab'
  }).first().click();
  const local = await (await created).json();
  expect(local.kernel.name).not.toBe('google-colab');
  // Lab creates the session with a temporary UUID before it sets the document path.
  await expect(page.getByRole('button', { name: 'Python 3 (ipykernel)', exact: true })).toBeVisible();
  const tab = page.activity.getTabLocator();
  const name = await tab.locator('.lm-TabBar-tabLabel').innerText();
  await expect(page.locator('#jp-main-statusbar')).toContainText('Idle', { timeout });
  try {
    expect(await page.notebook.save()).toBe(true);
    await tab.locator('.lm-TabBar-tabCloseIcon').click();
    await expect(page.activity.getTabLocator(name)).toHaveCount(0);
    expect(await views(page, 'notebook')).toEqual([colab]);
    await expect(await page.request.get(`/api/kernels/${local.kernel.id}`)).toBeOK();
    await expect(await page.request.get(`/api/kernels/${colab.kernel}`)).toBeOK();
    await closeButton(page, colab.widget).click();
    await released(page, colab.kernel);
  } finally {
    await page.request.delete(`/api/sessions/${local.id}`);
  }
});
