# Experimental on-demand streaming

Development preview, not production-ready or a replacement for the existing sync mode. The maintainer verified basic FUSE mounting on one real Colab VM; the extension's complete live streaming path still needs testing.

## Try it safely

Release old runtimes first. Start your local JupyterLab server from a dedicated, disposable project using the development checkout/wheel of this branch.

Read-only mode:

```bash
JUPYTERLAB_COLAB_STREAM_READONLY=1 JUPYTERLAB_COLAB_STREAM_INSTALL=1 jupyter lab
```

Write-through mode (remote code can directly modify or delete your local files; use a backup and test directory):

```bash
JUPYTERLAB_COLAB_STREAM_WRITE=1 JUPYTERLAB_COLAB_STREAM_INSTALL=1 jupyter lab
```

Both modes opt newly allocated runtimes into streaming. WRITE takes precedence if both mode variables are set. STREAM_INSTALL explicitly permits installing `mfusepy>=3,<4` on the remote VM if missing; omit it if already installed. FUSE kernel and userspace support must already work. No apt install, privileged mount workaround, or local FUSE install is attempted.

Connect normally and confirm the project folder. Look for Streaming (read-only) or Streaming (write-through) in runtime management. A dedicated helper kernel is required; if a provider refuses a second kernel, the mount fails rather than reverting to bulk upload. No external listening port is opened.

Run `open("data.csv").read()` on a small synthetic local CSV; import a regular Python module from the project. Verify that a file not accessed isn't transferred. In write-through mode, try:

```python
from pathlib import Path
p = Path("stream-test.txt")
p.write_text("created on Colab\n")
with p.open("a") as out:
    out.write("appended on Colab\n")
print(p.read_text())
```

Check the real local file after each operation. In read-only mode the same writes should fail. Use /tmp for remote-only scratch output; those files are NOT copied back automatically. Save any wanted remote-only outputs before release.

Release the runtime normally and verify the provider assignment is stopped. To return to mirroring, release streaming runtimes and restart Lab without the environment variables. Mode is persisted per assignment.

## Design

- Dedicated managed helper kernel and FUSE subprocess exchange bounded requests with the local worker over existing Jupyter binary comms; the notebook kernel never serves its own filesystem request.
- No initial file upload. Local disk is authoritative. Reads, directory listings and metadata are demand-driven. Hidden files, notebooks, recognized credential names, special files, symlinks and hardlinks are excluded.
- Remote read cache: 64 MiB least-recently-used cache, indexed by path, version and aligned 256 KiB block. Cold small reads fetch one block; sequential reads fetch up to four contiguous blocks (1 MiB). This is synchronous speculative read-ahead, not a background prefetch pipeline.
- Fresh metadata on open; open handles revalidate at least every 250 ms on reads. A cache hit can reflect the previous local contents within that window. Changed files cause ESTALE on existing handles; reopen to observe the new version. Versioned range reads reject changes during retrieval.
- Write-through: create, byte-range writes, append, truncate, mkdir, unlink, rmdir and same-filesystem no-replace regular-file rename. Successful byte writes and truncates are fsynced locally before acknowledgment; successful mutations invalidate affected cached blocks. Creation and directory entry changes fsync the parent. There is no dirty write-back cache.
- A write or truncate checks its expected file version immediately before mutation. Dirty local editor paths reported by Lab are protected in the worker at cell barriers and on registration updates. This is optimistic checking, not a distributed lock: simultaneous external local writers, renames, or editor events racing an in-flight mutation can still conflict. Do not edit the same file locally while writing from Colab. Back up your files.
- If a request times out, the mutation may already have reached local storage. The relay retires the channel and does not replay the operation. Inspect the local file before trying again.

## Limitations

This preview deliberately has limited POSIX behavior: no overwrite rename, directory rename, open-file unlink, symlink creation, hardlink creation, permission/ownership/timestamp changes or persistent snapshot handles. Direct I/O may not support mmap-dependent workloads. FUSE mount readiness, remote helper allocation, and full lifecycle are unverified on live Colab. A stale mount may require releasing the VM; if normal release reports failed final sync, the existing explicit discard/release action is available (may destroy VM-only scratch outputs). No automatic fallback to mirroring.

Project data and metadata leave your machine on access; remote programs can retain data and, in writable mode, mutate eligible project files. Use explicitly authorized non-sensitive folders. Provider restrictions and session costs apply.

## Live test suite

Run this from an installed development checkout using the same Linux user and
`XDG_CONFIG_HOME` as an existing JupyterLab Colab sign-in. Follow the build and
installation steps in [CONTRIBUTING.md](../CONTRIBUTING.md#development-environment).
The suite allocates one fresh CPU VM per test, sequentially, and generates its own
disposable local project. Running it can consume Colab quota. Each VM needs working
FUSE support and permission to launch a separate managed helper kernel.

```bash
JUPYTERLAB_COLAB_LIVE=1 JUPYTERLAB_COLAB_STREAM_INSTALL=1 \
  uv run --no-sync python -m unittest -v tests.test_live_streaming
```

`JUPYTERLAB_COLAB_STREAM_INSTALL=1` allows installation of `mfusepy` on the test
VMs if needed. Ordinary test discovery skips both live cases without the opt-in.
To run just one mode, append `.LiveStreamingTest.test_readonly_cache_and_interrupt`
or `.LiveStreamingTest.test_write_through_and_dirty_editor` to the module name.

The headless suite provides launch consent directly to the runtime manager. It
uses the installed Colab kernelspec, notebook bridge, sync worker, real Colab
provider, and remote FUSE mount. It checks on-demand transfer using byte counters,
cache hits and read-ahead, excluded paths, read-only enforcement, write-through
mutations, stale handles, dirty editor protection, interrupt and verified release.
On failure, cleanup attempts to release the exact assigned VM. If release cannot
be verified, the test prints the retained disposable project path. Open that
folder in JupyterLab as the same user and use Manage Runtimes to review the
assignment. Check Google Colab directly if allocation itself was uncertain.

Record the test output before claiming live support. Browser consent, network
loss during a mutation, provider refusal of a second kernel and throughput
benchmarking still require separate validation.
