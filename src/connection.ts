import { JupyterFrontEnd } from '@jupyterlab/application';
import { Dialog, showDialog } from '@jupyterlab/apputils';
import { URLExt } from '@jupyterlab/coreutils';
import { ServerConnection } from '@jupyterlab/services';
import { UUID } from '@lumino/coreutils';
import { Signal } from '@lumino/signaling';
import { Widget } from '@lumino/widgets';

export interface Runtime {
  id: string;
  folder: string;
  relative: string;
  directory: string;
  hardware: string;
  highRam: boolean;
  kernels: string[];
  terminals: string[];
  status: string;
  error: string;
  clients: string[];
  conflicts: string[];
  progress: string;
}

export interface Request {
  id: string;
  kernel: string;
  document: string;
  folders: string[];
  folder: string;
  hardware: string;
  highRam: boolean;
  reason: string;
  clients: string[];
}

export interface State {
  signedIn: boolean;
  requests: Request[];
  options: { name: string; fixed: boolean }[];
  runtimes: Runtime[];
  views: { id: string; browser: string; widget: string; kernel: string; terminal: string; kind: string }[];
  busy: string[];
  error: string;
}

const api = 'api/jupyterlab-colab';
const unavailable = 'Cannot reach the JupyterLab Colab extension. Check the server connection and try again.';

export class Connection {
  constructor(private readonly app: JupyterFrontEnd) {}

  readonly browser = UUID.uuid4();
  readonly changed = new Signal<Connection, void>(this);
  state: State = { signedIn: false, requests: [], options: [], runtimes: [], views: [], busy: [], error: '' };

  get connected(): boolean {
    return this.online;
  }

  start(): void {
    if (this.started || this.disposed) {
      return;
    }
    this.started = true;
    window.addEventListener('focus', this.schedule);
    document.addEventListener('visibilitychange', this.schedule);
    this.app.shell.currentChanged?.connect(this.schedule, this);
    this.open();
  }

  dispose(): void {
    this.disposed = true;
    window.removeEventListener('focus', this.schedule);
    document.removeEventListener('visibilitychange', this.schedule);
    Signal.clearData(this);
    window.clearTimeout(this.reconnect);
    this.socket?.close();
    this.socket = undefined;
    this.dialog?.reject();
  }

