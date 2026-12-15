import { expect, test } from '@jupyterlab/galata';

test.use({ kernels: null, terminals: null, sessions: null, mockUser: false });
const api = '/api/jupyterlab-colab';

test.afterEach(async ({request}) => {
  const state = await (await request.get(api + '/state')).json();
  for (const vm of state.runtimes) {
    await expect(await request.post(api + '/runtimes/' + vm.id + '/release', {data:{}})).toBeOK();
  }
  if (state.signedIn) await expect(await request.post(api + '/logout',{data:{}})).toBeOK();
});

test('native launchers preserve local entries in light and dark themes', async ({page}) => {
  const cards = page.locator('.jp-LauncherCard');
  const icons = cards.filter({hasText:'Python (Google Colab)'}).locator('img');
  await expect(icons).toHaveCount(2);
  for (const icon of await icons.all()) {
    await expect(icon).toHaveAttribute('src', /google-colab.*logo-64x64/);
    await expect(icon).toHaveJSProperty('naturalWidth', 64);
  }
  for (const label of ['Terminal','Python File','Colab Terminal','Colab Python File']) {
    const card = cards.filter({has:page.getByText(label,{exact:true})});
    await expect(card).toHaveCount(1);
    await expect(card.locator('svg image')).toHaveCount(label.startsWith('Colab') ? 1 : 0);
  }
  await page.screenshot({path:'.smoke/launcher-light.png'});
  await page.theme.setDarkTheme();
  await page.screenshot({path:'.smoke/launcher-dark.png'});
  const state = await (await page.request.get(api + '/state')).json();
  expect(state).toMatchObject({requests:[],runtimes:[],signedIn:false});
});

for (const hardware of ['CPU','G4']) {
  test('managed PTY: ' + (hardware === 'G4' ? 'denied without local fallback' : 'interactive shell and notebook share files'), async ({page,tmpPath}) => {
    test.setTimeout(75000);
    const terminalsBefore = await (await page.request.get('/api/terminals')).json();
    await page.locator('.jp-LauncherCard').filter({hasText:'Colab Terminal'}).click();
    const dialog = page.getByRole('dialog').filter({hasText:'Runtime type'});
    await dialog.getByRole('button',{name:'Sign in with Google'}).click();
    await dialog.getByRole('combobox',{name:'Runtime type'}).selectOption(hardware);
    await dialog.getByRole('button',{name:'Connect',exact:true}).click();
    await expect(dialog).toBeHidden();
    if (hardware === 'G4') {
      await expect(page.getByRole('dialog')).toContainText(/denied|not available|unavailable|entitlement/i,{timeout:30000});
      await expect(page.locator('.xterm')).toHaveCount(0);
    } else {
      const terminal = page.locator('.xterm:visible');
      await terminal.waitFor({timeout:30000});
      await terminal.click();
      const run = async (command:string) => {
        await page.keyboard.type(command);
        await page.keyboard.press('Enter');
      };
      const read = async (path:string) => {
        const response = await page.request.get('/api/contents/' + tmpPath + '/' + path + '?format=text');
        return response.ok() ? (await response.json()).content : '';
      };
      await run('pwd > working.txt; stty size > dimensions.txt');
      await expect.poll(() => read('working.txt'),{timeout:10000}).toMatch(/colab-project-[a-f0-9]+/);
      await expect.poll(() => read('dimensions.txt')).toMatch(/^[1-9]\d* [1-9]\d*/);
      await run('printf ready > running.txt; sleep 40');
      await expect.poll(() => read('running.txt')).toBe('ready');
      await page.keyboard.press('Control+c');
      await run('printf hello > from-shell.txt');
      await expect.poll(() => read('from-shell.txt')).toBe('hello');
      await page.screenshot({path:'.smoke/terminal.png'});
      await page.keyboard.press('Control+Shift+L');
      await page.locator('.jp-LauncherCard[data-category="Notebook"]').filter({hasText:'Python (Google Colab)'}).click();
      await expect(page.locator('#jp-main-statusbar')).toContainText('Idle',{timeout:15000});
      await page.notebook.setCell(0,'code',"print(open('from-shell.txt').read())");
      await page.notebook.runCell(0,{inplace:true});
      await expect(page.locator('.jp-OutputArea-output')).toHaveText('hello');
      const state = await (await page.request.get(api + '/state')).json();
      expect(state.runtimes).toHaveLength(1);
      expect(state.runtimes[0].terminals).toHaveLength(1);
      const snapshot = async () => (await page.request.get(api + '/state')).json();
      await expect.poll(async () => (await snapshot()).views.map((v: {kind:string}) => v.kind).sort())
        .toEqual(['notebook', 'terminal']);
      await page.notebook.save();
      await page.activity.getTabLocator().locator('.lm-TabBar-tabCloseIcon').click();
      await expect.poll(async () => (await snapshot()).runtimes[0]?.kernels, {timeout:15000}).toEqual([]);
      await terminal.click();
      await run('printf retained > retained.txt');
      await expect.poll(() => read('retained.txt')).toBe('retained');
      await page.activity.getTabLocator('Colab Terminal').locator('.lm-TabBar-tabCloseIcon').click();
      await expect.poll(async () => (await snapshot()).runtimes, {timeout:15000}).toEqual([]);
    }
    expect(await (await page.request.get('/api/terminals')).json()).toEqual(terminalsBefore);
  });
}
