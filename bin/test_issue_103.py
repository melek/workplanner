#!/usr/bin/env python3
"""Regression suite for issue #103: text fields re-fit their text when their width changes.

Fields were sized once on load, so a page laid out narrow at load kept tall fields after it got
wider. The page now watches each field's width and re-sizes it when the width changes. The test
runs the page's `refitOnWidth` helper in Node with a fake ResizeObserver.

Run: `python3 bin/test_issue_103.py`
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worksheet as ws  # noqa: E402

HARNESS = r"""
let observer;globalThis.window={};
window.ResizeObserver=class{constructor(cb){this.cb=cb;observer=this}observe(t){this.t=t}};
const grown=[];const grow=t=>grown.push(t.id);
const ta={id:'maint_text',clientWidth:432};
%s
refitOnWidth([ta]);
const fire=()=>observer.cb([{target:ta}]);
fire();                       // first report after observe(): the load-time size, already fitted
const afterFirst=grown.length;
fire();                       // same width (e.g. our own height change): nothing to do
const sameWidth=grown.length;
ta.clientWidth=812;fire();    // wider page
console.log(JSON.stringify({afterFirst,sameWidth,wider:grown.length}));
"""


def helper_source():
    m = re.search(r"const refitOnWidth=.*?;\n", ws.JS)
    if not m:
        raise AssertionError("no refitOnWidth helper in the page script")
    return m.group(0)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class RefitOnWidth(unittest.TestCase):
    def test_a_field_is_refitted_only_when_its_width_changes(self):
        out = subprocess.run(["node", "-e", HARNESS % helper_source()], capture_output=True, text=True, check=True).stdout
        r = json.loads(out)
        self.assertEqual(r["afterFirst"], 0, "the first report is the load size, already fitted")
        self.assertEqual(r["sameWidth"], 0, "a height-only change must not refit (no resize loop)")
        self.assertEqual(r["wider"], 1, "a width change must refit the field")

    def test_the_page_watches_its_text_fields(self):
        self.assertIn("refitOnWidth($$('textarea'))", ws.JS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
