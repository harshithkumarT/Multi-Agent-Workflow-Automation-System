"""Offline evaluation of the agents' answers: `uv run python -m evals.run` from backend/."""

import sys
from pathlib import Path

# The project is not installed as a package, so make `app` importable when this is
# run as `python -m evals.run`, as `--app-dir src` does for the API.
_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
