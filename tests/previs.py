"""Run with python3 tests/previs.py (C++17, FFmpeg and ffprobe on PATH)."""
import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import previs, previs_reference
from server.backends.base import RunResult
from server.backends.mflux_backend import MfluxEngine, MfluxStills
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
            board["defaults"]["previsMode"] = "blockout"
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

    def test_photographic_beats_and_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "work", root)
            project = root / "photo"
            project.mkdir()
            anchor = project / "opening.jpeg"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=blue:s=96x64", "-frames:v", "1", str(anchor)], check=True)
            board = default_board("Photo")
            board["defaults"].update(resolution="832x480", llm="none")
            first, second = [default_shot(board["defaults"]) for _ in range(2)]
            first.update(prompt="Pose / Action: Carry the ladder. Set it down.", frames=24,
                         startRef={"path": "photo/opening.jpeg"})
            second.update(prompt="Extend the ladder.", frames=24,
                          startRef={"kind": "chain", "from": first["id"]})
            board["shots"] = [first, second]
            store.save("photo", board)
            calls = []
            engine = MfluxEngine(dict(id="editor", references="edit", command="/usr/bin/true"))

            def render_pose(editor, spec, *_):
                argv = spec.payload["argv"]
                calls.append((argv[argv.index("--prompt")+1], argv[argv.index("--image-paths")+1]))
                shutil.copyfile(anchor, spec.expected_outputs[0])
                return RunResult(exit_code=0)

            with patch.object(previs_reference, "load_engines", return_value=[engine]), \
                 patch.object(MfluxStills, "run", render_pose):
                held = []

                @contextlib.contextmanager
                def gpu():
                    held.append(len(calls))
                    yield

                result = previs.generate(store, "photo", second["id"], gpu)
                self.assertTrue((root/result["url"][7:]).exists())
                self.assertEqual(len(calls), 3)
                # Each image-model pose ran inside the GPU guard.
                self.assertEqual(held, [0, 1, 2])
                self.assertIn("Carry the ladder", calls[0][0])
                self.assertIn("Set it down", calls[1][0])
                self.assertIn("Extend the ladder", calls[2][0])
                self.assertIn("pose-", calls[2][1])
                self.assertEqual(previs.generate(store, "photo", second["id"]), result)
                self.assertEqual(len(calls), 3)
                board["shots"][1]["prompt"] = "Fold the ladder."
                store.save("photo", board)
                previs.generate(store, "photo", second["id"])
                self.assertIn("Fold the ladder", calls[-1][0])
                self.assertEqual(len(calls), 4)

    def test_poses_hold_the_gpu(self):
        from server.orchestrator import Orchestrator
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orch = Orchestrator(None, Store(root / "work", root), workspace=root, data_dir=root)
            with orch.previs_gpu():
                # While a pose runs, every one-GPU-job guard sees the GPU busy,
                # but the stills panel does not show a stills job.
                self.assertTrue(orch.stills_busy)
                self.assertTrue(orch.status()["previs"]["busy"])
                self.assertFalse(orch.status()["stills"]["busy"])
                with self.assertRaises(RuntimeError):
                    orch.start("anything")
            self.assertFalse(orch.stills_busy)
            render = threading.Event()
            orch._thread = threading.Thread(target=render.wait)
            orch._thread.start()
            try:
                with self.assertRaises(ValueError):
                    with orch.previs_gpu():
                        pass
                self.assertFalse(orch.status()["previs"]["busy"])
            finally:
                render.set()
                orch._thread.join()

    def test_invalid_motion(self):
        plan = previs.suggested_plan({})
        plan["objects"][0]["finish"] = 0
        with self.assertRaises(ValueError):
            previs.instructions(plan, (832, 480), 240)


if __name__ == "__main__":
    unittest.main()
