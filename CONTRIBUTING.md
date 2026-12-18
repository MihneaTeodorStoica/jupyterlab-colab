# Contributing to JupyterLab Colab

## Development environment

Use Linux with Python 3.12+ and Node.js. Install [uv](https://docs.astral.sh/uv/). The release workflow currently pins Python 3.13, Node 26 and uv 0.12.15.

```bash
git clone https://github.com/MihneaTeodorStoica/jupyterlab-colab.git
cd jupyterlab-colab
uv sync --locked --no-install-project
uv run --no-sync jlpm install --immutable
uv run --no-sync jlpm build:prod
uv sync --locked
```

The dependency-first build follows the existing release workflow and avoids trying to install the project before its frontend has been built. Rebuild the extension after changing TypeScript. Keep the lockfiles and package versions consistent with dependency changes.

## Where to start

| Area | Source |
| --- | --- |
| JupyterLab commands, UI and consent | [src/](src/) |
| Server extension and access grants | [server.py](jupyterlab_colab/server.py), [grants.py](jupyterlab_colab/grants.py) |
| Account, provider and lifecycle | [provider.py](jupyterlab_colab/provider.py), [runtime.py](jupyterlab_colab/runtime.py), [leases.py](jupyterlab_colab/leases.py) |
| Kernel bridge and provisioning | [kernel.py](jupyterlab_colab/kernel.py), [provisioner.py](jupyterlab_colab/provisioner.py), [transport.py](jupyterlab_colab/transport.py) |
| File mirroring and conflict handling | [workspace.py](jupyterlab_colab/workspace.py), [mirror.py](jupyterlab_colab/mirror.py), [sync_worker.py](jupyterlab_colab/sync_worker.py) |
| Python regression/integration tests | [tests/](tests/) |
| Browser tests | [ui-tests/](ui-tests/) |

## Test locally before opening a PR

Run the Python suite:

```bash
uv run --no-sync python -m unittest discover -s tests -v
```

It includes unit tests and local integration tests for access controls, provider decisions, kernels, file synchronization, IPC, terminal behavior and runtime lifecycle. The loopback provider starts local substitute Jupyter servers. Tests using loopback, mocks or memory-backed files do not demonstrate a real Google allocation.

Run the browser suite separately after building the extension:

```bash
uv run --no-sync jlpm playwright install chromium
uv run --no-sync jlpm playwright test
```

The Playwright configuration starts `.venv/bin/python -m tests.lab` at 127.0.0.1:18764 with a test token and a temporary project. Make sure that port is free. If Chromium reports missing system libraries, install the Playwright browser dependencies for your Linux distribution. The browser cases exercise consent/cancel, editor execution, notebook isolation, terminals and lifecycle using local fixtures, not a Google account.

Build and inspect distributions:

```bash
uv build --sdist --wheel
uvx twine check --strict dist/*
```

For installation regression checks, install the newly built wheel into a **separate** Python 3.12+ virtual environment, then inspect `jupyter labextension list`, `jupyter server extension list` and `jupyter kernelspec list`. Start Lab in a disposable project and check for the Colab launcher. Do not copy credentials into test directories. Verify the actual published wheel independently before advertising installation.

## Live validation

The automated suites deliberately avoid depending on live Google allocations. With your own authorized account, a non-sensitive disposable project, and acceptable quota/cost, follow the [live smoke checklist](docs/launch.md#release-gates) before claiming provider functionality. Record the version, platform, hardware actually assigned and any failure. A successful CPU run is not evidence that GPU allocation or remote terminals work.

## Pull requests

- Keep changes scoped; add regression tests for changed behavior and document user-visible limitations.
- In provider, consent, sync or lifecycle changes, test refusal, cancellation, recovery and release paths, not only the happy path.
- Report the exact commands run and results. Distinguish skipped tests and live-provider checks from passing local tests.
- Redact paths, account identifiers, tokens, OAuth callbacks and project data in logs or videos.

The existing [publish workflow](.github/workflows/publish.yml) builds and tests on published releases or manual dispatch. It does not currently run automatically on PRs or execute the Playwright suite. Do not publish a release as a test; manual dispatch builds without publishing.

See the [user guide](docs/usage.md) for the security boundary and expected operational behavior.
