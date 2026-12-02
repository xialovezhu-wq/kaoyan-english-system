#!/usr/bin/env python3
"""Explicit setup and inspection for optional local English memory candidates."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from english_pipeline.memory_backends import main

if __name__ == "__main__":
    raise SystemExit(main())
