import { JupyterFrontEnd } from '@jupyterlab/application';
import { ICommandPalette, showErrorMessage, ToolbarButton } from '@jupyterlab/apputils';
import { ConsolePanel, IConsoleTracker } from '@jupyterlab/console';
import { PathExt } from '@jupyterlab/coreutils';
import { IDocumentManager } from '@jupyterlab/docmanager';
import { IDocumentWidget } from '@jupyterlab/docregistry';
import { FileEditor, IEditorTracker } from '@jupyterlab/fileeditor';
import { ILauncher } from '@jupyterlab/launcher';
import { IMainMenu } from '@jupyterlab/mainmenu';
import { IStateDB } from '@jupyterlab/statedb';
import { Signal } from '@lumino/signaling';
import { Connection, Runtime } from './connection';
import { colabIcon } from './icon';

type Editor = IDocumentWidget<FileEditor>;
const command = 'jupyterlab-colab:new-python-file';
const stateKey = 'jupyterlab-colab:editor-paths';
const kernelName = 'google-colab';

export const linked = new Map<string, ConsolePanel>();
export const changed = new Signal<object, void>(linked);

function associate(widget: Editor, panel?: ConsolePanel): void {
  if (linked.get(widget.id) === panel) return;
  if (panel) linked.set(widget.id, panel);
  else linked.delete(widget.id);
  changed.emit(undefined);
}

function runFile(runtime: Runtime, path: string): string {
  const prefix = runtime.relative ? `${runtime.relative}/` : '';
  const relative = path.slice(prefix.length);
  if (!path.startsWith(prefix) || !relative.endsWith('.py') || relative.includes('\\') ||
      relative.split('/').some(part => !part || part.startsWith('.'))) {
    throw new Error('Save the Python file in the folder shared with this runtime.');
  }
  // Use the absolute mirror path even after %cd. IPython parses %run arguments
  // with shlex, but expands $names and evaluates {expressions} *before* shlex.
  const remote = `${runtime.directory}/${relative}`;
  const argument = `'${remote.replaceAll("'", "'\"'\"'")}'`;
  if (/[$\r\n{}]/.test(argument)) {
    // Call the same line magic directly, bypassing interpolation and line splitting.
    return `get_ipython().find_line_magic('run')(${JSON.stringify(argument)})`;
  }
  return `%run ${argument}`;
}

