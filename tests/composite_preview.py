"""The composite preview shows the right overlay frame on trimmed scenes.

Run:  python3 tests/composite_preview.py
"""
from __future__ import annotations

import base64
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import composite_preview  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
STEP = 6        # grey levels per overlay frame, so a frame can be told by eye or by number


def run(*args, data=None) -> bytes:
    return subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", *map(str, args)] if data is None
                          else [FFMPEG, "-v", "error", "-y", *map(str, args)],
                          input=data, capture_output=True, check=True).stdout


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class TrimmedPreview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dir = Path(cls.tmp.name)
        cls.clip = cls.dir / "clip.mp4"
        run("-f", "lavfi", "-i", "color=0x00ff00:s=64x64:r=24", "-frames:v", 72, "-pix_fmt", "yuv420p", cls.clip)

    def plate(self, name, frames, rate=24, keep="1"):
        """Overlay whose frame n is grey level 20 + 6n (n on its own clock)."""
        out = self.dir / name
        run("-f", "lavfi", "-i", f"color=black:s=64x64:r={rate}", "-frames:v", frames,
            "-vf", f"format=gray,geq=lum='20+{STEP}*N',select='{keep}',format=yuv444p",
            "-fps_mode", "vfr", "-qp", 0, out)
        return out

    def shown(self, plate, trim_in, frame):
        png = base64.b64decode(composite_preview.render(self.clip, plate, trim_in, {"frame": frame})["data"])
        grey = run("-i", "pipe:0", "-frames:v", 1, "-vf", "crop=2:2:30:30,scale=1:1", "-pix_fmt", "gray",
                   "-f", "rawvideo", "-", data=png)[0]
        return round((grey - 20) / STEP)

    def check(self, plate, cases):
        with ThreadPoolExecutor(4) as pool:
            got = list(pool.map(lambda c: self.shown(plate, c[0], c[1]), cases))
        self.assertEqual(got, [c[2] for c in cases], cases)

    def test_every_trim_starts_at_the_first_overlay_frame(self):
        plate = self.plate("p.mp4", 30)
        self.check(plate, [(round(n / 24, 4), n, 0) for n in range(0, 25)])

    def test_later_frames_line_up(self):
        plate = self.plate("p.mp4", 30)
        self.check(plate, [(round(n / 24, 4), n + ahead, ahead)
                           for n in (1, 2, 5, 11, 14) for ahead in (1, 7, 29)])

    def test_before_the_trim_shows_the_first_frame(self):
        self.check(self.plate("p.mp4", 30), [(0.5, 3, 0)])

    def test_short_overlay_repeats(self):
        plate = self.plate("p.mp4", 30)
        self.check(plate, [(0.0833, 2 + 29, 29), (0.0833, 2 + 30, 0), (0.0833, 2 + 65, 5)])

    def test_slow_overlay_holds_its_frame(self):
        # 10 fps, 1 second: its last frame starts at 0.9 s and holds to the end.
        plate = self.plate("slow.mp4", 10, rate=10)
        self.check(plate, [(0.0833, 2 + 23, 9), (0.0833, 2, 0)])

    def test_screen_recording_with_a_still_stretch(self):
        # Nothing recorded between frames 3 and 27, as when the screen is still.
        plate = self.plate("still.mp4", 30, keep="lt(n,4)+gte(n,27)")
        self.check(plate, [(0.0833, 2 + 15, 3), (0.0833, 2 + 28, 28)])


if __name__ == "__main__":
    unittest.main()
