"""An overlay keeps its shape in the final cut and in the composite preview.

Run:  python3 tests/overlay_fit.py
"""
from __future__ import annotations

import base64
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import composite_preview, overlay_fit  # noqa: E402
from server.assemble import assemble  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
W, H = 640, 360


def run(*args, data=None) -> bytes:
    return subprocess.run([FFMPEG, "-v", "error", "-y", *map(str, args)],
                          input=data, capture_output=True, check=True).stdout


def grey(source: list, data=None) -> bytes:
    return run(*source, "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-", data=data)


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class OverlayFit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def frames(self, w, h, width=W, height=H, sar="1", mode="full"):
        """Grey overlay with a centred white square, over a green scene."""
        side = min(w, h) // 2 // 2 * 2
        clip, plate, out = (self.dir / n for n in ("clip.mp4", "plate.mp4", "out.mp4"))
        run("-f", "lavfi", "-i", f"color=0x00ff00:s={width}x{height}:r=24:d=0.3", "-pix_fmt", "yuv420p", clip)
        run("-f", "lavfi", "-i", f"color=gray:s={w}x{h}:r=24:d=0.3,drawbox=x={(w-side)//2}:y={(h-side)//2}"
            f":w={side}:h={side}:color=white:t=fill,setsar={sar}", "-pix_fmt", "yuv420p", "-crf", "8", plate)
        done = assemble([("one", clip)], out, width=width, height=height, options={
            "globalOverlay": {"mode": mode}, "globalOverlayPath": str(plate)})
        self.assertTrue(done.ok, (done.error, done.log))
        png = base64.b64decode(composite_preview.render(clip, plate, 0, {"frame": 2})["data"])
        return {"final": grey(["-i", out]), "preview": grey(["-i", "pipe:0"], png)}

    def square(self, px, width=W, height=H):
        return (sum(px[height // 2 * width + x] > 190 for x in range(width)),
                sum(px[y * width + width // 2] > 190 for y in range(height)))

    def test_shapes_are_kept(self):
        for mode in ("full", "green"):
            for w, h in ((360, 640), (640, 480), (1708, 1254), (1280, 400), (320, 180)):
                for name, px in self.frames(w, h, mode=mode).items():
                    across, down = self.square(px)
                    self.assertLessEqual(abs(across - down), 4, (mode, name, w, h, across, down))

    def test_bars_are_black(self):
        for name, px in self.frames(360, 640, mode="green").items():
            self.assertLess(px[H // 2 * W + 20], 24, name)
            self.assertLess(px[H // 2 * W + W - 20], 24, name)

    def test_near_match_fills_the_frame(self):
        for width, height in ((960, 544), (1344, 768), (544, 960)):
            w, h = (1920, 1080) if width > height else (1080, 1920)
            for name, px in self.frames(w, h, width, height).items():
                corners = (px[0], px[width - 1], px[(height - 1) * width], px[-1])
                self.assertGreater(min(corners), 90, (name, width, height, corners))

    def test_non_square_pixels(self):
        # 720x480 shown at 16:9: circles are only round if the pixels are widened.
        px = self.frames(720, 480, sar="32/27")["final"]
        across, down = self.square(px)
        self.assertAlmostEqual(across / down, 32 / 27, delta=0.04)

    def test_browser_uses_the_same_rule(self):
        js = (ROOT / "js" / "composite-preview.js").read_text()
        self.assertEqual(float(re.search(r"OVERLAY_SNAP = ([\d.]+)", js).group(1)), overlay_fit.SNAP)


if __name__ == "__main__":
    unittest.main()