  post<T = any>(route: string, body: object = {}): Promise<T> {
    return this.request<T>(route, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
  }

  async refresh(): Promise<void> {
    const revision = this.revision;
    const state = await this.request<State>('state', { method: 'GET' });
    // Do not replace a more recent push with a delayed snapshot.
    if (!this.disposed && revision === this.revision) {
      this.update(state);
    }
  }

  private async request<T>(route: string, init: RequestInit): Promise<T> {
    const settings = this.app.serviceManager.serverSettings;
    const url = URLExt.join(settings.baseUrl, api, route);
    const response = await ServerConnection.makeRequest(url, init, settings).catch(() => {
      throw new Error(unavailable);
    });
    // Only the extension's 400 response contains a user-facing error. Never
    // render a proxy's HTML, a traceback or a provider response in a dialog.
    const result = await response.json().catch(() => null);
    if (response.status === 400 && typeof result?.error === 'string') {
      throw new Error(result.error);
    }
    if (!response.ok || result === null) {
      throw new Error(unavailable);
    }
    return result;
  }

  private open(): void {
    const settings = this.app.serviceManager.serverSettings;
    const query = new URLSearchParams({ browser: this.browser });
    if (settings.appendToken && settings.token) {
      query.set('token', settings.token);
    }
    const url = URLExt.join(settings.wsUrl, api, 'events');
    const socket = new settings.WebSocket(`${url}?${query}`);
    this.socket = socket;
    socket.onmessage = event => {
      if (socket !== this.socket) {
        return;
      }
      // The first event is also a complete snapshot after a reconnect.
      this.online = true;
      this.delay = 1000;
      this.update(JSON.parse(event.data));
    };
    socket.onclose = () => {
      if (socket !== this.socket) {
        return;
      }
      this.socket = undefined;
      this.online = false;
      this.dialog?.reject();
      this.update({ ...this.state, error: 'Disconnected from JupyterLab Colab. Reconnecting…' });
      this.reconnect = window.setTimeout(() => this.open(), this.delay);
      this.delay = Math.min(this.delay * 2, 15000);
    };
  }

  private update(state: State): void {
    this.revision++;
    const previous = this.state;
    this.state = state;
    if (this.dialog) {
      if (!this.pending(this.dialog.request.id)) {
        this.dialog.reject();
      } else if (
        previous.signedIn !== state.signedIn ||
        previous.runtimes.length !== state.runtimes.length
      ) {
        this.dialog.updateAccount();
      }
    }
    this.changed.emit(undefined);
    this.schedule();
  }

  private pending(id: string): boolean {
    return this.state.requests.some(request => request.id === id);
  }

  private schedule = (): void => {
    if (!this.online || !this.state.requests.length || this.disposed) {
      return;
    }
    this.scheduled = true;
    if (!this.processing) {
      void this.process();
    }
  };

  private async process(): Promise<void> {
    this.processing = true;
    try {
      while (this.scheduled && this.online && !this.disposed && document.hasFocus()) {
        this.scheduled = false;
        const socket = this.socket;
        const current = this.app.shell.currentWidget as (Widget & {
          context?: { path: string };
          sessionContext?: { path: string };
        }) | null;
        const path = current?.context?.path ?? current?.sessionContext?.path;
        // Prefer the active document, but don't wait for app.restored: a
        // restored notebook can itself be waiting for this decision.
        const requests = this.state.requests;
        const match = requests.find(request => request.document === path);
        if (match) {
          await this.prompt(match);
        }
        for (const request of requests) {
          if (socket !== this.socket || !document.hasFocus()) {
            break;
          }
          if (request !== match && this.pending(request.id)) {
            await this.prompt(request);
          }
        }
      }
    } finally {
      this.processing = false;
    }
  }

  private async prompt(request: Request): Promise<void> {
    const socket = this.socket;
    const route = `requests/${encodeURIComponent(request.id)}/resolve`;
    try {
      await this.post(route, { action: 'claim', browser: this.browser });
    } catch (error) {
      // Another Lab view can win the claim or the launch can expire. If we
      // lost the response instead, reconnect to recover the pending claim.
      if ((error as Error).message === unavailable && socket === this.socket) {
        socket?.close();
      }
      return;
    }
    if (socket !== this.socket || !this.pending(request.id)) {
      return;
    }
    this.dialog = new ConsentDialog(this, request);
    const result = await this.dialog.launch();
    this.dialog = undefined;
    if (socket !== this.socket || !this.pending(request.id)) {
      return;
    }
    const decision = result.button.accept
      ? { action: 'connect', ...result.value }
      : { action: 'cancel' };
    try {
      await this.post(route, { browser: this.browser, ...decision });
    } catch (error) {
      await showDialog({
        title: 'Colab connection',
        body: (error as Error).message,
        buttons: [Dialog.okButton({ label: 'Close' })]
      });
      // Ask again only if the server still needs a decision. A failed
      // response is not permission to repeat a Connect request.
      await this.refresh().catch(() => socket?.close());
    }
  }

  private socket?: WebSocket;
  private dialog?: ConsentDialog;
  private reconnect?: number;
  private delay = 1000;
  private revision = 0;
  private started = false;
  private disposed = false;
  private online = false;
  private scheduled = false;
  private processing = false;
}

type Selection = Pick<Request, 'folder' | 'hardware' | 'highRam'>;

class ConsentForm extends Widget {
  readonly account = document.createElement('div');
  readonly accountAction = document.createElement('button');
  readonly error = document.createElement('div');
  private readonly folder = document.createElement('select');
  private readonly hardware = document.createElement('select');
  private readonly highRam = document.createElement('input');

