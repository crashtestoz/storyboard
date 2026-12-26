"""Player timecodes name the frame on screen, however the browser rounds times.

Runs the page's own function in node, or in macOS's JavaScript when node is missing.
Run:  python3 tests/timecode.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "js" / "composite-preview.js").read_text()
CODE = "".join(re.search(rf"^function {name}\(.*?^}}\n", SOURCE, re.S | re.M).group(0)
               for name in ("cutFrame", "cutTimecode"))
NODE, OSA = shutil.which("node"), shutil.which("osascript")
CHECK = CODE + """
const bad = [];
const want = n => [Math.floor(n / 86400), Math.floor(n / 1440) % 60, Math.floor(n / 24) % 60, n % 24]
  .map(x => String(x).padStart(2, "0")).join(":");
const ways = {
  exact: t => t, usDown: t => Math.floor(t * 1e6) / 1e6, usNear: t => Math.round(t * 1e6) / 1e6,
  msDown: t => Math.floor(t * 1e3) / 1e3, msNear: t => Math.round(t * 1e3) / 1e3,
  midFrame: t => t + 0.5 / 24, lateInFrame: t => t + 0.9 / 24, float32: t => Math.fround(t)};
for (let n = 0; n < 20000; n++) for (const k in ways) {
  const got = cutTimecode(ways[k](n / 24));
  if (got !== want(n)) bad.push([k, n, got]);
}
const result = JSON.stringify({bad: bad.length, first: bad.slice(0, 5), none: cutTimecode(NaN), hour: cutTimecode(3600)});
"""


@unittest.skipUnless(NODE or OSA, "no JavaScript engine")
class Timecode(unittest.TestCase):
    def test_every_frame_under_every_rounding(self):
        command = ([NODE, "-e", CHECK + "console.log(result)"] if NODE
                   else [OSA, "-l", "JavaScript", "-e", CHECK + "result"])
        out = json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out, {"bad": 0, "first": [], "none": "—", "hour": "01:00:00:00"})


if __name__ == "__main__":
    unittest.main()
