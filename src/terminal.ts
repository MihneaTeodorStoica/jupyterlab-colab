import { JupyterFrontEnd } from '@jupyterlab/application';
import { ICommandPalette, InputDialog, MainAreaWidget, showErrorMessage } from '@jupyterlab/apputils';
import { URLExt } from '@jupyterlab/coreutils';
import { ILauncher } from '@jupyterlab/launcher';
import { IMainMenu } from '@jupyterlab/mainmenu';
import { ServerConnection, Terminal as Protocol } from '@jupyterlab/services';
import { Terminal } from '@jupyterlab/terminal';
import { ITranslator } from '@jupyterlab/translation';
import { PromiseDelegate } from '@lumino/coreutils';
import { Signal } from '@lumino/signaling';
import { Connection } from './connection';
import { colabIcon } from './icon';

export const terminals = new Map<string, MainAreaWidget>();
export const changed = new Signal<object, void>(terminals);

const command = 'jupyterlab-colab:new-terminal';
const label = 'Colab Terminal';
const unavailable = 'The Colab terminal is no longer available. Check Manage Runtimes before opening another terminal.';

type Launch = { id: string } | { choices: string[] };

export function registerTerminal(
  app: JupyterFrontEnd,
  connection: Connection,
  launcher: ILauncher,
  palette: ICommandPalette,
  menu: IMainMenu,
  translator: ITranslator,
  current: () => string,
  cwd: () => string
): void {
  app.commands.addCommand(command, {
    label,
    caption: 'Open a shell on a Google Colab runtime',
    icon: colabIcon,
    execute: async args => {
      const request = {
        cwd: typeof args.cwd === 'string' ? args.cwd : cwd(),
        kernel: current(), runtime: '', browser: connection.browser
      };
      let result: Launch;
      try {
        result = await connection.post<Launch>('terminals', request);
        if ('choices' in result) {
          const { choices } = result;
          const items = choices.map(id => {
            const vm = connection.state.runtimes.find(runtime => runtime.id === id);
            return vm ? `${vm.hardware} · ${vm.folder} · ${vm.clients.join(', ')} (${id})` : id;
          });
          const selection = await InputDialog.getItem({
            title: 'Choose a Colab runtime', label: 'Runtime', items, okLabel: 'Open Terminal'
          });
          if (!selection.button.accept || !selection.value) {
            return;
          }
          request.runtime = choices[items.indexOf(selection.value)];
          result = await connection.post<{ id: string }>('terminals', request);
        }
      } catch (error) {
        await showErrorMessage(label, (error as Error).message);
        return;
      }

      const { id } = result;
      const session = new ColabTerminal(id, app.serviceManager.serverSettings, connection.browser);
      const content = new Terminal(session, { initialTitle: label }, translator);
      content.title.icon = colabIcon;
      content.title.label = label;
      const widget = new MainAreaWidget({ content, translator });
      session.connectionStatusChanged.connect((_, status) => {
        content.title.label = status === 'connecting' ? `${label} (reconnecting…)` : label;
      });
      widget.disposed.connect(() => {
        session.dispose();
        terminals.delete(id);
        changed.emit();
      });
      terminals.set(id, widget);
      changed.emit();
      app.shell.add(widget, 'main', { activate: true });
      // Leave startup output in the server's bounded backlog until xterm can render it.
      void content.ready.then(() => session.open(), () => {
        widget.dispose();
        void showErrorMessage(label, 'JupyterLab could not load the terminal widget.');
      });
      return widget;
    }
  });
  launcher.add({ command, category: 'Other', rank: 11 });
  menu.fileMenu.newMenu.addGroup([{ command }], 41);
  palette.addItem({ command, category: 'Colab' });
}

/** A browser attachment to an existing shell, never a request to create a shell. */
class ColabTerminal implements Protocol.ITerminalConnection {
  constructor(
    readonly name: string,
    readonly serverSettings: ServerConnection.ISettings,
    private readonly browser: string
  ) {}

  readonly disposed = new Signal<this, void>(this);
  readonly messageReceived = new Signal<this, Protocol.IMessage>(this);
  readonly connectionStatusChanged = new Signal<this, Protocol.ConnectionStatus>(this);
  isDisposed = false;
  connectionStatus: Protocol.ConnectionStatus = 'connecting';

  get model(): Protocol.IModel {
    return { name: this.name };
  }

