#!/usr/bin/env python3
"""Regression suite for issue #100: saved worksheet answers survive a reload or back-navigation.

The served page used to be the page as last built, so a reload showed stale drafts and defaults,
and the next autosave wrote them over the saved answers. The server now includes the saved state
in the page it serves, and the page applies it before any listener can save.

Run: `python3 bin/test_issue_100.py`
"""
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import worksheet as ws  # noqa: E402
from test_issue_92 import folder, free_port, post  # noqa: E402

HARNESS = r"""
const $$=(q,r)=>r.all(q);const FIELDS='input[id],textarea[id]';
const isCheck=i=>i.type==='checkbox'||i.type==='radio';const touched={};
const mk=(id,type,extra)=>Object.assign({id,type,value:'',checked:false},extra||{});
const text=mk('reply_text','textarea',{value:'Fixed in the next release.'});
const both=mk('scope__0','radio',{checked:true}),only=mk('scope__1','radio');
const ready=mk('reply_ready','checkbox');
const untouched={style:{}};
const cur={all:q=>q===FIELDS?[text,both,only,ready]:[],
  querySelector:q=>q==='.choice[data-field="scope"] .untouched'?untouched:null};
%s
applySaved(%s);
console.log(JSON.stringify({text:text.value,both:both.checked,only:only.checked,ready:ready.checked,
  touched,hidden:untouched.style.display==='none'}));
"""


def apply_source():
    m = re.search(r"const applySaved=.*?;\n", ws.JS)
    if not m:
        raise AssertionError("no applySaved helper in the page script")
    return m.group(0)


class ServedPageCarriesSavedState(unittest.TestCase):
    def test_a_reload_gets_the_saved_answers(self):
        d = folder()
        ws.build(d)
        port = free_port()
        threading.Thread(target=ws.serve, args=(d, port), daemon=True).start()
        time.sleep(0.3)
        rev = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/status").read())["rev"]
        saved = {"reply_text": "Edited </script> wording", "scope__0": False, "scope__1": True, "_touched_scope": True}
        self.assertEqual(post(port, "/state", saved, rev), 200)
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        m = re.search(r"window\.WS_SAVED=(.*?);</script>", page)
        self.assertIsNotNone(m, "served page doesn't carry the saved state")
        self.assertNotIn("</script> wording", m.group(1), "saved text must not close the script")
        self.assertEqual(json.loads(m.group(1).replace("<\\/", "</")), saved)

    def test_a_closed_copy_has_no_saved_state_hook(self):
        d = folder()
        self.assertNotIn("WS_SAVED=", ws.render(d, closed=True))


@unittest.skipUnless(shutil.which("node"), "node not installed")
class PageAppliesSavedState(unittest.TestCase):
    def run_apply(self, saved):
        js = HARNESS % (apply_source(), json.dumps(saved))
        return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)

    def test_saved_values_checks_and_touched_marks_are_restored(self):
        r = self.run_apply({"reply_text": "My wording", "scope__0": False, "scope__1": True,
                            "reply_ready": True, "_touched_scope": True})
        self.assertEqual(r["text"], "My wording")
        self.assertEqual((r["both"], r["only"], r["ready"]), (False, True, True))
        self.assertEqual(r["touched"], {"scope": 1})
        self.assertTrue(r["hidden"], "the 'default, not changed' flag should be hidden for a touched choice")

    def test_no_saved_state_changes_nothing(self):
        r = self.run_apply(None)
        self.assertEqual(r["text"], "Fixed in the next release.")
        self.assertEqual((r["both"], r["only"]), (True, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
