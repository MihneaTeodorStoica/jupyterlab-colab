import type { JupyterFrontEnd } from '@jupyterlab/application';
import { Dialog, ICommandPalette, InputDialog, Notification, showDialog } from '@jupyterlab/apputils';
import { Widget } from '@lumino/widgets';
import type { Connection, Runtime } from './connection';
import { colabIcon } from './icon';

const labels = {
  manage: 'Manage Runtimes', login: 'Sign In', logout: 'Sign Out', usage: 'Compute Usage',
  change: 'Change Runtime', sync: 'Sync Now', interrupt: 'Interrupt Runtime',
  release: 'Release Runtime', discard: 'Discard Unsynced Changes'
};
type Action = keyof typeof labels;
type Choice = { action: Action; id?: string };
type RuntimeRow = { section: HTMLElement; update(vm: Runtime): void };

function name(vm: Runtime): string {
  return `${vm.hardware}${vm.highRam ? ' · High RAM' : ''} · ${vm.folder} · ${vm.id.slice(0, 8)}`;
}

function recovery(vm: Runtime): boolean {
  return vm.status.startsWith('Release blocked') || vm.status === 'Recovery required';
}

function details(vm: Runtime): string {
  return [
    [vm.status, vm.progress].filter(Boolean).join(' · '),
    `Clients: ${vm.clients.length ? vm.clients.join(', ') : 'None'}`,
    vm.error,
    vm.conflicts.length ? 'Select Colab in the status bar to resolve file conflicts.' : '',
    recovery(vm) ? 'This VM may still use compute units. Retry sync and release before you discard changes.' : ''
  ].filter(Boolean).join('\n');
}

function text(value: string): Widget {
  const body = new Widget();
  body.node.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5';
  body.node.textContent = value;
  return body;
}

async function manage(connection: Connection): Promise<Choice | undefined> {
  const body = new Widget();
  body.node.style.cssText = 'width:min(42rem,75vw);gap:1em;overflow-wrap:anywhere;line-height:1.5;padding:6px';
  const dialog = new Dialog({
    title: 'Manage Colab Runtimes', body,
    buttons: [Dialog.cancelButton({ label: 'Close' })]
  });
  dialog.node.ariaLabel = 'Manage Colab Runtimes';
  let choice: Choice | undefined;

  function group(): HTMLElement {
    const section = document.createElement('section');
    section.style.cssText = 'display:flex;flex-direction:column;gap:0.6em';
    body.node.append(section);
    return section;
  }

  function actions(section: HTMLElement, id?: string) {
    const bar = document.createElement('div');
    bar.style.cssText = 'display:flex;flex-wrap:wrap;gap:10px';
    section.append(bar);
    return (action: Action) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'jp-Dialog-button jp-mod-styled ' +
        (action === 'discard' ? 'jp-mod-warn' : 'jp-mod-reject');
      button.style.margin = '0';
      button.textContent = labels[action];
      button.onclick = () => {
        choice = { action, id };
        // Finish this dialog before the server can send a consent request.
        dialog.reject();
      };
      bar.append(button);
      return button;
    };
  }

  const account = group();
  account.ariaLabel = 'Google Colab account';
  const status = document.createElement('div');
  status.role = 'status';
  const error = document.createElement('div');
  error.role = 'alert';
  error.style.color = 'var(--jp-error-color1)';
  account.append(status, error);
  const addAccount = actions(account);
  const login = addAccount('login');
  const logout = addAccount('logout');
  const usage = addAccount('usage');
  const empty = document.createElement('div');
  empty.textContent = 'No active runtimes. Select Python (Google Colab) in a notebook or open a Colab Terminal to connect.';
  body.node.append(empty);

  function row(id: string): RuntimeRow {
    const section = group();
    section.style.borderTop = '1px solid var(--jp-border-color2)';
    section.style.paddingTop = '1em';
    const heading = document.createElement('strong');
    const info = document.createElement('div');
    info.style.whiteSpace = 'pre-wrap';
    info.role = 'status';
    section.append(heading, info);
    const add = actions(section, id);
    const sync = add('sync');
    const interrupt = add('interrupt');
    const change = add('change');
    const release = add('release');
    const discard = add('discard');
    return {
      section,
      update(vm: Runtime) {
        section.ariaLabel = heading.textContent = name(vm);
        const summary = details(vm);
        if (info.textContent !== summary) {
          info.textContent = summary;
        }
        sync.textContent = vm.error ? 'Retry Sync' : labels.sync;
        sync.disabled = vm.status === 'Syncing' || vm.status === 'Releasing';
        interrupt.disabled = !vm.kernels.length || vm.status === 'Releasing';
        change.disabled = recovery(vm) || vm.status === 'Releasing';
        release.textContent = vm.status.startsWith('Release blocked') ? 'Retry Release' : labels.release;
        release.disabled = vm.status === 'Releasing';
        discard.hidden = !recovery(vm);
      }
    };
  }

  const rows = new Map<string, RuntimeRow>();
  function update(): void {
    const state = connection.state;
    const active = state.runtimes.length > 0;
    const accountStatus = (state.signedIn ? 'Signed in to Google Colab.' : 'Not signed in to Google Colab.') +
      ' Sign-in and sign-out apply to all projects for this Linux user.' +
      (active && state.signedIn ? ' Release all runtimes before changing accounts.' : '');
    if (status.textContent !== accountStatus) {
      status.textContent = accountStatus;
    }
    if (error.textContent !== state.error) {
      error.textContent = state.error;
    }
    error.hidden = !state.error;
    login.hidden = state.signedIn;
    logout.hidden = usage.hidden = !state.signedIn;
    login.disabled = logout.disabled = active && state.signedIn;
    empty.hidden = active;
    for (const [id, item] of rows) {
      if (!state.runtimes.some(vm => vm.id === id)) {
        item.section.remove();
        rows.delete(id);
      }
    }
    for (const vm of state.runtimes) {
      let item = rows.get(vm.id);
      if (!item) {
        item = row(vm.id);
        rows.set(vm.id, item);
      }
      item.update(vm);
    }
  }
  update();
  connection.changed.connect(update, body);
  await dialog.launch();
  return choice;
}

