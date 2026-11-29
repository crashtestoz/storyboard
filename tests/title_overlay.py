"""The title overlay and 1080 export on the assembled cut, measured on real video.

Run:  python3 tests/title_overlay.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import title_overlay  # noqa: E402
from server.assemble import assemble, assembly_fingerprint  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
OSASCRIPT = shutil.which("osascript")


def clip(path: Path, size: str, seconds: float = 1.0) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c=0x808080:s={size}:r=24:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={seconds}",
                    "-shortest", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def frame_size(video: Path) -> tuple[int, int]:
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", str(video)],
                         capture_output=True, text=True, check=True).stdout.strip()
    w, h = out.split(",")
    return int(w), int(h)


def band_luma(video: Path, top: float, height: float) -> tuple[float, float]:
    """(mean, max) brightness of a full-width horizontal band, as fractions of the frame."""
    crop = f"crop=iw:ih*{height}:0:ih*{top}"
    out = subprocess.run([FFMPEG, "-v", "error", "-ss", "0.5", "-i", str(video), "-frames:v", "1",
                          "-vf", f"{crop},signalstats,metadata=mode=print:file=-", "-f", "null", "-"],
                         capture_output=True, text=True).stdout
    stats = dict(line.split("=", 1) for line in out.split() if line.startswith("lavfi.signalstats."))
    return float(stats["lavfi.signalstats.YAVG"]), float(stats["lavfi.signalstats.YMAX"])


class SettingsTests(unittest.TestCase):
    def test_off_unless_enabled_with_text(self):
        self.assertIsNone(title_overlay.settings({}))
        self.assertIsNone(title_overlay.settings({"textOverlay": {"enabled": False, "text": "Hi"}}))
        self.assertIsNone(title_overlay.settings({"textOverlay": {"enabled": True, "text": "  "}}))

    def test_checked(self):
        got = title_overlay.settings({"textOverlay": {"enabled": True, "text": " Hey  it's Gwen "}})
        self.assertEqual(got, {"text": "Hey it's Gwen", "highlight": "", "position": "bottom"})
        with self.assertRaises(ValueError):
            title_overlay.settings({"textOverlay": {"enabled": True, "text": "Hi", "position": "left"}})
        with self.assertRaises(ValueError):
            title_overlay.settings({"textOverlay": {"enabled": True, "text": "x" * 81}})

    def test_highlight_runs(self):
        runs = title_overlay.runs("Hey it's Gwen", "Gwen")
        self.assertEqual([r["text"] for r in runs], ["Hey it's ", "Gwen"])
        self.assertEqual(runs[1]["color"], list(title_overlay.GOLD))
        self.assertEqual(len(title_overlay.runs("Hey it's Gwen", "Bob")), 1)

    def test_output_size(self):
        self.assertEqual(title_overlay.output_size(544, 960, False), (544, 960))
        self.assertEqual(title_overlay.output_size(544, 960, True), (1080, 1920))
        self.assertEqual(title_overlay.output_size(960, 544, True), (1920, 1080))
        self.assertEqual(title_overlay.output_size(768, 1024, True), (1080, 1440))

    def test_fingerprint_unchanged_without_the_settings(self):
        board = {"assembly": {"backgroundVolume": 1}, "shots": []}
        before = assembly_fingerprint(board)
        self.assertEqual(before, assembly_fingerprint({"assembly": {"backgroundVolume": 1}, "shots": []}))
        board["assembly"]["textOverlay"] = {"enabled": True, "text": "Hi"}
        self.assertNotEqual(before, assembly_fingerprint(board))


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg not on PATH")
class AssembledTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.parts = [("01 a", clip(self.dir / "a.mp4", "544x960")), ("02 b", clip(self.dir / "b.mp4", "544x960"))]

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_plain_cut_unchanged(self):
        res = assemble(self.parts, self.dir / "final.mp4", 544, 960, options={})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(frame_size(res.path), (544, 960))

    def test_upscale_only(self):
        res = assemble(self.parts, self.dir / "final.mp4", 544, 960, options={"upscale1080": True})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(frame_size(res.path), (1080, 1920))
        self.assertAlmostEqual(res.seconds, 2.0, delta=0.05)

    @unittest.skipUnless(OSASCRIPT, "the overlay is drawn by macOS")
    def test_overlay_drawn_at_the_bottom(self):
        overlay = {"enabled": True, "text": "Hey it's Gwen", "highlight": "Gwen", "position": "bottom"}
        res = assemble(self.parts, self.dir / "final.mp4", 544, 960,
                       options={"upscale1080": True, "textOverlay": overlay})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(frame_size(res.path), (1080, 1920))
        self.assertAlmostEqual(res.seconds, 2.0, delta=0.05)
        self.assertFalse((self.dir / "final.title.png").exists())
        # white text in the band around 73 % of the height, nothing that bright up top
        _, text_max = band_luma(res.path, 0.70, 0.06)
        top_mean, top_max = band_luma(res.path, 0.05, 0.3)
        self.assertGreater(text_max, 200)
        self.assertLess(top_max, 140)
        # the gradient darkens the bottom of the frame
        bottom_mean, _ = band_luma(res.path, 0.9, 0.1)
        self.assertLess(bottom_mean, top_mean - 20)


if __name__ == "__main__":
    unittest.main()
