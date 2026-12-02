#!/usr/bin/env python3
# tools/wikiskill.py
"""wikiskill の CLI の入口。実装は tools/wikiskill/ にある。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from wikiskill.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