async function choose(runtimes: Runtime[], kernel: string): Promise<Runtime | undefined> {
  const target = runtimes.find(vm => vm.kernels.includes(kernel));
  if (target || runtimes.length === 1) {
    return target ?? runtimes[0];
  }
  const items = runtimes.map(name);
  const result = await InputDialog.getItem({ title: 'Select a Colab runtime', items, editable: false });
  return result.button.accept && result.value ? runtimes[items.indexOf(result.value)] : undefined;
}

async function confirm(action: Action, vm: Runtime): Promise<boolean> {
  let warning: string;
  if (action === 'discard') {
    warning = 'This cannot be undone. You can lose every file change that exists only on the VM. ' +
      'JupyterLab will discard recovery information. It cannot stop a VM that no longer matches this assignment. ' +
      'Check Google Colab for running VMs to avoid further charges.';
  } else if (action === 'release') {
    warning = 'Release stops the VM for all clients. Python variables and running processes will be lost. Save your work first.';
  } else if (action === 'interrupt') {
    warning = 'Interrupt code in all notebook and console kernels on this runtime?';
  } else {
    return true;
  }
  const { button } = await showDialog({
    title: `Colab: ${labels[action]}`, body: text(`${name(vm)}\n${details(vm)}\n\n${warning}`),
    buttons: [Dialog.cancelButton(), Dialog.warnButton({ label: labels[action] })], defaultButton: 0
  });
  return button.accept;
}

export function registerManagement(
  app: JupyterFrontEnd, connection: Connection, palette: ICommandPalette, current: () => string
): void {
  async function run(choice: Choice): Promise<void> {
    while (true) {
      const { action } = choice;
      const title = `Colab: ${labels[action]}`;
      try {
        await connection.refresh();
        const { runtimes } = connection.state;
        if (action === 'manage') {
          const selected = await manage(connection);
          if (!selected) {
            return;
          }
          choice = selected;
          continue;
        }
        if (action === 'usage' && !connection.state.signedIn) {
          throw new Error('Sign in to Google Colab to check compute usage.');
        }
        let route: string = action;
        if (action !== 'login' && action !== 'logout' && action !== 'usage') {
          if (!runtimes.length && !choice.id) {
            choice = { action: 'manage' };
            continue;
          }
          const vm = choice.id ? runtimes.find(item => item.id === choice.id) : await choose(runtimes, current());
          if (!vm) {
            if (choice.id) {
              throw new Error('This runtime is no longer available.');
            }
            return;
          }
          choice.id = vm.id;
          if (!await confirm(action, vm)) {
            return;
          }
          route = `runtimes/${encodeURIComponent(vm.id)}/${action}`;
        }
        const progress = Notification.emit(action === 'login' ? 'Complete Google sign-in in your browser.' : `${title}…`,
          'in-progress', { autoClose: false });
        const result = await connection.post<{ usage?: string }>(route, action === 'discard' ? { confirm: true } : {})
          .finally(() => Notification.dismiss(progress));
        if (action === 'usage') {
          await showDialog({
            title, body: text(result.usage || 'Google Colab did not report compute usage.'),
            buttons: [Dialog.okButton({ label: 'Close' })]
          });
        } else if (action === 'login' || action === 'logout') {
          Notification.success(action === 'login' ? 'Signed in to Google Colab for all projects.' : 'Signed out of Google Colab for all projects.', { autoClose: 3000 });
        }
        return;
      } catch (error) {
        const buttons = [Dialog.cancelButton({ label: 'Close' })];
        if (action !== 'manage') {
          buttons.push(Dialog.okButton({ label: labels.manage, actions: ['manage'] }));
        }
        if (action !== 'discard' && action !== 'change') {
          buttons.push(Dialog.okButton({ label: 'Retry' }));
        }
        const { button } = await showDialog({ title, body: text((error as Error).message), buttons, defaultButton: 0 });
        if (!button.accept) {
          return;
        }
        if (button.actions.includes('manage')) {
          choice = { action: 'manage' };
        }
      }
    }
  }

  for (const action of Object.keys(labels) as Action[]) {
    if (action === 'discard') {
      continue;
    }
    const command = `jupyterlab-colab:${action}`;
    app.commands.addCommand(command, {
      label: `Colab: ${labels[action]}`, icon: colabIcon, execute: () => run({ action })
    });
    palette.addItem({ command, category: 'Colab' });
  }
}
