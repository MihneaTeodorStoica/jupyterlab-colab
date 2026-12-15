# JupyterLab Colab

Use a Google Colab runtime from a local, single-user JupyterLab server on Linux. This independent extension is not a Google product. Google and Google Colab are trademarks of Google LLC.

## Install

Use Python 3.12 or later on Linux. Install the package in the environment that runs JupyterLab. Start Lab from a dedicated project directory, not your home directory.

```sh
python -m pip install jupyterlab-colab
jupyter lab
```

The wheel contains the Lab extension, server extension and **Python (Google Colab)** kernelspec. Do not install a user kernelspec. Node is only required to build the extension.

## Connect

Select **Python (Google Colab)** on the launcher. Select **Sign in with Google** to use the local browser. Check the full folder path and hardware before you select **Connect**. The extension remembers your selection. Google determines accelerator access, capacity, compute usage and session limits. A runtime can consume compute units until it stops.

Keep secrets outside the shared folder. Visible regular files in the selected folder and its subdirectories can be copied to Google. A notebook stays on the local disk, but its code and execution inputs go to the runtime. A remote program can change or delete shared files. Back up important files separately.

### Sign in once for all projects

Starting with 0.2.0, **Colab: Sign In** saves your Google sign-in for your Linux user. Other projects and virtual environments that use the same user configuration directory reuse it. Each project still asks you to confirm its folder and hardware. Signing in does not start a VM.

If you upgrade from 0.1.0, release existing runtimes before upgrading. Sign in once after the upgrade. The extension does not import or delete old project credentials.

The credential file is `$XDG_CONFIG_HOME/jupyterlab-colab/google-credentials.json`, or `~/.config/jupyterlab-colab/google-credentials.json` by default. Keep the directory private (0700) and the file readable only by you (0600). **Colab: Sign Out** removes this shared sign-in. Release active runtimes in all open projects before signing out or changing accounts.

Runtime assignments, CLI session caches, folder selections and sync records stay in each server root. For a Git project, add this line to `.gitignore` before connecting:

```gitignore
.jupyterlab-colab/
```

Use a trusted project and a server that only you can access. Local code runs as your OS user and can read your files. Do not expose this server to other users. Do not reuse session data from an older checkout.

## Work in Lab

- **Python (Google Colab)** starts a notebook or console. Notebooks in one shared folder normally use one VM, but each notebook has its own Python variables. To share variables, attach a console to the existing kernel.
- **Colab Python File** opens a local editor. **Run in Colab** sends the selection to a linked console. Without a selection it saves the file, syncs it and runs the script with IPython `%run`. Creating the file does not allocate a VM.
- **Colab Terminal** opens a shell on the managed VM. Use the launcher in the shared folder. If Google denies terminal access, the extension reports the refusal. The ordinary **Terminal** still runs locally.
- Use the command palette to open **Colab: Manage Runtimes**. Check clients, compute usage and sync errors there. **Change Runtime** stops the old assignment before requesting a replacement. Save files first. Changing hardware loses Python state.

Use relative paths, for example `open('data.csv')`. The VM and the local machine have different absolute paths. Close or flush files before reading them on the other side. The initial transfer can take time. After that, the extension watches for changes and syncs before and after each cell. Hidden paths and notebooks stay local. Do not put links, devices or credentials in the shared folder.

If a file changes on both sides, use **Keep local**, **Keep remote** or **Save both** in the sync controls. Some displaced versions are retained under `.jupyterlab-colab/bridge/.recovery/`. Save or close dirty editors before you retry. If execution disconnects, check the results before running the cell again. The extension does not replay it.

## Stop and recover

Close the last view of a notebook to stop its kernel. If it is busy, confirm the interrupt and complete the normal save or discard prompt. Another notebook or a terminal keeps the VM running. After a browser disconnect, reconnect within 60 seconds to keep the session. Otherwise the server tries to sync and stop unused resources.

To stop all clients on a VM, use **Colab: Release Runtime**. If final sync or shutdown fails, inspect **Manage Runtimes** and retry. Discard recovery data only if you accept losing changes that are still on the VM. After a power loss, server crash or provider failure, check Google Colab for active runtimes and charges. Files that did not transfer before a VM disappeared cannot be recovered from it.

## Development

```sh
uv sync --locked
uv run jlpm install --immutable
uv run jlpm build:prod
uv build --wheel
.venv/bin/python -m unittest discover -s tests -v
uv run jlpm playwright install chromium
uv run jlpm playwright test
```
