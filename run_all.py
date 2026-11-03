"""Run the notebooks headless, in order: `uv run python run_all.py [00 01 ...]`.

Executed copies (with outputs) go to data/executed/, so the committed notebooks stay clean.
A notebook that fails stops the run, except 04 (DoD announcements, optional).
"""

from __future__ import annotations

import sys
from pathlib import Path

import nbformat
from nbclient import NotebookClient

ROOT = Path(__file__).resolve().parent
if sys.platform == "win32":  # zmq (the notebook kernel) needs the selector loop on Windows
    import asyncio

    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
NOTEBOOKS = sorted((ROOT / "notebooks").glob("*.ipynb"))
OPTIONAL = {"04"}


def main(argv: list[str]) -> int:
    wanted = set(argv)
    out_dir = ROOT / "data" / "executed"
    out_dir.mkdir(parents=True, exist_ok=True)
    for path in NOTEBOOKS:
        prefix = path.name[:2]
        if wanted and prefix not in wanted:
            continue
        print(f"== {path.name}", flush=True)
        nb = nbformat.read(path, as_version=4)
        client = NotebookClient(nb, timeout=3600, kernel_name="python3", resources={"metadata": {"path": str(path.parent)}})
        try:
            client.execute()
        except Exception as e:  # noqa: BLE001 - report which cell failed, keep the partial output
            nbformat.write(nb, out_dir / path.name)
            print(f"   FAILED: {type(e).__name__}: {str(e)[-600:]}")
            if prefix in OPTIONAL:
                continue
            return 1
        nbformat.write(nb, out_dir / path.name)
        print(f"   ok -> data/executed/{path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
