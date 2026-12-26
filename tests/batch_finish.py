"""The page takes over each finished scene once, then stops asking for the board.

Runs the page's own function in node, or in macOS's JavaScript when node is missing.
Run:  python3 tests/batch_finish.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import scene_versions as versions_tests  # noqa: E402

SOURCE = (ROOT / "js" / "app.js").read_text()
NODE, OSA = shutil.which("node"), shutil.which("osascript")


def page(ticks: list[dict], boards: list[dict]) -> dict:
    """Give takeFinishedScenes one status a second; boards[n] is the server's then."""
    code = (re.search(r"^const RENDER_FIELDS = \[.*?^\];\n", SOURCE, re.S | re.M).group(0)
            + re.search(r"^async function takeFinishedScenes\(.*?^}\n", SOURCE, re.S | re.M).group(0))
    # The stand-in server answers at once, so the function can run straight through.
    code = code.replace("async function", "function").replace("await ", "")
    script = f"""
const ticks = {json.dumps(ticks)}, boards = {json.dumps(boards)};
let now = 0, asked = [];
const state = {{slug: "b", board: JSON.parse(JSON.stringify(boards[0])), finishedSeen: new Set(), finishedLooks: new Map(), pendingSaves: new Set()}};
const shotById = id => state.board.shots.find(s => s.id === id);
const takeStale = () => {{}};
const API = {{getBoard: () => {{ asked.push(now); return {{board: JSON.parse(JSON.stringify(boards[now]))}}; }}}};
{code}
for (now = 0; now < ticks.length; now++) takeFinishedScenes(ticks[now]);
const result = JSON.stringify({{asked, shots: state.board.shots}});
"""
    command = [NODE, "-e", script + "console.log(result)"] if NODE else [OSA, "-l", "JavaScript", "-e", script + "result"]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def status(current="z", **runs):
    return {"slug": "b", "busy": True, "currentShotId": current,
            "runs": {k: {"status": v[0], "startedAt": v[1]} for k, v in runs.items()}}


def board(**shots):
    return {"shots": [{"id": k, "status": v, "outputs": [f"/{k}-{v}.mp4"]} for k, v in shots.items()]}


class LockedWhileQueued(versions_tests.Case):
    def test_the_batch_skips_it_and_leaves_the_board_alone(self):
        for n in (1, 2, 3):
            self.change(n, seed=9)

        def lock_two():
            data = self.board()
            data["shots"][1]["locked"] = True
            self.store.save(self.slug, data)
        self.engine.during = lock_two
        before = self.shot(2)["status"]
        self.render()
        self.assertEqual(self.orch._runs[self.ids[1]].status, "cancelled")
        self.assertIn(self.shot(2)["status"], (before, "queued"))
        self.assertEqual(self.orch._runs[self.ids[2]].status, "done")


@unittest.skipUnless(NODE or OSA, "no JavaScript engine")
class ThePage(unittest.TestCase):
    def test_a_scene_locked_while_queued_does_not_keep_reloading(self):
        got = page([status(a=("cancelled", None))] * 60, [board(a="done", z="running")] * 60)
        self.assertEqual(got["asked"], [])

    def test_a_scene_changed_since_it_finished_does_not_keep_reloading(self):
        got = page([status(a=("done", 5))] * 60, [board(a="draft", z="running")] * 60)
        self.assertLessEqual(len(got["asked"]), 5)
        self.assertEqual(got["shots"][0]["status"], "draft")

    def test_a_scene_deleted_elsewhere_does_not_keep_reloading(self):
        got = page([status(a=("done", 5))] * 60, [board(a="queued", z="queued")] + [board(z="running")] * 59)
        self.assertLessEqual(len(got["asked"]), 5)

    def test_a_finished_scene_is_taken_once(self):
        got = page([status(a=("done", 5))] * 20, [board(a="running", z="queued")] + [board(a="done", z="running")] * 19)
        self.assertEqual(got["asked"], [0, 1])
        self.assertEqual(got["shots"][0]["outputs"], ["/a-done.mp4"])

    def test_a_board_a_moment_behind_is_waited_for(self):
        got = page([status(a=("failed", 5))] * 20, [board(a="running", z="queued")] * 3 + [board(a="failed", z="running")] * 17)
        self.assertEqual((got["asked"], got["shots"][0]["status"]), ([0, 1, 2, 3], "failed"))

    def test_the_next_batch_is_noticed(self):
        # Neither run ever started, so both have no start time.
        ticks = [status(a=("cancelled", None))] * 5 + [status(a=("queued", None))] * 5 + [status(a=("blocked", None))] * 10
        got = page(ticks, [board(a="done", z="running")] * 10 + [board(a="blocked", z="running")] * 10)
        self.assertEqual(got["shots"][0]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
