"""Sound effects laid over the assembled cut (shot["soundEffects"]), measured on real audio.

Run:  python3 tests/sound_effects.py
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.app import _keep_locked_shots  # noqa: E402
from server.assemble import assemble, assembly_fingerprint, board_options  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


def silent_clip(path: Path, seconds: float) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c=gray:s=320x180:r=24:d={seconds}",
                    "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={seconds}",
                    "-shortest", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def click(path: Path) -> Path:
    """A 50 ms burst, loud enough to find."""
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=f=1000:r=48000:d=0.05", "-af", "volume=0.8", str(path)], check=True)
    return path


def onset(video: Path) -> float:
    """Time (s) of the first sample above -30 dBFS in the cut's audio."""
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "48000",
                          "-f", "f32le", "-"], capture_output=True).stdout
    import array
    a = array.array("f"); a.frombytes(raw)
    for i, x in enumerate(a):
        if abs(x) > 0.0316:
            return i / 48000
    return -1.0


@unittest.skipUnless(FFMPEG, "ffmpeg not on PATH")
class SoundEffects(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.project = self.tmp / "b"
        for n in (1, 2):
            (self.project / "shots" / f"{n:02d}").mkdir(parents=True)
            silent_clip(self.project / "shots" / f"{n:02d}" / "clip.mp4", 3.0)
        (self.project / "refs").mkdir()
        click(self.project / "refs" / "clap.wav")
        self.board = {"shots": [
            {"id": "a", "status": "done", "outputs": ["b/shots/01/clip.mp4"], "trimOut": 0.5},
            {"id": "b", "status": "done", "outputs": ["b/shots/02/clip.mp4"], "trimIn": 1.0,
             "soundEffects": [{"path": "b/refs/clap.wav", "label": "clap.wav", "at": 1.5, "volume": 1}]},
        ]}

    def cut(self, board):
        options = board_options(board, self.project, self.tmp)
        parts = [(f"{i:02d}", self.project / "shots" / f"{i:02d}" / "clip.mp4") for i in (1, 2)]
        out = self.tmp / "final.mp4"
        res = assemble(parts, out, 320, 180, options=options)
        self.assertTrue(res.ok, res.error + "\n" + "\n".join(res.log))
        return out, res

    def test_the_effect_lands_on_its_moment_in_the_cut(self):
        # Scene 1 keeps 2.5 s; scene 2 starts 1.0 s into its clip, so 1.5 s into
        # that clip is 0.5 s into scene 2: 3.0 s into the cut.
        out, res = self.cut(self.board)
        self.assertAlmostEqual(onset(out), 3.0, delta=0.03)
        self.assertTrue(any("sound effect" in line for line in res.log))

    def test_an_effect_in_the_trimmed_head_is_left_out_with_a_warning(self):
        board = copy.deepcopy(self.board)
        board["shots"][1]["soundEffects"][0]["at"] = 0.5
        out, res = self.cut(board)
        self.assertEqual(onset(out), -1.0)
        self.assertTrue(any("left out" in line for line in res.log))

    def test_a_missing_file_stops_the_cut_with_a_reason(self):
        board = copy.deepcopy(self.board)
        board["shots"][1]["soundEffects"][0]["path"] = "b/refs/nope.wav"
        with self.assertRaisesRegex(ValueError, "missing"):
            board_options(board, self.project, self.tmp)

    def test_the_fingerprint_follows_the_effects_only_when_there_are_any(self):
        plain = copy.deepcopy(self.board)
        del plain["shots"][1]["soundEffects"]
        moved = copy.deepcopy(self.board)
        moved["shots"][1]["soundEffects"][0]["at"] = 1.6
        fps = {assembly_fingerprint(b) for b in (plain, self.board, moved)}
        self.assertEqual(len(fps), 3)
        empty = copy.deepcopy(plain)
        empty["shots"][1]["soundEffects"] = []
        self.assertEqual(assembly_fingerprint(empty), assembly_fingerprint(plain))

    def test_a_locked_shot_still_takes_sound_effects_from_the_page(self):
        stored = copy.deepcopy(self.board)
        stored["shots"][1]["locked"] = True
        stored["shots"][1]["prompt"] = "kept"
        page = copy.deepcopy(self.board)
        page["shots"][1]["prompt"] = "edited"
        page["shots"][1]["soundEffects"][0]["at"] = 2.0
        _keep_locked_shots(page, stored)
        self.assertEqual(page["shots"][1]["prompt"], "kept")
        self.assertEqual(page["shots"][1]["soundEffects"][0]["at"], 2.0)
        del page["shots"][1]["soundEffects"]
        _keep_locked_shots(page, stored)
        self.assertNotIn("soundEffects", page["shots"][1])


if __name__ == "__main__":
    unittest.main()
