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

## Validation checklist

1. Run targeted local tests and full Python/browser regression suites.
2. On a disposable real Colab VM, verify mount, stat, list, range reads and Python imports. Run a long notebook cell that performs repeated reads to confirm the dedicated helper remains responsive.
3. Confirm no initial bulk transfer, cached hits, read-ahead, and an external local file edit becoming visible after reopen.
4. Verify hidden and credential files, links, traversal and special files are excluded; read-only mode denies mutation.
5. In write-through mode, verify local visibility of create/write/append/truncate, mkdir/unlink and no-replace rename. Check stale local edits, protected dirty editor paths, partial writes and interrupted write outcomes; confirm a timeout is not replayed.
6. Interrupt a cell, disconnect, release, and check the remote helper and VM stop. Confirm helper refusal doesn't stop a user kernel.
7. Measure throughput and request latency before tuning cache or implementing asynchronous prefetch.

Do not advertise this preview as a verified live feature until these checks pass.
