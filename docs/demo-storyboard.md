# Demo storyboard

**Goal:** a 25–35 second actual recording that makes local notebooks + remote compute + shared project files obvious.

This is a recording plan, not an existing demo or proof. Capture only after the [live smoke test](launch.md#release-gates) succeeds. Use the actual installed version and a disposable, non-sensitive folder; don't fabricate outputs, edit accelerator names or simulate a provider connection while presenting it as live.

## Setup

- Linux, a clean virtual environment, published wheel and installed JupyterLab. Record exact package versions.
- Create a dedicated project with a small `data.csv` (e.g. `value\n1\n2\n3\n`) and no secrets. Add `.jupyterlab-colab/` to Git ignore if applicable.
- Sign in with an authorized account before recording; hide email, OAuth/browser tokens, private URLs, account identifiers and personal paths. Check the actual accelerator availability.
- Request a GPU only if available and acceptable to your account. Release test runtimes afterward and check for ongoing usage.

## Shot list

| Time | Show | Caption |
| --- | --- | --- |
| 0–4 s | Real local JupyterLab file browser, `data.csv`, launcher | Local project |
| 4–9 s | Select Python (Google Colab); review consent dialog and hardware; connect | Choose a Colab runtime |
| 9–16 s | Run `nvidia-smi` from the notebook; leave actual hardware output legible | Remote compute (hardware shown is the actual assignment) |
| 16–23 s | Read the CSV by relative path; create `result.txt` from the kernel | Read and write project files |
| 23–28 s | Refresh local file browser, open result and show matching contents | Back in the local project |
| 28–35 s | Release Runtime and verify status | Release when finished |

Trim setup delays only with an obvious cut or “connection time varies” caption. If GPU allocation fails, use a CPU demo clearly captioned as CPU; do not imply GPU verification. If sync or release fails, fix the issue or document it before publishing.

Notebook cells:

```python
import subprocess
subprocess.run(["nvidia-smi"], check=True)
```

```python
from pathlib import Path
import csv

with open("data.csv") as f:
    total = sum(int(row["value"]) for row in csv.DictReader(f))

Path("result.txt").write_text(f"sum={total}\n")
print(total)
```

Expected sum for the synthetic CSV: 6. Confirm the local file actually contains `sum=6` after synchronization; do not rely only on notebook output.

## Delivery

- Export a 720p or 1080p MP4 for posts and a compact readable GIF or WebP for the README.
- Capture stills of launcher/kernel selection, consent/hardware selection and the notebook with local result file.
- Keep text readable on mobile; crop irrelevant browser chrome but preserve the proof and clear consent.
- Store approved assets under `docs/media/` and link the actual demo directly beneath the README tagline. Use meaningful alt text. Do not add broken placeholders before assets exist.
- Check privacy and runtime shutdown before sharing the files.
