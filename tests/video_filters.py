"""Filter recipes, final-cut staleness, and real FFmpeg output."""

from __future__ import annotations

import json
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import assemble, video_filters

FFMPEG = shutil.which("ffmpeg")


class VideoFiltersTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.user_filters = self.data / video_filters.USER_DIRECTORY
        self.user_filters.mkdir()

    def test_catalog_and_amount(self):
        filters = video_filters.catalog(self.data)
        self.assertEqual(filters[0]["label"], "Old TV Grain & Scratches")
        self.assertIn("noise=c0s=2", video_filters.resolve({"id": "old-tv"}, self.data))
        preview = video_filters.resolve({"id": "old-tv", "amount": 12}, self.data)
        self.assertEqual(preview, ",".join(["noise=c0s=3:c0f=t+u", *video_filters._film_wear(12)]))
        noticeable = video_filters.resolve({"id": "old-tv", "amount": 50}, self.data)
        self.assertEqual(noticeable, ",".join(["noise=c0s=29:c0f=t+u", *video_filters._film_wear(50)]))
        clean = video_filters.resolve({"id": "old-tv", "amount": 0}, self.data)
        self.assertIn("noise=c0s=0", clean)
        self.assertNotIn("drawbox", clean)
        with self.assertRaisesRegex(ValueError, "whole number"):
            video_filters.resolve({"id": "old-tv", "amount": True}, self.data)

    def test_dust_specks_have_varied_sizes_capped_in_output_pixels(self):
        boxes = video_filters._film_wear(12)
        dust = [box for box in boxes if "mod(n+" in box]
        shapes = {}
        for box in dust:
            match = re.search(r"x=iw\*([\d.]+)\+(\d+):y=ih\*([\d.]+)\+(\d+):w=(\d+):h=(\d+):", box)
            self.assertIsNotNone(match, box)
            x, dx, y, dy, width, height = match.groups()
            shapes.setdefault((x, y), []).append(tuple(map(int, (dx, dy, width, height))))
            self.assertTrue(box.endswith(",2)'"), box)
        sizes = set()
        for shape in shapes.values():
            width = max(dx + w for dx, _, w, _ in shape)
            height = max(dy + h for _, dy, _, h in shape)
            self.assertLessEqual(max(width, height), 5)
            sizes.add((width, height))
        self.assertGreater(len(sizes), 3)
        self.assertIn((5, 3), sizes)
        self.assertIn((2, 5), sizes)

    def test_recipe_changes_make_an_export_stale(self):
        spec = {"schema": 1, "label": "Custom", "stages": [
            {"filter": "eq", "options": {"saturation": 0.5}},
        ]}
        plugin = self.user_filters / "custom.json"
        plugin.write_text(json.dumps(spec))
        project = self.data / "project"
        project.mkdir()
        assemble.final_path(project).touch()
        board = {"assembly": {"pictureFilter": {"id": "custom"}}}
        options = assemble.board_options(board, project, self.data)
        board["finalVideo"] = {"settingsFingerprint": options["fingerprint"]}
        self.assertEqual(assemble.final_stale_reason(board, project, self.data), "")
        spec["stages"][0]["options"]["saturation"] = 0.25
        plugin.write_text(json.dumps(spec))
        self.assertIn("changed", assemble.final_stale_reason(board, project, self.data))
        plugin.unlink()
        self.assertIn("not installed", assemble.final_stale_reason(board, project, self.data))

    def test_rejects_arbitrary_ffmpeg_graphs(self):
        bad = self.user_filters / "bad.json"
        bad.write_text(json.dumps({"schema": 1, "label": "Invalid", "stages": [
            {"filter": "eq", "options": {"brightness": "0.1,noise=c0s=100"}},
        ]}))
        self.assertNotIn("bad", {f["id"] for f in video_filters.catalog(self.data)})
        with self.assertRaisesRegex(ValueError, "Invalid value for eq.brightness"):
            video_filters.resolve({"id": "bad"}, self.data)
        with self.assertRaisesRegex(ValueError, "valid assembly filter"):
            video_filters.resolve({"id": "../bad"}, self.data)

    @unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "ffmpeg and ffprobe are needed")
    def test_picture_filter_marks_keep_their_pixel_size_after_upscale(self):
        source = self.data / "source.mp4"
        upscaled = self.data / "upscaled.mp4"
        for path, size in ((source, "96x64"), (upscaled, "192x128")):
            subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                            f"color=black:s={size}:r=24:d=0.25", str(path)], check=True)

        width, height = 384, 256
        for inputs, join_size in (({}, (96, 64)), ({str(source): str(upscaled)}, (192, 128))):
            with self.subTest(join_size=join_size):
                out = self.data / f"cut-{join_size[0]}.mp4"
                result = assemble.assemble([("scene", source)], out, *join_size, options={
                    "inputs": inputs, "exportShort": height,
                    "pictureFilterChain": "drawbox=x=20:y=20:w=5:h=3:color=white:t=fill",
                })
                self.assertTrue(result.ok, result.log or result.error)
                frame = subprocess.check_output([FFMPEG, "-v", "error", "-i", str(out),
                                                 "-frames:v", "1", "-pix_fmt", "gray",
                                                 "-f", "rawvideo", "-"])
                self.assertEqual(len(frame), width * height)
                mark = {divmod(index, width) for index, value in enumerate(frame) if value > 128}
                self.assertEqual(mark, {(y, x) for y in range(20, 23) for x in range(20, 25)})

    @unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "ffmpeg and ffprobe are needed")
    def test_real_clip_preserves_sepia_with_adjustable_grain_and_unchanged_audio(self):
        source = self.data / "source.mp4"
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=0x91673e:s=96x64:r=24:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
                        "-pix_fmt", "yuv420p", str(source)], check=True)
        board = {}
        outputs = []
        for amount in (None, 0, 50):
            board["assembly"] = {} if amount is None else {"pictureFilter": {"id": "old-tv", "amount": amount}}
            out = self.data / f"cut-{amount}.mp4"
            result = assemble.assemble([("scene", source)], out, 96, 64,
                                       options=assemble.board_options(board, self.data, self.data))
            self.assertTrue(result.ok, result.log or result.error)
            self.assertAlmostEqual(result.seconds, 1, delta=0.05)
            outputs.append(out)

        def decode(path, *args):
            return subprocess.check_output([FFMPEG, "-v", "error", "-i", str(path), *args, "-"])

        colour, clean, grain = [decode(out, "-ss", "0.62", "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo")
                                for out in outputs]
        self.assertTrue(colour)
        self.assertEqual(colour, clean)
        luma = 96 * 64
        for plane in (slice(luma, luma + luma // 4), slice(luma + luma // 4, None)):
            reference = statistics.median(colour[plane])
            self.assertGreater(abs(reference - 128), 15)
            self.assertAlmostEqual(statistics.median(grain[plane]), reference, delta=2)
        self.assertGreater(statistics.pstdev(grain[:96 * 64]), statistics.pstdev(clean[:96 * 64]) + 5)
        audio = [decode(out, "-vn", "-f", "s16le") for out in outputs]
        self.assertTrue(audio[0])
        self.assertEqual(audio[0], audio[2])

    @unittest.skipUnless(FFMPEG, "ffmpeg is needed")
    def test_film_wear_draws_intermittent_vertical_scratches(self):
        plugin = self.user_filters / "scratches.json"
        plugin.write_text(json.dumps({"schema": 1, "label": "Scratches", "stages": [
            {"filter": "film_wear", "options": {"strength": 8}},
        ]}))
        chain = video_filters.resolve({"id": "scratches"}, self.data)
        width, height = 192, 108
        raw = subprocess.check_output([
            FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"color=black:s={width}x{height}:r=24:d=2",
            "-vf", chain, "-pix_fmt", "gray", "-f", "rawvideo", "-",
        ])
        size = width * height
        frames = [raw[i:i + size] for i in range(0, len(raw), size)]
        lengths = [max(sum(v > 10 for v in frame[x::width])
                       for x in range(width)) for frame in frames]
        self.assertEqual(len(frames), 48)
        self.assertLess(min(lengths), 4)
        self.assertGreater(max(lengths), height // 2)


if __name__ == "__main__":
    unittest.main()
