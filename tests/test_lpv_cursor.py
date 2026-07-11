#!/usr/bin/env python3
"""Tests for lpv cursor mode (multi-viewer coordination)."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import lpv


class TestCursorHelpers:
    def test_offset_from_nattch(self):
        assert lpv.CursorCoordinator._offset_from_nattch(1) == 0
        assert lpv.CursorCoordinator._offset_from_nattch(2) == 1
        assert lpv.CursorCoordinator._offset_from_nattch(5) == 4

    def test_offset_never_negative(self):
        assert lpv.CursorCoordinator._offset_from_nattch(0) == 0

    def test_lockfile_path_format(self):
        p = lpv.CursorCoordinator._lockfile_path("/tmp", "pts/3", 1000)
        assert p == "/tmp/pv-pts_3-1000.lock" or p.endswith("pv-3-1000.lock")

    def test_parse_cpr(self):
        assert lpv.CursorCoordinator._parse_cpr(b"\033[12;1R") == 12
        assert lpv.CursorCoordinator._parse_cpr(b"\033[7;40R") == 7

    def test_parse_cpr_bad(self):
        assert lpv.CursorCoordinator._parse_cpr(b"garbage") is None
        assert lpv.CursorCoordinator._parse_cpr(b"") is None

    def test_pad_name(self):
        assert lpv.CursorCoordinator._pad_name("output", 6) == "output"
        assert lpv.CursorCoordinator._pad_name("in", 6) == "    in"
