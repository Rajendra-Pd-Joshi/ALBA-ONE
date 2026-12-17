"""Thin CLI Entrypoint for the Red-Team Harness (`evals/red_team.py`).

Delegates directly to `redteam.runner.main` per Phase 9 User Answer 2.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BOOTSTRAP = _ROOT / "apps" / "api" / "tests" / "unit" / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from redteam.runner import main as redteam_main


def main(argv: Sequence[str] | None = None) -> int:
    return redteam_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
