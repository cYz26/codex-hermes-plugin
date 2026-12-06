#!/usr/bin/env python3
"""Read official Codex hook trust without changing configuration or running hooks."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from hermes_codex_learning.codex_hooks import inspect_hooks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=ROOT)
    parser.add_argument("--codex", default=shutil.which("codex"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not args.codex:
        parser.error("Codex CLI was not found; specify --codex with the installed executable")
    result = inspect_hooks(args.codex, args.project.resolve())
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    print(text, end="")
    return 0 if result["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
