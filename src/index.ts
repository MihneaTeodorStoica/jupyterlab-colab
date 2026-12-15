import { JupyterFrontEndPlugin } from '@jupyterlab/application';
import { ICommandPalette } from '@jupyterlab/apputils';
import { IConsoleTracker } from '@jupyterlab/console';
import { IDocumentManager } from '@jupyterlab/docmanager';
import { IDefaultFileBrowser } from '@jupyterlab/filebrowser';
import { IEditorTracker } from '@jupyterlab/fileeditor';
import { ILauncher } from '@jupyterlab/launcher';
import { IMainMenu } from '@jupyterlab/mainmenu';
import { INotebookTracker } from '@jupyterlab/notebook';
import { IStateDB } from '@jupyterlab/statedb';
import { IStatusBar } from '@jupyterlab/statusbar';
import { ITranslator } from '@jupyterlab/translation';
import { Connection } from './connection';
import { registerEditor, linked } from './editor';
import { registerLeases } from './leases';
import { registerManagement } from './manage';
import { registerStatus } from './status';
import { registerTerminal } from './terminal';

const plugin: JupyterFrontEndPlugin<void> = {
  id: 'jupyterlab-colab:plugin', autoStart: true,
  requires: [ICommandPalette, IStatusBar, IDocumentManager, ILauncher, IMainMenu,
    INotebookTracker, IConsoleTracker, IEditorTracker, IStateDB, ITranslator, IDefaultFileBrowser],
  activate(app, palette: ICommandPalette, status: IStatusBar, docs: IDocumentManager,
           launcher: ILauncher, menu: IMainMenu, notebooks: INotebookTracker,
           consoles: IConsoleTracker, editors: IEditorTracker, state: IStateDB,
           translator: ITranslator, browser: IDefaultFileBrowser) {
    const connection = new Connection(app);
    connection.start();
    const current = () => {
      const widget = app.shell.currentWidget;
      if (!widget) return '';
      const panel = notebooks.find(p => p === widget) ?? consoles.find(p => p === widget) ?? linked.get(widget.id);
      const kernel = panel?.sessionContext.session?.kernel;
      return kernel?.name === 'google-colab' ? kernel.id : '';
    };
    registerStatus(app, connection, status, docs);
    const cwd = () => browser.model.path;
    registerEditor(app, connection, launcher, palette, menu, docs, editors, consoles, state, cwd);
    registerTerminal(app, connection, launcher, palette, menu, translator, current, cwd);
    registerManagement(app, connection, palette, current);
    registerLeases(app, connection, notebooks, consoles, editors);
  }
};
export default plugin;
