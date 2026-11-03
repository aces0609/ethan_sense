"""Run the notebooks headless, in order: `uv run python run_all.py [00 01 ...]`.

What runs and for which companies comes from base.env: SOURCES picks the sources (00 setup and 05
manifest always run), PIPELINE_ONLY limits the companies. Naming notebooks on the command line
runs exactly those.

Executed copies (with outputs) go to data/executed/, so the committed notebooks stay clean.
A notebook that fails stops the run, except 04 (DoD announcements, optional).
"""

from __future__ import annotations

import sys
from pathlib import Path

import nbformat
from nbclient import NotebookClient

import pipelines_common as pc

ROOT = Path(__file__).resolve().parent
if sys.platform == "win32":  # zmq (the notebook kernel) needs the selector loop on Windows
    import asyncio

    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
NOTEBOOKS = sorted((ROOT / "notebooks").glob("*.ipynb"))
OPTIONAL = {"04"}
SOURCE_OF = {"01": "edgar", "02": "usaspending", "03": "samgov", "04": "dod"}


def main(argv: list[str]) -> int:
    wanted = set(argv)
    out_dir = ROOT / "data" / "executed"
    out_dir.mkdir(parents=True, exist_ok=True)
    for path in NOTEBOOKS:
        prefix = path.name[:2]
        if wanted and prefix not in wanted:
            continue
        if not wanted and prefix in SOURCE_OF and SOURCE_OF[prefix] not in pc.sources():
            print(f"== {path.name}: skipped (not in SOURCES in base.env)")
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
