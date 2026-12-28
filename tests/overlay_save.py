"""A board save never changes the board-wide overlay; its own endpoint does.

Run:  python3 tests/overlay_save.py
"""
from __future__ import annotations

import copy
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.app import Handler  # noqa: E402
from server.store import Store  # noqa: E402


class OverlaySave(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name).resolve())
        self.slug = self.store.create("Overlay test")[0]
        refs = self.store.refs_dir(self.slug)
        refs.mkdir(parents=True, exist_ok=True)
        (refs / "over.mp4").write_bytes(b"video")
        self.rel = (refs / "over.mp4").resolve().relative_to(self.store.data_dir.resolve()).as_posix()
        self.handler = Handler.__new__(Handler)     # no socket: only its methods
        self.handler.ctx = types.SimpleNamespace(store=self.store, data_dir=self.store.data_dir)
        self.handler._send_json = lambda body, *a: body

    def post(self, **body):
        self.handler._read_json = lambda: body
        return self.handler._api_post(f"/api/boards/{self.slug}/global-overlay")

    def page(self):
        return copy.deepcopy(self.store.load(self.slug))

    def overlay(self):
        return (self.store.load(self.slug).get("assembly") or {}).get("globalOverlay")

    def save(self, page):
        return self.handler._save_from_page(self.slug, page)

    def test_old_tab_keeps_a_new_overlay_and_its_own_edits(self):
        page = self.page()
        self.post(path=self.rel, mode="green", tolerance=110)
        page.setdefault("assembly", {})["backgroundVolume"] = 0.3
        page["logline"] = "typed in the old tab"
        answer = self.save(page)
        self.assertEqual(self.overlay()["tolerance"], 110)
        self.assertEqual(answer["assembly"]["globalOverlay"], self.overlay())
        saved = self.store.load(self.slug)
        self.assertEqual(saved["assembly"]["backgroundVolume"], 0.3)
        self.assertEqual(saved["logline"], "typed in the old tab")

    def test_floating_box_is_saved_checked_and_kept(self):
        page = self.page()
        self.post(path=self.rel, mode="green", pip={"gap": 9})
        self.assertEqual(self.overlay()["pip"], {"size": 36, "corners": 8, "gap": 9, "border": 4, "shadow": 80})
        self.save(page)
        self.assertEqual(self.overlay()["pip"]["gap"], 9)
        with self.assertRaises(ValueError):
            self.post(path=self.rel, mode="green", pip={"gap": 99})
        for off in ({"pip": None}, {"pip": False}, {}):
            self.post(path=self.rel, mode="green", **off)
            self.assertNotIn("pip", self.overlay())
        self.post(path=self.rel, mode="full", pip=True)
        self.assertNotIn("pip", self.overlay())

    def test_full_size_is_kept_only_when_on(self):
        page = self.page()
        self.post(path=self.rel, mode="green", fullSize=True)
        self.save(page)
        self.assertIs(self.overlay()["fullSize"], True)
        for off in ({}, {"fullSize": False}):
            self.post(path=self.rel, mode="green", **off)
            self.assertNotIn("fullSize", self.overlay())

    def test_save_without_assembly_keeps_the_overlay(self):
        for empty in ("missing", None):
            page = self.page()
            self.post(path=self.rel, mode="full")
            page.pop("assembly", None)
            if empty is None:
                page["assembly"] = None
            self.save(page)
            self.assertEqual(self.overlay()["path"], self.rel)

    def test_old_tab_cannot_bring_back_a_removed_overlay(self):
        self.post(path=self.rel, mode="full")
        page = self.page()
        self.post(remove=True)
        self.save(page)
        self.assertIsNone(self.overlay())

    def test_old_tab_cannot_revert_changed_settings(self):
        self.post(path=self.rel, mode="full")
        page = self.page()
        self.post(path=self.rel, mode="green", tolerance=90)
        self.save(page)
        self.assertEqual((self.overlay()["mode"], self.overlay()["tolerance"]), ("green", 90))

    def test_library_keeps_an_overlay_in_use(self):
        self.post(path=self.rel, mode="green")
        self.assertIn(self.rel, self.store.used_media_paths())
        with self.assertRaisesRegex(ValueError, "still used"):
            self.store.delete_library_item(self.rel, kind="video")
        self.assertTrue((self.store.data_dir / self.rel).is_file())
        self.post(remove=True)
        self.store.delete_library_item(self.rel, kind="video")
        self.assertFalse((self.store.data_dir / self.rel).exists())


if __name__ == "__main__":
    unittest.main()
