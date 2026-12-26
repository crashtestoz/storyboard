"""The composite preview and the final cut key the same green.

Run:  python3 tests/green_key.py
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

from server import composite_preview, green_key  # noqa: E402
from server.assemble import assemble, assembly_fingerprint  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
KEYED = ["00ff00", "00b140", "28b446", "32a852", "1e8c32", "3cdc50"]
KEPT = ["90b890", "808080", "c89678", "2040c0", "ffffff", "60a030"]
SIZE = 64


def run(*args, data=None) -> bytes:
    return subprocess.run([FFMPEG, "-v", "error", "-y", *map(str, args)],
                          input=data, capture_output=True, check=True).stdout


def video(path: Path, colours: list[str]) -> Path:
    """Vertical bars, one per colour."""
    inputs = [a for c in colours for a in ("-f", "lavfi", "-i", f"color=0x{c}:s={SIZE}x{SIZE}:r=24:d=0.5")]
    join = [] if len(colours) == 1 else ["-filter_complex", f"hstack=inputs={len(colours)}"]
    run(*inputs, *join, "-pix_fmt", "yuv420p", "-crf", "8", path)
    return path


def bars(source: list, count: int, data=None) -> list[tuple[int, ...]]:
    raw = run(*source, "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-", data=data)
    width = count * SIZE
    at = [3 * (SIZE // 2 * width + i * SIZE + SIZE // 2) for i in range(count)]
    return [tuple(raw[a:a + 3]) for a in at]


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class GreenKey(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def both(self, tolerance=None):
        colours = KEYED + KEPT
        n = len(colours)
        clip = video(self.dir / "clip.mp4", colours)
        plate = video(self.dir / "plate.mp4", ["ff0000"] * n)   # the frame's shape: no bars
        args = {} if tolerance is None else {"tolerance": tolerance}
        png = base64.b64decode(composite_preview.render(clip, plate, 0, {"frame": 2, **args})["data"])
        out = self.dir / "final.mp4"
        result = assemble([("one", clip)], out, width=n * SIZE, height=SIZE, options={
            "globalOverlay": {"mode": "green", **args}, "globalOverlayPath": str(plate)})
        self.assertTrue(result.ok, (result.error, result.log))
        return (bars(["-i", clip], n), bars(["-i", "pipe:0"], n, png), bars(["-i", out], n))

    def close(self, a, b, msg, within=8):
        self.assertTrue(all(abs(x - y) <= within for x, y in zip(a, b)), (msg, a, b))

    def test_default_keys_greens_and_keeps_the_rest(self):
        source, preview, final = self.both()
        for i, colour in enumerate(KEYED + KEPT):
            want = (254, 0, 0) if colour in KEYED else source[i]
            self.close(preview[i], want, "preview " + colour)
            self.close(final[i], want, "final " + colour)

    def test_preview_matches_final_at_other_tolerances(self):
        for tolerance in (0, 75, 110, green_key.MAX_TOLERANCE):
            _, preview, final = self.both(tolerance)
            for i, colour in enumerate(KEYED + KEPT):
                self.close(preview[i], final[i], f"{colour} at {tolerance}")

    def test_tolerance_is_checked(self):
        for bad in (-1, 190, 1.5, "75", True):
            with self.assertRaises(ValueError):
                green_key.tolerance(bad)

    def test_browser_uses_the_same_numbers(self):
        js = (ROOT / "js" / "composite-preview.js").read_text()
        found = re.search(r"GREEN_TOLERANCE = (\d+), GREEN_TOLERANCE_MAX = (\d+)", js)
        self.assertEqual(tuple(map(int, found.groups())),
                         (green_key.DEFAULT_TOLERANCE, green_key.MAX_TOLERANCE))
        self.assertIn("205 - Number(strength.value)", js)

    def test_changing_tolerance_dates_the_cut(self):
        def key(**kw):
            return assembly_fingerprint({"assembly": {"globalOverlay": {"path": "a", **kw}}})
        self.assertNotEqual(key(mode="green", tolerance=100), key(mode="green", tolerance=125))


if __name__ == "__main__":
    unittest.main()
