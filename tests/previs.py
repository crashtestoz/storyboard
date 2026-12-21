"""Run with python3 tests/previs.py (C++17, FFmpeg and ffprobe on PATH)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import previs
from server.store import Store, default_board, default_shot, render_fingerprint


class PrevisTest(unittest.TestCase):
    def test_preview_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "work", root)
            board = default_board("Pilot")
            shot = default_shot(board["defaults"])
            board["shots"] = [shot]
            shot.update(title="Climbs the Ladder", prompt="Setting: Bedroom", frames=24)
            original = render_fingerprint(shot, board)
            board["defaults"]["previsFirst"] = True
            shot["previsPlan"] = previs.suggested_plan(shot)
            self.assertEqual(render_fingerprint(shot, board), original)
            store.save("pilot", board)
            project = store.project_dir("pilot")
            final = project / "final.mp4"
            final.write_bytes(b"production cut")
            production = project / "shots/01/clip.mp4"
            production.parent.mkdir(parents=True, exist_ok=True)
            production.write_bytes(b"production shot")
            result = previs.generate(store, "pilot", shot["id"])
            path = root / result["url"].removeprefix("/media/")
            stamp = path.stat().st_mtime_ns
            self.assertEqual(previs.generate(store, "pilot", shot["id"]), result)
            self.assertEqual(path.stat().st_mtime_ns, stamp)
            info = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                            "-show_entries", "stream=height,nb_frames", "-of", "json", path])
            stream = json.loads(info)["streams"][0]
            self.assertEqual((stream["height"], stream["nb_frames"]), (480, "24"))
            board["defaults"]["previsMarks"] = {"bedroom.work": [1, 0, 0]}
            store.save("pilot", board)
            moved = previs.generate(store, "pilot", shot["id"])
            self.assertNotEqual(moved["url"], result["url"])
            joined = previs.generate(store, "pilot")
            self.assertTrue((root / joined["url"].removeprefix("/media/")).is_file())
            self.assertEqual(production.read_bytes(), b"production shot")
            self.assertEqual(final.read_bytes(), b"production cut")
            self.assertEqual(store.load("pilot")["shots"][0]["status"], shot["status"])

    def test_invalid_motion(self):
        plan = previs.suggested_plan({})
        plan["objects"][0]["finish"] = 0
        with self.assertRaises(ValueError):
            previs.instructions(plan, (832, 480), 240)


if __name__ == "__main__":
    unittest.main()
