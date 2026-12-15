import type { JupyterFrontEnd } from '@jupyterlab/application';
import { Dialog, InputDialog, showDialog } from '@jupyterlab/apputils';
import type { IDocumentManager } from '@jupyterlab/docmanager';
import type { DocumentRegistry } from '@jupyterlab/docregistry';
import type { IStatusBar } from '@jupyterlab/statusbar';
import { Signal } from '@lumino/signaling';
import { Widget } from '@lumino/widgets';
import type { Connection, Runtime } from './connection';

type SyncRuntime = Runtime & {
  versions?: Record<string, { local: string | null; remote: string | null }>;
};

function trackEditors(
  app: JupyterFrontEnd, docs: IDocumentManager, connection: Connection,
  item: Widget, report: (error: string) => void
) {
  const contexts = new Set<DocumentRegistry.Context>();
  let paths: string[] = [];
  let pending = Promise.resolve();
  let online = false;

  // Order requests so a slow save response cannot undo a later dirty event.
  function publish(): Promise<void> {
    const snapshot = paths;
    pending = pending.then(async () => {
      if (!online || snapshot !== paths || item.isDisposed) {
        return;
      }
      try {
        await connection.post('editors', { browser: connection.browser, paths: snapshot });
        report('');
      } catch (error) {
        report(`Cannot protect unsaved files. ${(error as Error).message}`);
      }
    });
    return pending;
  }

  function update(): void {
    const dirty = new Set<string>();
    for (const context of contexts) {
      const path = context.localPath;
      if (context.model.dirty && path === context.path &&
          !path.endsWith('.ipynb') && !/(^|\/)\./.test(path)) {
        dirty.add(path);
      }
    }
    if (paths.length !== dirty.size || paths.some(path => !dirty.has(path))) {
      paths = [...dirty];
      void publish();
    }
  }

  function observe(widget: Widget): void {
    const context = docs.contextForWidget(widget);
    if (!context || context.isDisposed || contexts.has(context) || item.isDisposed) {
      return;
    }
    contexts.add(context);
    context.model.stateChanged.connect((_, change) => {
      if (change.name === 'dirty') {
        update();
      }
    }, item);
    context.saveState.connect(update, item);
    context.pathChanged.connect(update, item);
    // Several views can share one document. Only the last close disposes it.
    context.disposed.connect(() => {
      contexts.delete(context);
      update();
    }, item);
    if (context.model.dirty) {
      update();
    }
  }

  // The document manager adopts each widget after the factory emits this signal.
  function created(_: unknown, widget: Widget): void {
    queueMicrotask(() => observe(widget));
  }
  for (const factory of docs.registry.widgetFactories()) {
    factory.widgetCreated.connect(created, item);
  }
  docs.registry.changed.connect((_, change) => {
    if (change.type === 'widgetFactory' && change.change === 'added' && change.name) {
      docs.registry.getWidgetFactory(change.name)?.widgetCreated.connect(created, item);
    }
  }, item);
  for (const widget of app.shell.widgets('main')) {
    observe(widget);
  }
  connection.changed.connect(() => {
    const connected = connection.connected;
    if (connected !== online) {
      online = connected;
      if (online) {
        void publish();
      }
    }
  }, item);
  return {
    publish,
    async ready() {
      let sent;
      do {
        sent = pending;
        await sent;
      } while (sent !== pending);
    }
  };
}

function summary(vm: Runtime): string {
  const count = vm.conflicts.length;
  return [
    vm.hardware + (vm.highRam ? ' High RAM' : ''), vm.status, vm.progress,
    count ? `${count} conflict${count === 1 ? '' : 's'}` : '', vm.error
  ].filter(Boolean).join(' · ');
}

async function select(title: string, items: string[]): Promise<string | null> {
  if (items.length === 1) {
    return items[0];
  }
  const result = await InputDialog.getItem({ title, items, editable: false });
  return result.button.accept ? result.value : null;
}

function details(...lines: string[]): Widget {
  const body = new Widget();
  body.node.style.whiteSpace = 'pre-wrap';
  body.node.style.overflowWrap = 'anywhere';
  body.node.textContent = lines.filter(Boolean).join('\n');
  return body;
}

async function chooseVersion(vm: SyncRuntime) {
  const path = await select('Select a file to resolve', vm.conflicts);
  if (!path) {
    return;
  }
  const version = vm.versions?.[path];
  const { button } = await showDialog({
    title: 'Resolve Colab conflict',
    body: details(vm.folder, path,
      `Local: ${version ? version.local ?? 'Absent' : 'Version unavailable'}`,
      `Remote: ${version ? version.remote ?? 'Absent' : 'Version unavailable'}`,
      'Keep one version on both sides, or save both versions as separate files.'),
    defaultButton: 0,
    buttons: [
      Dialog.cancelButton(),
      Dialog.okButton({ label: 'Keep local', actions: ['local'] }),
      Dialog.okButton({ label: 'Keep remote', actions: ['remote'] }),
      Dialog.okButton({ label: 'Save both', actions: ['both'] })
    ]
  });
  if (button.accept) {
    return { path, choice: button.actions[0] };
  }
}