  constructor(request: Request, options: State['options']) {
    super();
    this.node.style.width = 'min(32rem, 75vw)';
    this.node.style.gap = '0.75em';
    this.node.style.overflowWrap = 'anywhere';
    const documentName = document.createElement('strong');
    documentName.textContent = request.document || 'Colab workspace';
    this.node.append(documentName);
    if (request.reason === 'Change Runtime') {
      this.node.append('This will stop the current VM and start a replacement. Python variables and running processes will be lost. Cancel to keep the current VM.');
    } else if (request.reason && request.reason !== 'Connect') {
      this.node.append(request.reason);
    }
    if (request.clients.length) {
      const affected = document.createElement('div');
      affected.textContent = `Affected clients: ${request.clients.join(', ')}`;
      this.node.append(affected);
    }

    this.account.setAttribute('role', 'status');
    this.accountAction.type = 'button';
    this.accountAction.style.alignSelf = 'start';
    this.error.setAttribute('role', 'alert');
    this.error.style.color = 'var(--jp-error-color1)';
    this.error.hidden = true;
    this.node.append(this.account, this.accountAction,
      'Sign-in and sign-out apply to all projects for this Linux user.', this.error);

    const folderPath = document.createElement('div');
    folderPath.setAttribute('role', 'status');
    folderPath.style.fontFamily = 'var(--jp-code-font-family)';
    this.select('Local folder', this.folder, request.folders, request.folder);
    this.folder.onchange = () => { folderPath.textContent = this.folder.value; };
    folderPath.textContent = this.folder.value;
    this.node.append(folderPath, 'Colab copies eligible files and subfolders to the VM and syncs changes and deletions both ways. Notebooks, hidden files and symbolic links stay local.');

    this.select('Runtime type', this.hardware, options.map(option => option.name), request.hardware || 'T4');
    const ramLabel = document.createElement('label');
    this.highRam.type = 'checkbox';
    this.highRam.checked = request.highRam;
    ramLabel.append(this.highRam, ' High RAM');
    const fixed = document.createElement('span');
    fixed.textContent = ' (memory is fixed for this runtime)';
    ramLabel.append(fixed);
    const updateRam = () => {
      const option = options.find(item => item.name === this.hardware.value);
      this.highRam.disabled = !!option?.fixed;
      if (this.highRam.disabled) {
        this.highRam.checked = false;
      }
      fixed.hidden = !this.highRam.disabled;
    };
    this.hardware.onchange = updateRam;
    updateRam();
    this.node.append(ramLabel, 'Connecting may use Colab compute units. Availability depends on your Google account.');
  }

  getValue(): Selection {
    return { folder: this.folder.value, hardware: this.hardware.value, highRam: this.highRam.checked };
  }

  private select(label: string, field: HTMLSelectElement, values: string[], selected: string): void {
    const container = document.createElement('label');
    field.required = true;
    field.style.width = '100%';
    for (const value of values) {
      field.add(new Option(value, value));
    }
    field.value = selected;
    container.append(label, field);
    this.node.append(container);
  }
}

class ConsentDialog extends Dialog<Selection> {
  constructor(private connection: Connection, readonly request: Request) {
    const form = new ConsentForm(request, connection.state.options);
    const change = request.reason === 'Change Runtime';
    const title = change ? 'Change Colab runtime' : 'Connect to Google Colab';
    super({
      title,
      body: form,
      focusNodeSelector: connection.state.signedIn ? 'select' : 'button',
      buttons: [
        Dialog.cancelButton(),
        change ? Dialog.warnButton({ label: 'Change Runtime' }) : Dialog.okButton({ label: 'Connect' })
      ]
    });
    this.node.ariaLabel = title;
    this.form = form;
    form.accountAction.onclick = () => void this.changeAccount();
    this.updateAccount();
  }

  updateAccount(): void {
    const { signedIn, runtimes } = this.connection.state;
    const { account, accountAction } = this.form;
    const active = runtimes.length > 0;
    const status = signedIn ? 'Signed in to Google Colab.' : 'Sign in to choose a Google account.';
    account.textContent = this.busy || (active
      ? `${status} Release active runtimes before changing accounts.`
      : status);
    accountAction.textContent = signedIn ? 'Sign out of all projects' : 'Sign in with Google';
    accountAction.disabled = (active && signedIn) || !!this.busy;
    account.classList.toggle('jp-mod-error', !signedIn || !!this.busy);
    this._checkValidation();
  }

  protected _evtKeydown(event: KeyboardEvent): void {
    // Choosing an option with Enter must not authorize a new VM.
    if (event.key === 'Enter' && this.form.node.contains(event.target as Node)) {
      return;
    }
    super._evtKeydown(event);
  }

  private async changeAccount(): Promise<void> {
    const signedIn = this.connection.state.signedIn;
    this.busy = signedIn ? 'Signing out…' : 'Complete sign-in in your browser, then return to JupyterLab.';
    this.form.error.hidden = true;
    this.updateAccount();
    try {
      await this.connection.post(signedIn ? 'logout' : 'login');
      await this.connection.refresh();
    } catch (error) {
      this.form.error.textContent = (error as Error).message;
      this.form.error.hidden = false;
    } finally {
      this.busy = '';
      if (!this.isDisposed) {
        this.updateAccount();
      }
    }
  }

  private readonly form: ConsentForm;
  private busy = '';
}