  open(): void {
    if (this.isDisposed) {
      return;
    }
    window.clearTimeout(this.retry);
    this.socket?.close();
    this.setStatus('connecting');
    // The server retains a detached shell for 60 seconds.
    this.deadline ??= window.setTimeout(() => this.finish(unavailable), 60000);
    const settings = this.serverSettings;
    const query = new URLSearchParams({ browser: this.browser });
    if (settings.appendToken && settings.token) {
      query.set('token', settings.token);
    }
    const url = URLExt.join(settings.wsUrl, 'api/jupyterlab-colab/terminals', this.name, 'ws');
    const socket = this.socket = new settings.WebSocket(`${url}?${query}`);
    socket.onmessage = event => {
      if (socket !== this.socket) {
        return;
      }
      const { type, content } = JSON.parse(event.data);
      if (type === 'ready') {
        window.clearTimeout(this.deadline);
        this.deadline = undefined;
        this.delay = 250;
        // Only geometry can be replayed. Never replay a command, even if the
        // connection failed before its output reached the browser.
        if (this.size) {
          socket.send(this.size);
        }
        this.setStatus('connected');
        this.reconnecting?.resolve();
        this.reconnecting = undefined;
        const pending = this.startup;
        this.startup = undefined;
        pending?.forEach(data => this.input(socket, data));
      } else if (type === 'stdout') {
        this.messageReceived.emit({ type, content });
      } else if (type === 'disconnect') {
        this.messageReceived.emit({ type, content });
        this.finish(content[0]);
      }
    };
    socket.onclose = event => {
      if (socket !== this.socket) {
        return;
      }
      this.socket = undefined;
      if (event.code === 1008) {
        this.finish(unavailable);
        return;
      }
      this.setStatus('connecting');
      this.retry = window.setTimeout(() => this.open(), this.delay);
      this.delay = Math.min(5000, this.delay * 2);
    };
  }

  send(message: Protocol.IMessage): void {
    if (this.isDisposed) {
      return;
    }
    const socket = this.connectionStatus === 'connected' && this.socket?.readyState === WebSocket.OPEN
      ? this.socket : undefined;
    if (message.type === 'set_size') {
      this.size = JSON.stringify(message);
      socket?.send(this.size);
      return;
    }
    const data = message.content?.[0];
    if (message.type !== 'stdin' || typeof data !== 'string') {
      return;
    }
    if (socket) {
      this.input(socket, data);
    } else if (this.startup && this.buffered + data.length <= 65536) {
      this.buffered += data.length;
      this.startup.push(data);
    } else {
      // Discard the entire startup batch on overflow, not a command suffix.
      this.startup = undefined;
      void showErrorMessage(label, 'Input was not sent. Wait for the terminal to connect before typing.');
    }
  }

  reconnect(): Promise<void> {
    if (this.isDisposed) {
      return Promise.reject(new Error(unavailable));
    }
    if (!this.reconnecting) {
      this.reconnecting = new PromiseDelegate<void>();
      this.open();
    }
    return this.reconnecting.promise;
  }

  async shutdown(): Promise<void> {
    this.dispose();
  }

  dispose(): void {
    if (this.isDisposed) {
      return;
    }
    this.isDisposed = true;
    window.clearTimeout(this.retry);
    window.clearTimeout(this.deadline);
    this.socket?.close();
    this.socket = undefined;
    this.startup = undefined;
    this.setStatus('disconnected');
    this.reconnecting?.reject(new Error(unavailable));
    this.reconnecting = undefined;
    this.disposed.emit();
    Signal.clearData(this);
  }

  private finish(error?: string): void {
    this.dispose();
    if (error) {
      void showErrorMessage(label, error);
    }
  }

  private setStatus(status: Protocol.ConnectionStatus): void {
    if (status !== this.connectionStatus) {
      this.connectionStatus = status;
      this.connectionStatusChanged.emit(status);
    }
  }

  private input(socket: WebSocket, data: string): void {
    // Stay below the 1 MiB UTF-8 limit, including for large Unicode pastes.
    for (let offset = 0; offset < data.length;) {
      let end = Math.min(offset + 256 * 1024, data.length);
      if (end < data.length && /[\uD800-\uDBFF]/.test(data[end - 1])) {
        end--;
      }
      socket.send(JSON.stringify({ type: 'stdin', content: [data.slice(offset, end)] }));
      offset = end;
    }
  }

  private socket?: WebSocket;
  private reconnecting?: PromiseDelegate<void>;
  private size?: string;
  private startup?: string[] = [];
  private buffered = 0;
  private delay = 250;
  private retry?: number;
  private deadline?: number;
}
