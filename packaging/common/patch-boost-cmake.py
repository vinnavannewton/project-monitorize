#!/usr/bin/env python3
"""Patch extracted Boost CMake source tree for CMake >= 4.5 compatibility.

CMake 4.5.0 tightened source_group(TREE <root> ...) prefix checking, which
breaks Boost 1.92.0's libs/locale/CMakeLists.txt (where include/boost/locale.hpp
is passed with root include/boost/locale). Removing IDE-only source_group()
calls from libs/locale/CMakeLists.txt fixes configure cleanly on Linux.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    boost_dir = Path(argv[1]) if len(argv) > 1 else Path(".boost-prepared")
    locale_cmake = boost_dir / "libs/locale/CMakeLists.txt"
    if locale_cmake.is_file():
        original = locale_cmake.read_text(encoding="utf-8")
        patched = re.sub(r"source_group\s*\([^)]*\)", "", original, flags=re.DOTALL)
        if patched != original:
            locale_cmake.write_text(patched, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
