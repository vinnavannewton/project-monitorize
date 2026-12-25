#!/usr/bin/env python3
"""Patch extracted Boost and Sunshine CMake files for offline static Boost builds.

1. Removes IDE-only source_group() calls from Boost's libs/locale/CMakeLists.txt
   to avoid CMake >= 4.5.0 strict source_group(TREE) prefix errors on Boost 1.92.0.
2. When an external/sunshine directory is provided (or exists at ./external/sunshine),
   teaches Boost_Sunshine.cmake to use FETCHCONTENT_SOURCE_DIR_BOOST directly so
   CPM never re-downloads Boost or calls add_subdirectory() twice on CMake >= 3.30.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def patch_boost_locale(boost_dir: Path) -> None:
    locale_cmake = boost_dir / "libs/locale/CMakeLists.txt"
    if locale_cmake.is_file():
        original = locale_cmake.read_text(encoding="utf-8")
        patched = re.sub(r"source_group\s*\([^)]*\)", "", original, flags=re.DOTALL)
        if patched != original:
            locale_cmake.write_text(patched, encoding="utf-8")


def patch_sunshine_boost_cmake(sunshine_dir: Path) -> None:
    boost_cmake = sunshine_dir / "cmake/dependencies/Boost_Sunshine.cmake"
    if not boost_cmake.is_file():
        return
    original = boost_cmake.read_text(encoding="utf-8")
    if "FETCHCONTENT_SOURCE_DIR_BOOST" in original:
        return
    target = "    CPMGetPackage(Boost)\n"
    replacement = (
        '    if(DEFINED FETCHCONTENT_SOURCE_DIR_BOOST AND EXISTS "${FETCHCONTENT_SOURCE_DIR_BOOST}/CMakeLists.txt")\n'
        '        set(Boost_SOURCE_DIR "${FETCHCONTENT_SOURCE_DIR_BOOST}")\n'
        '        set(Boost_BINARY_DIR "${CMAKE_BINARY_DIR}/_deps/boost-build")\n'
        "    else()\n"
        "        CPMGetPackage(Boost)\n"
        "    endif()\n"
    )
    if target in original:
        boost_cmake.write_text(original.replace(target, replacement, 1), encoding="utf-8")


def main(argv: list[str]) -> int:
    boost_dir = Path(argv[1]) if len(argv) > 1 else Path(".boost-prepared")
    sunshine_dir = Path(argv[2]) if len(argv) > 2 else Path("external/sunshine")
    patch_boost_locale(boost_dir)
    patch_sunshine_boost_cmake(sunshine_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
