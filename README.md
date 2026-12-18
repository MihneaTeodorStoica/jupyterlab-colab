# JupyterLab Colab

**Your local JupyterLab. Google Colab compute.**

A JupyterLab extension designed to run notebooks, Python scripts and terminals on a Google Colab runtime while keeping your notebook and project workspace on your own machine. Select Colab as a kernel in JupyterLab instead of moving your entire workflow to the Colab website.

[![PyPI](https://img.shields.io/pypi/v/jupyterlab-colab)](https://pypi.org/project/jupyterlab-colab/)
[![License: MIT](https://img.shields.io/github/license/MihneaTeodorStoica/jupyterlab-colab)](LICENSE)
[![GitHub release](https://img.shields.io/github/v/release/MihneaTeodorStoica/jupyterlab-colab)](https://github.com/MihneaTeodorStoica/jupyterlab-colab/releases)

[Quick start](#quick-start) · [How it works](#how-it-works) · [User guide](docs/usage.md) · [Contributing](CONTRIBUTING.md)

## Why?

Local development is convenient: Git, your editor, notebooks and data are already in one project. Sometimes the compute you need is elsewhere. JupyterLab Colab aims to bridge those two environments, without requiring you to manage a separate GPU server yourself.

| In your local JupyterLab | On the Colab runtime |
| --- | --- |
| Notebook files, editor and Git workspace | Python code execution and its inputs |
| Local terminal | Colab terminal, if permitted by Google |
| Selected project files | Synchronized copies of eligible files |

### Features in the extension

- **Colab kernels** — select `Python (Google Colab)` from the launcher and choose available runtime hardware.
- **Project synchronization** — work with relative paths and synchronize eligible files before and after notebook cells, with conflict controls.
- **Scripts and terminals** — use a linked Colab console for local Python scripts, or open a remote shell when Google permits it.
- **Runtime management** — inspect clients, compute usage and sync errors; release or change the runtime from Lab.
- **Shared sign-in** — sign in once for your Linux user, then confirm the shared folder and hardware separately for each project.

These are implemented workflows, not a guarantee of live provider availability. The v0.2.0 release [passed its automated build, loopback tests and distribution checks](https://github.com/MihneaTeodorStoica/jupyterlab-colab/actions/runs/49572105855); those tests use local substitutes for managed runtimes. Live Colab behavior still needs separate validation and depends on Google's service, account and usage limits.

## Quick start

**Requirements:** Linux, Python 3.12+, JupyterLab 4.7 or later within the 4.x series, a Google account and a local browser. Windows and macOS are not supported by the current package. Google controls accelerator availability, compute units and session limits.

1. Open a dedicated, trusted project directory (not your home directory). A fresh virtual environment is recommended.

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   python -m pip install jupyterlab-colab
   jupyter lab
   ```

2. Select **Python (Google Colab)** in the launcher.
3. Choose **Sign in with Google**, then review the full shared folder path and hardware. Select **Connect** only if you accept the data transfer.
4. Save your notebook, and try a small cell. If you requested a GPU, you can check what was actually assigned:

   ```python
   import subprocess

   subprocess.run(["nvidia-smi"], check=True)
   ```

   If the command is unavailable or fails, inspect the assigned runtime rather than assuming a GPU was allocated.
5. When finished, use **Colab: Release Runtime** from the command palette. Verify that the runtime stopped; compute units can be consumed until it is released.

The wheel includes the Lab extension, server extension and kernelspec. No separate user kernelspec or Node.js installation is needed for the prebuilt wheel.

## How it works

The local JupyterLab server hosts the UI and notebook files. The extension provisions a remote kernel and mirrors eligible regular files from an explicitly selected project folder. Use relative paths such as `open("data.csv")`; local and remote absolute paths differ. Multiple notebooks may share a VM without sharing their Python namespace.

**Important:** this is not local-only execution or storage. Visible project files can be uploaded to Google; notebook code and execution inputs are sent to the runtime. Remote code can modify or delete shared files. Keep secrets outside the shared folder, back up important data, and never expose the local server to other users. Hidden paths and notebook files are intended to remain local.

Add this to your project's `.gitignore` before connecting:

```gitignore
.jupyterlab-colab/
```

See the [user guide](docs/usage.md) for credential storage, file conflicts, runtime changes and recovery after disconnects.

## Limitations

- This is an independent, early-stage extension, not a Google product. No guarantee of free GPUs, specific hardware, uptime or provider access.
- If the provider denies a request, do not assume there will be a fallback. Access to managed terminals is provider-dependent.
- Initial transfers can be slow. Sync is not a backup; save and flush files before using them on the other side.
- Runtime changes or termination can lose Python state. Untransferred remote files may be unrecoverable after a VM disappears.
- Review [Colab's FAQ and restrictions](https://research.google.com/colaboratory/faq.html) before use.

## Development and feedback

An [experimental streaming filesystem](docs/streaming.md) is available in this development branch, with on-demand reads, bounded caching, read-ahead and opt-in write-through. It is not enabled by default, does not upload the entire workspace in advance, and has not yet been validated end to end on Colab. Writable mode directly affects local files; test it only with disposable data.


Read [CONTRIBUTING.md](CONTRIBUTING.md) for build and test commands, architecture and the distinction between loopback testing and live smoke testing.

Had an installation or runtime issue? [Open an issue](https://github.com/MihneaTeodorStoica/jupyterlab-colab/issues/new) with your versions and redacted steps to reproduce it. Please never include Google credentials, tokens, private project files or notebook data.

If this fits your workflow, a star helps others discover it.

MIT licensed. Google and Google Colab are trademarks of Google LLC.