export function registerStatus(
  app: JupyterFrontEnd, connection: Connection, status: IStatusBar, docs: IDocumentManager
): void {
  const button = document.createElement('button');
  button.type = 'button';
  button.setAttribute('aria-haspopup', 'dialog');
  button.setAttribute('aria-live', 'polite');
  button.style.cssText = 'background:transparent;color:inherit;font:inherit;border:0;cursor:pointer;max-width:40vw;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
  const item = new Widget({ node: button });
  const changed = new Signal<Widget, void>(item);
  let editorError = '';

  function render(): void {
    const { runtimes, error } = connection.state;
    const primary = runtimes.find(vm => vm.error || vm.conflicts.length) ??
      runtimes.find(vm => vm.status !== 'Synced') ?? runtimes[0];
    const extra = runtimes.length > 1 ? ` (+${runtimes.length - 1})` : '';
    const label = editorError || error || (primary ? summary(primary) + extra : '');
    const text = label ? `Colab · ${label}` : '';
    if (button.textContent !== text) {
      button.textContent = text;
      changed.emit(undefined);
    }
    button.title = ['Colab sync details', editorError, error,
      ...runtimes.map(vm => `${vm.folder}: ${summary(vm)}`)].filter(Boolean).join('\n');
  }

  const editors = trackEditors(app, docs, connection, item, error => {
    editorError = error;
    render();
  });
  connection.changed.connect(render, item);
  render();
  status.registerStatusItem('jupyterlab-colab:sync', {
    item, align: 'left', priority: 1,
    isActive: () => !!button.textContent, activeStateChanged: changed
  });

  async function open(): Promise<void> {
    const { runtimes, error } = connection.state;
    if (!connection.connected) {
      await showDialog({
        title: 'Colab sync', body: details(error, editorError),
        buttons: [Dialog.okButton({ label: 'Close' })]
      });
      return;
    }
    if (editorError || !runtimes.length) {
      const { button } = await showDialog({
        title: 'Colab sync', body: details(editorError, error),
        buttons: [Dialog.cancelButton({ label: 'Close' }), Dialog.okButton({ label: 'Retry' })]
      });
      if (button.accept) {
        if (editorError) {
          await editors.publish();
        } else {
          await connection.refresh();
        }
      }
      return;
    }
    const options = runtimes.map((vm, index) => `${index + 1}. ${vm.folder} · ${summary(vm)}`);
    const selected = await select('Select a Colab runtime', options);
    if (!selected) {
      return;
    }
    const id = runtimes[options.indexOf(selected)].id;
    const vm: SyncRuntime | undefined = connection.state.runtimes.find(runtime => runtime.id === id);
    if (!vm) {
      return;
    }
    const retry = vm.error && !vm.conflicts.length;
    const buttons = [
      Dialog.cancelButton({ label: 'Close' }),
      vm.status === 'Syncing'
        ? Dialog.okButton({ label: 'Cancel sync', actions: ['cancel'] })
        : Dialog.okButton({ label: retry ? 'Retry sync' : 'Sync Now', actions: ['sync'] })
    ];
    if (vm.conflicts.length) {
      buttons.push(Dialog.okButton({ label: 'Resolve conflict', actions: ['resolve'] }));
    }
    const { button } = await showDialog({
      title: 'Colab sync', body: details(vm.folder, summary(vm), error, ...vm.conflicts),
      buttons, defaultButton: 0
    });
    if (!button.accept) {
      return;
    }
    const action = button.actions[0];
    const resolution = action === 'resolve' ? await chooseVersion(vm) : undefined;
    if (action === 'resolve' && !resolution) {
      return;
    }
    if (action !== 'cancel') {
      await editors.ready();
      if (editorError || !connection.connected) {
        return;
      }
    }
    if (resolution) {
      const current: SyncRuntime | undefined = connection.state.runtimes.find(runtime => runtime.id === id);
      const before = vm.versions?.[resolution.path];
      const now = current?.versions?.[resolution.path];
      if (!current?.conflicts.includes(resolution.path) ||
          before?.local !== now?.local || before?.remote !== now?.remote) {
        throw new Error('The conflict changed. Check both versions again.');
      }
    }
    await connection.post(`runtimes/${encodeURIComponent(id)}/${action}`, resolution ?? {});
  }

  button.onclick = async () => {
    while (!item.isDisposed) {
      try {
        await open();
        return;
      } catch (error) {
        const result = await showDialog({
          title: 'Colab sync', body: (error as Error).message,
          buttons: [Dialog.cancelButton({ label: 'Close' }), Dialog.okButton({ label: 'Retry' })]
        });
        // Reopen the current state. Never replay a stale resolution.
        if (!result.button.accept) {
          return;
        }
      }
    }
  };
}
