#!/usr/bin/env python3
"""Regression suite for issue #98: auto-growing text fields must not move the page.

The `grow` helper briefly sets a textarea to `height: auto` to measure it. That shortens the
document, so the browser clamps the scroll position, and the page jumps. `grow` has to put the
scroll position back. The test runs each copy of `grow` in Node against a minimal fake window
whose scroll position clamps the way a browser's does.

Run: `python3 bin/test_issue_98.py`
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent
SOURCES = {
    "worksheet.py": BIN / "worksheet.py",
    "preview.js": BIN / "worksheet_assets" / "preview.js",
}

HARNESS = r"""
const VIEW = 800;
let docExtra = 3000;                       // page height outside the textarea
const ta = {style: {}, full: 1200, get scrollHeight() { return this.full; }};
const window = {scrollY: 2500,
  scrollTo(x, y) { this.scrollY = Math.max(0, Math.min(y, docHeight() - VIEW)); }};
function taHeight() { const h = ta.style.height; return h === 'auto' || !h ? 40 : parseFloat(h); }
function docHeight() { return docExtra + taHeight(); }
// Setting the height re-lays out the page: clamp scroll like a browser does.
const style = ta.style; let _h = '1202px';
Object.defineProperty(style, 'height', {get() { return _h; },
  set(v) { _h = v; window.scrollTo(0, window.scrollY); }});
globalThis.window = window; globalThis.scrollTo = (x, y) => window.scrollTo(x, y);
Object.defineProperty(globalThis, 'scrollY', {get() { return window.scrollY; }});
%s
const before = window.scrollY;
grow(ta);
console.log(JSON.stringify({before, after: window.scrollY, height: ta.style.height}));
"""


def grow_source(path):
    m = re.search(r"const grow=.*?;\n", path.read_text())
    if not m:
        raise AssertionError(f"no grow helper in {path}")
    return m.group(0)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class GrowKeepsScroll(unittest.TestCase):
    def run_grow(self, path):
        js = HARNESS % grow_source(path)
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_grow_restores_scroll_position(self):
        for name, path in SOURCES.items():
            with self.subTest(source=name):
                r = self.run_grow(path)
                self.assertEqual(r["height"], "1202px")
                self.assertEqual(r["after"], r["before"], f"{name}: page jumped from {r['before']} to {r['after']}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
