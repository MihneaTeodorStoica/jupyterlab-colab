import type { JupyterFrontEnd } from '@jupyterlab/application';
import { Dialog, showDialog, showErrorMessage } from '@jupyterlab/apputils';
import type { ConsolePanel, IConsoleTracker } from '@jupyterlab/console';
import type { IEditorTracker } from '@jupyterlab/fileeditor';
import type { INotebookTracker, NotebookPanel } from '@jupyterlab/notebook';
import { UUID } from '@lumino/coreutils';
import { MessageHook, MessageLoop } from '@lumino/messaging';
import type { Widget } from '@lumino/widgets';
import type { Connection } from './connection';
import { changed as linksChanged, linked } from './editor';
import { changed as terminalsChanged, terminals } from './terminal';

type Kind = 'notebook' | 'console' | 'editor' | 'terminal';
type Panel = NotebookPanel | ConsolePanel;

interface Lease {
  id: string;
  widget: string;
  kind: Kind;
  kernel: string;
  terminal: string;
  label: string;
  registered: boolean;
  confirmed: boolean;
  pending: Promise<void>;
  hook?: MessageHook;
}

async function confirmInterrupt(label: string, closed: boolean): Promise<boolean> {
  const result = await showDialog({
    title: 'Interrupt running Colab code?',
    body: closed
      ? `${label} closed while its kernel was busy. Cancel keeps the kernel running. You can release it in Manage Runtimes.`
      : `${label} is still running code. Closing the last view interrupts the code, syncs files and shuts down its kernel.`,
    buttons: [Dialog.cancelButton(), Dialog.warnButton({ label: 'Interrupt, sync and close' })],
    defaultButton: 0
  });
  return result.button.accept;
}

