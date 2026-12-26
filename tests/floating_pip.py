"""A green-screen inset floats as a rounded card, in the preview and the cut.

Run:  python3 tests/floating_pip.py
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

from server import composite_preview, floating_pip  # noqa: E402
from server.assemble import assemble, assembly_fingerprint  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
W, H = 480, 272
GREEN, RED, BLUE, GREY = "0x00b140", "0xc02020", "0x2040c0", "0x909090"


def run(*args, data=None) -> bytes:
    return subprocess.run([FFMPEG, "-v", "error", "-y", *map(str, args)],
                          input=data, capture_output=True, check=True).stdout


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class FloatingBox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.dir = Path(tmp.name)
        cls.right = cls.clip("right", GREEN, (300, 120, 180, 152))
        cls.left = cls.clip("left", GREEN, (0, 0, 180, 152))
        cls.plain = cls.clip("plain", GREY, None)
        cls.person = cls.clip("person", GREEN, (200, 60, 80, 212), (150, 150, 180, 30))
        cls.plate = cls.clip("plate", RED, None, frames=48)
        cls.long = cls.clip("long", RED, None, frames=96)

    @classmethod
    def clip(cls, name, back, *boxes, frames=24):
        out = cls.dir / f"{name}.mp4"
        draw = "".join(f",drawbox={x}:{y}:{w}:{h}:{BLUE}:fill" for x, y, w, h in filter(None, boxes))
        run("-f", "lavfi", "-i", f"color={back}:s={W}x{H}:r=24", "-frames:v", frames,
            "-vf", "format=gbrp" + draw, "-pix_fmt", "yuv420p", "-crf", 8, out)
        return out

    def cut(self, *clips, plate=None, **overlay):
        out = self.dir / f"{self.id().rsplit('.', 1)[-1]}.mp4"
        result = assemble([(c.stem, c) for c in clips], out, width=W, height=H, options={
            "globalOverlay": {"mode": "green", **overlay}, "globalOverlayPath": str(plate or self.long)})
        self.assertTrue(result.ok, (result.error, result.log))
        self.assertEqual(list(self.dir.glob("*.pip*")), [])
        return out, result

    def frame(self, video, number):
        return run("-i", video, "-vf", f"select=eq(n\\,{number})", "-frames:v", 1, "-pix_fmt", "rgb24", "-f", "rawvideo", "-")

    def colour(self, raw, x, y):
        r, g, b = raw[3 * (y * W + x):3 * (y * W + x) + 3]
        return ("red" if r > 1.5 * max(g, b, 20) else "green" if g > 1.5 * max(r, b, 20)
                else "blue" if b > 1.5 * max(r, g, 20) else "dark" if max(r, g, b) < 40 else "grey")

    def find(self, clip):
        return floating_pip.find_box(clip, 0, 1, W, H)

    def test_finds_only_a_box(self):
        for got, want in ((self.find(self.right), (300, 120, 480, 272)), (self.find(self.left), (0, 0, 180, 152))):
            left, top, w, h = got
            for a, b in zip((left, top, left + w, top + h), want):
                self.assertLessEqual(abs(a - b), 3, (got, want))
        self.assertIsNone(self.find(self.plain))
        self.assertIsNone(self.find(self.person))

    def test_card_has_background_all_round_and_round_corners(self):
        out, _ = self.cut(self.right, pip=True)
        raw = self.frame(out, 12)
        x, y, w, h = floating_pip.layout(self.find(self.right), floating_pip.settings(True), W, H)
        self.assertEqual(self.colour(raw, x + w // 2, y + h // 2), "blue")
        for px, py in ((x - 25, y + 20), (x + w // 2, y - 20), (W - 3, y + 20), (x + 40, H - 2)):
            self.assertIn(self.colour(raw, px, py), ("red", "dark"), (px, py))
        self.assertNotEqual(self.colour(raw, x + 1, y + 1), "blue")
        self.assertNotIn("green", {self.colour(raw, px, py) for px in range(0, W, 2) for py in range(0, H, 2)})

    def test_preview_matches_the_cut(self):
        for pip in (True, {"size": 50, "corners": 0, "gap": 10, "border": 0, "shadow": 0},
                    {"size": 25, "corners": 50, "gap": 0, "border": 20, "shadow": 100}):
            final = self.frame(self.cut(self.right, pip=pip)[0], 12)
            shown = base64.b64decode(composite_preview.render(self.right, self.long, 0, {"frame": 12, "pip": pip})["data"])
            shown = run("-i", "pipe:0", "-pix_fmt", "rgb24", "-f", "rawvideo", "-", data=shown)
            far = sum(abs(a - b) > 40 for a, b in zip(final, shown))
            self.assertLess(far / len(final), 0.004, pip)

    def test_each_scene_is_handled_by_what_it_holds(self):
        out, result = self.cut(self.right, self.plain, self.person, self.left, pip={"shadow": 0})
        at = {n: self.frame(out, n) for n in (0, 23, 24, 47, 60, 72, 95)}
        for n in (0, 23):
            self.assertEqual((self.colour(at[n], 400, 200), self.colour(at[n], 90, 70)), ("blue", "red"), n)
        for n in (24, 47):
            self.assertEqual({self.colour(at[n], x, y) for x in (5, 90, 400) for y in (5, 70, 200)}, {"grey"}, n)
        self.assertEqual((self.colour(at[60], 240, 200), self.colour(at[60], 20, 20)), ("blue", "red"))
        for n in (72, 95):
            self.assertEqual((self.colour(at[n], 90, 70), self.colour(at[n], 400, 200)), ("blue", "red"), n)
        self.assertEqual(sum("ordinary green-screen key" in line for line in result.log), 2)

    def test_scene_shows_as_filmed_once_the_overlay_ends(self):
        out, result = self.cut(self.right, self.right, self.right, plate=self.plate, pip=True)
        self.assertEqual(self.colour(self.frame(out, 47), 20, 20), "red")
        after = self.frame(out, 48)
        self.assertEqual((self.colour(after, 20, 20), self.colour(after, 478, 270)), ("green", "blue"))
        self.assertFalse([line for line in result.log if "overlay ends" in line])
        _, result = self.cut(self.right, self.clip("tail", GREEN, (300, 120, 180, 152), frames=36), plate=self.plate, pip=True)
        self.assertEqual(sum("overlay ends" in line for line in result.log), 1)

    def test_overlay_as_long_as_the_cut_covers_its_last_frame(self):
        scene = self.clip("scene", GREEN, (300, 120, 180, 152), frames=28)
        for scenes in (1, 2, 4, 7):
            plate = self.clip(f"plate{scenes}", RED, None, frames=28 * scenes)
            for pip in (True, None):
                out, _ = self.cut(*[scene] * scenes, plate=plate, pip=pip)
                for n in (28 * scenes - 2, 28 * scenes - 1):
                    self.assertEqual(self.colour(self.frame(out, n), 20, 20), "red", (scenes, pip, n))

    def test_off_leaves_the_box_where_it_was(self):
        raw = self.frame(self.cut(self.right)[0], 12)
        self.assertEqual((self.colour(raw, 478, 270), self.colour(raw, 20, 20)), ("blue", "red"))

    def test_settings_are_checked(self):
        self.assertIsNone(floating_pip.settings(None))
        self.assertIsNone(floating_pip.settings(False))
        self.assertEqual(floating_pip.settings({"gap": 9}), {**floating_pip.settings(True), "gap": 9})
        for bad in ({"size": 9}, {"gap": 1.5}, {"shadow": True}, {"tilt": 1}, "yes", 1, []):
            with self.assertRaises(ValueError):
                floating_pip.settings(bad)

    def test_browser_and_mcp_use_the_same_settings(self):
        js = (ROOT / "js" / "composite-preview.js").read_text()
        for name, (default, low, high) in floating_pip.OPTIONS.items():
            self.assertRegex(js, rf"\b{name}: \[{default}, {low}, {high},")
            schema = f'"{name}": {{"type": "integer", "minimum": {low}, "maximum": {high}, "default": {default},'
            self.assertEqual((ROOT / "mcp" / "server.py").read_text().count(schema), 2, name)

    def test_changing_it_dates_the_cut(self):
        def key(**kw):
            return assembly_fingerprint({"assembly": {"globalOverlay": {"path": "a", "mode": "green", **kw}}})
        self.assertEqual(len({key(), key(pip=floating_pip.settings(True)), key(pip=floating_pip.settings({"gap": 9}))}), 3)


if __name__ == "__main__":
    unittest.main()