export function registerEditor(
  app: JupyterFrontEnd, connection: Connection, launcher: ILauncher, palette: ICommandPalette,
  menu: IMainMenu, docs: IDocumentManager, editors: IEditorTracker, consoles: IConsoleTracker,
  state: IStateDB, cwd: () => string
): void {
  const paths = new Set<string>();
  const tagged = new WeakSet<Editor>();
  const opening = new Map<string, Promise<ConsolePanel>>();
  const { commands } = app;

  // Match console:inject's lookup exactly. Never let it pick a local console
  // that happens to have the same path as our editor.
  function consoleFor(path: string): ConsolePanel | undefined {
    return consoles.find(panel => panel.sessionContext.path === path ||
      panel.sessionContext.session?.path === path);
  }

  function openConsole(widget: Editor): Promise<ConsolePanel> {
    const { path } = widget.context;
    const pending = opening.get(path);
    if (pending) return pending;
    const panel = commands.execute('console:create', {
      path, name: PathExt.basename(path), ref: widget.id, insertMode: 'split-bottom',
      activate: false, kernelPreference: { name: kernelName, autoStartDefault: false }
    }).finally(() => opening.delete(path));
    opening.set(path, panel);
    return panel;
  }

  async function run(widget: Editor): Promise<void> {
    await widget.content.ready;
    const { context } = widget;
    const { path } = context;
    const { editor } = widget.content;
    const selection = editor.getSelection();
    const start = editor.getOffsetAt(selection.start);
    const end = editor.getOffsetAt(selection.end);
    let code = start === end ? '' : editor.model.sharedModel.getSource().substring(start, end);
    if (!code && context.model.dirty) await context.save();
    if (widget.isDisposed || context.path !== path) return;

    const panel = linked.get(widget.id) ?? consoleFor(path) ?? await openConsole(widget);
    await panel.sessionContext.ready;
    if (widget.isDisposed || panel.isDisposed) return;
    const kernel = panel.sessionContext.session?.kernel;
    if (kernel?.name !== kernelName) {
      throw new Error('Select Python (Google Colab) in the linked console, then try again.');
    }
    associate(widget, panel);
    if (!code) {
      let vm = connection.state.runtimes.find(item => item.kernels.includes(kernel.id));
      if (!vm) {
        // The new session response can arrive before the first runtime event.
        await connection.refresh();
        vm = connection.state.runtimes.find(item => item.kernels.includes(kernel.id));
      }
      if (!vm) throw new Error('The Colab runtime disconnected. Reconnect the console and try again.');
      code = runFile(vm, path);
      await connection.post(`runtimes/${vm.id}/sync`);
      if (context.model.dirty) throw new Error('The file changed during sync. Run it again to use the latest edits.');
    }
    if (widget.isDisposed || panel.isDisposed) return;
    if (path !== context.path || consoleFor(path) !== panel || panel.sessionContext.session?.kernel !== kernel) {
      throw new Error('The file or linked console changed. Check the console and try again.');
    }
    await commands.execute('console:inject', { path, code, activate: !panel.isVisible });
  }

  function addEditor(widget: Editor): void {
    if (!paths.has(widget.context.path) || tagged.has(widget)) return;
    tagged.add(widget);
    widget.title.icon = colabIcon;
    const button = new ToolbarButton({
      label: 'Run in Colab', icon: colabIcon, noFocusOnClick: true,
      tooltip: 'Run the selection, or save and run the entire file in Google Colab',
      onClick: async () => {
        if (!button.enabled) return;
        button.enabled = false;
        try {
          await run(widget);
        } catch (error) {
          await showErrorMessage('Cannot run in Colab', error as Error);
        } finally {
          if (!button.isDisposed) button.enabled = true;
        }
      }
    });
    widget.toolbar.addItem('run-in-colab', button);
    const panel = consoleFor(widget.context.path);
    if (panel?.sessionContext.session?.kernel?.name === kernelName) associate(widget, panel);
    widget.disposed.connect(() => associate(widget));
    widget.context.pathChanged.connect(async (_, path) => {
      const session = linked.get(widget.id)?.sessionContext.session;
      if (!session) return;
      try {
        await session.setPath(path);
        await session.setName(PathExt.basename(path));
      } catch (error) {
        await showErrorMessage('Cannot rename the linked Colab console', error as Error);
      }
    }, widget);
  }

  function watchConsole(panel: ConsolePanel): void {
    const update = () => {
      const active = !panel.isDisposed && panel.sessionContext.session?.kernel?.name === kernelName;
      editors.forEach(widget => {
        if (!tagged.has(widget)) return;
        if (active && widget.context.path === panel.sessionContext.path) associate(widget, panel);
        else if (!active && linked.get(widget.id) === panel) associate(widget);
      });
    };
    panel.sessionContext.kernelChanged.connect(update);
    panel.disposed.connect(update);
    update();
  }

  const restored = state.fetch(stateKey).then(saved => {
    if (Array.isArray(saved)) {
      for (const path of saved) if (typeof path === 'string') paths.add(path);
    }
    editors.widgetAdded.connect((_, widget) => addEditor(widget));
    editors.forEach(addEditor);
    consoles.widgetAdded.connect((_, panel) => watchConsole(panel));
    consoles.forEach(watchConsole);
    // Follow renames and deletions even when the editor is closed, including
    // changes to a parent directory. Do not tag unrelated .py files.
    docs.services.contents.fileChanged.connect((_, change) => {
      const from = change.oldValue?.path;
      if (!from || (change.type !== 'rename' && change.type !== 'delete')) return;
      const affected = [...paths].filter(path => path === from || path.startsWith(`${from}/`));
      if (!affected.length) return;
      const to = change.newValue?.path;
      for (const path of affected) {
        paths.delete(path);
        if (to) paths.add(to + path.slice(from.length));
      }
      void state.save(stateKey, [...paths]);
    });
  });

  commands.addCommand(command, {
    label: 'Colab Python File', icon: colabIcon,
    caption: 'Create a local Python file to run in Google Colab',
    execute: async args => {
      const path = typeof args.cwd === 'string' ? args.cwd : cwd();
      await restored;
      const model = await commands.execute('docmanager:new-untitled', { path, type: 'file', ext: '.py' });
      if (!model) return;
      paths.add(model.path);
      await state.save(stateKey, [...paths]);
      const widget: Editor = await commands.execute('docmanager:open', { path: model.path, factory: 'Editor' });
      widget.isUntitled = true;
      addEditor(widget);
      return widget;
    }
  });
  launcher.add({ command, category: 'Other', rank: 4 });
  menu.fileMenu.newMenu.addItem({ command, rank: 32 });
  palette.addItem({ command, category: 'Colab' });
}