export function registerLeases(
  app: JupyterFrontEnd, connection: Connection, notebooks: INotebookTracker,
  consoles: IConsoleTracker, editors: IEditorTracker
): void {
  const browser = connection.browser;
  const live = new Map<Widget, Lease>();
  const deferred = new Set<Lease>();
  let connected = connection.connected;

  function close(view: Lease): Promise<{ busy?: boolean }> {
    return connection.post(`views/${view.id}/close`, { browser, confirmed: view.confirmed });
  }

  // Keep each close behind its own attach. An unrelated busy kernel must not
  // delay registration of a second view or a terminal on the same assignment.
  function send(view: Lease, closing: boolean): void {
    view.pending = view.pending.then(async () => {
      if (!connected) {
        if (closing) deferred.add(view);
        return;
      }
      try {
        if (!closing || !view.registered) {
          const { widget, kind, kernel, terminal } = view;
          await connection.post(`views/${view.id}/attach`, { browser, widget, kind, kernel, terminal });
          view.registered = true;
        }
        if (!closing) return;
        const result = await close(view);
        if (result.busy && await confirmInterrupt(view.label, true)) {
          view.confirmed = true;
          if (connected) await close(view);
          else deferred.add(view);
        }
      } catch (error) {
        if (!connected) {
          if (closing) deferred.add(view);
        } else if (connection.state.runtimes.some(vm =>
          vm.kernels.includes(view.kernel) || vm.terminals.includes(view.terminal))) {
          void showErrorMessage('Check the Colab session in Manage Runtimes', error as Error);
        }
      }
    });
  }

  connection.changed.connect(() => {
    if (connected === connection.connected) return;
    connected = connection.connected;
    if (!connected) return;
    for (const view of live.values()) send(view, false);
    for (const view of deferred) send(view, true);
    deferred.clear();
  });

  function shared(view: Lease): boolean {
    for (const other of live.values()) {
      if (other !== view && other.kernel === view.kernel) return true;
    }
    if (connection.state.views.some(v => v.browser !== browser && v.kernel === view.kernel)) return true;
    for (const model of app.serviceManager.kernels.running()) {
      if (model.id === view.kernel && (model.connections ?? 0) > 1) return true;
    }
    return false;
  }

  function closeHook(panel: Panel, view: Lease): MessageHook {
    let asking = false;
    let forwarding = false;
    async function request(): Promise<void> {
      asking = true;
      try {
        if (!await confirmInterrupt(panel.title.label, false) || live.get(panel) !== view) return;
        view.confirmed = true;
        // Lab creates its save/discard dialog synchronously in the forwarded
        // close. Observe its existing result; only Lab may save or dispose.
        let native: Dialog<unknown> | undefined;
        const remember = (_: unknown, dialog: Dialog<unknown>) => { native = dialog; };
        Dialog.tracker.widgetAdded.connect(remember);
        forwarding = true;
        try {
          panel.close();
        } finally {
          forwarding = false;
          Dialog.tracker.widgetAdded.disconnect(remember);
        }
        if (native && !(await native.launch()).button.accept) view.confirmed = false;
      } finally {
        asking = false;
      }
    }
    return (_, message) => {
      if (message.type !== 'close-request' || forwarding) return true;
      if (asking) return false;
      view.confirmed = false;
      const busy = connection.state.busy.includes(view.kernel) ||
        panel.sessionContext.session?.kernel?.status === 'busy';
      if (!busy || shared(view)) return true;
      void request().catch(error => {
        view.confirmed = false;
        if (error) void showErrorMessage('Could not close the Colab view', error);
      });
      return false;
    };
  }

  function detach(widget: Widget): void {
    const view = live.get(widget);
    if (!view) return;
    live.delete(widget);
    if (view.hook) MessageLoop.removeMessageHook(widget, view.hook);
    if (!widget.isDisposed) view.confirmed = false; // Kernel switch, not an approved close.
    view.label = widget.title.label;
    send(view, true);
  }

  function bind(widget: Widget, kind: Kind, panel?: Panel, terminal = ''): void {
    if (widget.isDisposed || panel?.sessionContext.isRestarting) return;
    const current = panel?.sessionContext.session?.kernel;
    const kernel = current?.name === 'google-colab' ? current.id : '';
    const previous = live.get(widget);
    if (previous?.kernel === kernel && previous.terminal === terminal) return;
    if (previous) detach(widget);
    if (!kernel && !terminal) return;
    const view: Lease = {
      id: UUID.uuid4(), widget: widget.id, kind, kernel, terminal, label: widget.title.label,
      registered: false, confirmed: false, pending: Promise.resolve()
    };
    live.set(widget, view);
    widget.disposed.connect(detach);
    if (panel === widget) {
      view.hook = closeHook(panel, view);
      MessageLoop.installMessageHook(widget, view.hook);
    }
    send(view, false);
  }

  function updateEditors(): void {
    editors.forEach(widget => bind(widget, 'editor', linked.get(widget.id)));
  }
  function updateTerminals(): void {
    terminals.forEach((widget, id) => bind(widget, 'terminal', undefined, id));
  }
  function watch(panel: Panel, kind: 'notebook' | 'console'): void {
    const context = panel.sessionContext;
    const update = () => {
      if (context.isDisposed || panel.isDisposed) return;
      bind(panel, kind, panel);
      if (kind === 'console') updateEditors();
    };
    context.kernelChanged.connect(update, panel);
    context.sessionChanged.connect(update, panel);
    context.statusChanged.connect((_, status) => {
      // An earlier approval does not apply to a new cell started during Save.
      const view = live.get(panel);
      if (view && status === 'idle') view.confirmed = false;
    }, panel);
    context.disposed.connect(() => {
      // SessionContext checks this preference after its disposal signal.
      // Only the lease owner may stop a shared kernel, after the final sync.
      if (context.session?.kernel?.name === 'google-colab' && context.kernelPreference.shutdownOnDispose) {
        context.kernelPreference = { ...context.kernelPreference, shutdownOnDispose: false };
      }
    }, panel);
    // Install our hook after the document manager has adopted a new view.
    queueMicrotask(update);
  }
  function watchNotebook(panel: NotebookPanel): void {
    watch(panel, 'notebook');
    panel.context.saveState.connect((_, state) => {
      const view = live.get(panel);
      if (view && state === 'failed') view.confirmed = false;
    }, panel);
  }
  notebooks.widgetAdded.connect((_, panel) => watchNotebook(panel));
  notebooks.forEach(watchNotebook);
  consoles.widgetAdded.connect((_, panel) => watch(panel, 'console'));
  consoles.forEach(panel => watch(panel, 'console'));
  editors.widgetAdded.connect((_, widget) => bind(widget, 'editor', linked.get(widget.id)));
  linksChanged.connect(updateEditors);
  terminalsChanged.connect(updateTerminals);
  updateEditors();
  updateTerminals();
}
