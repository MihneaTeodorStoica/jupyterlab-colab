# Experimental read-only streaming

This is an opt-in development preview, not production-ready or a replacement for the existing sync mode. Linux FUSE on a managed Colab runtime has been smoke-tested separately by the maintainer; the extension's new end-to-end streaming path still needs live testing.

## Try it

Release old runtimes first. Start your local JupyterLab server from a dedicated, non-sensitive project using the development checkout/wheel of this branch:

```bash
JUPYTERLAB_COLAB_STREAM_READONLY=1 JUPYTERLAB_COLAB_STREAM_INSTALL=1 jupyter lab
```

This opts newly allocated runtimes into read-only streaming and explicitly permits installing `mfusepy>=3,<4` on the remote VM if missing. The existing remote FUSE userspace/kernel support must already work; no apt installation or privileged mount bypass is attempted. Omit STREAM_INSTALL if you already installed mfusepy in the runtime. No local FUSE installation is required.

Connect normally and confirm the project folder. Look for Streaming (read-only) in runtime management. A dedicated helper kernel is required; if a provider refuses a second kernel, the mount fails rather than reverting to bulk upload. No external listening port is opened.

Run `open("data.csv").read()` on a small synthetic local CSV, import a regular Python module from the project, and inspect local and remote working directories. A request to create or edit a file in the mounted folder must get a read-only error. Use the VM's /tmp for scratch output; such output is NOT copied back automatically. Copy any wanted outputs using a separate explicitly authorized mechanism before release. Release the runtime normally and verify the provider assignment is stopped.

To return to normal mirroring, release streaming runtimes and restart Lab without the environment variables. Mode is persisted per assignment: restarting Lab does not convert an existing mount to a mirror.

## Design and limitations

- A dedicated helper kernel runs an independent FUSE subprocess and relays range requests over the existing binary Jupyter comm channel. The notebook kernel never serves its own filesystem request.
- Local read requests are bounded and resolve only ordinary files below the selected project root using descriptor-relative no-follow traversal; hidden files, notebooks, recognized credential names, special files and hardlinks are excluded.
- File metadata, directory lists and requested bytes leave your machine. Remote programs may read and retain any eligible files. Only share a non-sensitive project.
- Reads are demand-driven, not pre-uploaded. No remote caching or read-ahead yet; repeated reads and directory listing are slow over network RTT. The experimental direct-I/O mount may not support mmap-dependent workloads. Open file handles are not persistent snapshots; concurrent replacement or edits are not guaranteed POSIX-consistent.
- Remote writes, rename, delete, chmod, conflict resolution and automatic output download are intentionally unsupported. No silent fallback to sync mode. An existing nonempty remote workspace will not be overwritten by the mount.
- If the helper disconnects, release the runtime before retrying. If normal release reports a failed final sync, the existing explicit discard/release action is available; it can destroy VM-only scratch outputs. A crashed mount may be stale until the remote VM stops. Provider restrictions and session costs still apply.

## Validation checklist

1. Run the new read-only tree tests and the existing Python and browser suites.
2. On a disposable real Colab VM, check mount, stat, list, range reads and Python imports. Run a long notebook cell that performs repeated reads to confirm the dedicated helper remains responsive.
3. Confirm no initial bulk transfer; a file never requested must not be sent.
4. Verify hidden and credential files, symlinks, traversal, special files and write attempts fail.
5. Interrupt a cell, disconnect, release, and check the remote helper and VM stop. Confirm helper refusal doesn't stop a user kernel.
6. Measure transfer throughput and request latency before adding caching, concurrent I/O or write-through support.

Do not advertise this preview as a verified live feature until these checks pass.
