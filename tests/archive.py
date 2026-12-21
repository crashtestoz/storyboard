"""Archiving a project (kept vs dropped, checked copies, nothing deleted
before the archive is whole) and restoring it (server/archive.py).

Run:  python3 tests/archive.py
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import archive  # noqa: E402
from server.app import Context, build_server  # noqa: E402
from server.store import Store  # noqa: E402


def write(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class Project(unittest.TestCase):
    """A project with one of everything: renders, inputs, notes, media."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.data = root / "projects"
        self.store = root / "archive"
        self.p = self.data / "song"
        p = self.p
        for rel in ("refs/gwen.png", "refs/voice.wav", "music/song.mp3", "youtube/captions.srt",
                    "character-images/a.png", "song.md", "preset.json", "soundtrack.wav", "cover.png",
                    "shots/02/dialogue.wav", "shots/03/stills/start.png",
                    "work/make.py", "work/notes.md", "work/timing/words.json",
                    "score/theme.pdf"):
            write(p / rel, rel.encode())
        for rel in ("shots/01/clip.mp4", "shots/01/Song - scene 01 - clip.mp4", "shots/01/frames/frame-0000.png",
                    "shots/01/clip-seedvr2-1080.mp4", "shots/01/run.log", "shots/01/song-segment.wav",
                    "shots/02/clip.mp4", "shots/03/clip.mp4", "seed-takes/s1/take.mp4", "refine-runs/r/a.png",
                    "work/preview.mp4", "work/vocals.wav", "work/crop.npy", "final-2K-seedvr2.mp4",
                    "final.assembling.mp4", "shots/.DS_Store", "x/test.mp4"):
            write(p / rel, b"render " * 100)
        write(p / "final.mp4", b"the final cut" * 50)
        os.link(p / "final.mp4", p / "final-1080p-seedvr2.mp4")     # as upscale.keep_version does
        self.board = {"name": "Song", "shots": [
            {"id": "a", "status": "done", "outputs": ["/media/song/shots/01/Song - scene 01 - clip.mp4"],
             "thumb": "/media/song/shots/01/frames/frame-0000.png?t=1", "locked": True,
             "renderFingerprint": "f1", "upscaled": {"file": "clip-seedvr2-1080.mp4"}},
            {"id": "b", "status": "done", "outputs": ["/media/song/shots/02/clip.mp4"],
             "dialogueAudioUrl": "/media/song/shots/02/dialogue.wav", "renderFingerprint": "f2"},
            {"id": "c", "status": "done", "outputs": ["/media/song/shots/03/clip.mp4"],
             "startRef": {"kind": "upload", "path": "song/shots/03/stills/start.png"}},
            {"id": "d", "status": "draft", "outputs": []},
        ], "finalVersions": ["song/final-2K-seedvr2.mp4"]}
        (p / "storyboard.json").write_text(json.dumps(self.board))

    def tearDown(self):
        self.tmp.cleanup()

    def kept(self) -> set[str]:
        return {k["path"] for k in archive.plan(self.p)["keep"]}


class WhatIsKept(Project):
    def test_inputs_sound_notes_and_the_final_cut(self):
        self.assertEqual(self.kept(), {
            "storyboard.json", "final.mp4", "refs/gwen.png", "refs/voice.wav", "music/song.mp3",
            "youtube/captions.srt", "character-images/a.png", "score/theme.pdf", "song.md",
            "preset.json", "soundtrack.wav", "cover.png", "shots/02/dialogue.wav",
            "shots/03/stills/start.png", "work/make.py", "work/notes.md", "work/timing/words.json"})

    def test_renders_takes_logs_and_other_cuts_go(self):
        dropped = {d["path"] for d in archive.plan(self.p)["drop"]}
        for rel in ("shots/01/clip.mp4", "shots/01/frames/frame-0000.png", "shots/01/run.log",
                    "shots/01/song-segment.wav", "shots/01/clip-seedvr2-1080.mp4", "seed-takes/s1/take.mp4",
                    "refine-runs/r/a.png", "work/preview.mp4", "work/vocals.wav", "work/crop.npy",
                    "final-2K-seedvr2.mp4", "final-1080p-seedvr2.mp4", "final.assembling.mp4",
                    "shots/.DS_Store", "x/test.mp4"):
            self.assertIn(rel, dropped)

    def test_a_hard_link_to_a_kept_file_frees_nothing(self):
        p = archive.plan(self.p)
        dropped = sum(d["bytes"] for d in p["drop"])
        link = (self.p / "final-1080p-seedvr2.mp4").stat().st_size
        self.assertEqual(p["freedBytes"], dropped - link)


class RenderedScenes(Project):
    """Scene 1 really rendered and upscaled; scene 2 chains from it."""

    def setUp(self):
        super().setUp()
        from server import upscale
        self.upscale = upscale
        self.s = {"method": "seedvr2", "short": 1080}
        shot = self.p / "shots" / "01"
        self.clip = write(shot / "clip.mp4", b"a real clip " * 200)
        write(shot / "Song - scene 01 - clip.mp4", b"a real clip " * 200)
        for i in range(6):
            write(shot / "frames" / f"frame-{i:04d}.png", f"frame {i}".encode())
        write(upscale.upscaled_path(self.clip, self.s), b"upscaled " * 300)
        upscale.upscaled_path(self.clip, self.s).with_suffix(".json").write_text(
            json.dumps(upscale._stamp(self.clip, self.s)))
        write(shot / "clip-seedvr2-1080-raw50.mp4", b"mix " * 300)
        write(shot / "clip-seedvr2-1080-raw50.json", b"{}")
        self.board["shots"][0].update({"frames": 6, "trimOut": 0})
        self.board["shots"][1]["startRef"] = {"kind": "chain", "from": "a"}
        (self.p / "storyboard.json").write_text(json.dumps(self.board))

    def test_its_clip_upscale_preview_and_chain_frame_are_kept(self):
        kept = self.kept()
        for rel in ("shots/01/clip.mp4", "shots/01/clip-seedvr2-1080.mp4", "shots/01/clip-seedvr2-1080.json",
                    "shots/01/run.log", "shots/01/frames/frame-0000.png",    # the preview
                    "shots/01/frames/frame-0005.png"):                       # what scene 2 starts from
            self.assertIn(rel, kept)
        for rel in ("shots/01/Song - scene 01 - clip.mp4", "shots/01/clip-seedvr2-1080-raw50.mp4",
                    "shots/01/frames/frame-0003.png", "shots/01/song-segment.wav",
                    "shots/02/clip.mp4"):                                    # too small to be a clip
            self.assertNotIn(rel, kept)

    def test_it_comes_back_rendered_with_its_upscale_still_current(self):
        archive.archive(self.p, self.store)
        result = archive.restore(self.store, "song", self.data)
        self.assertEqual((result["reset"], result["unlocked"]), ([2, 3], []))
        one = json.loads((self.p / "storyboard.json").read_text())["shots"][0]
        self.assertEqual((one["status"], one["locked"]), ("done", True))
        self.assertEqual(one["outputs"], ["/media/song/shots/01/clip.mp4"])  # the named copy was dropped
        self.assertEqual(one["upscaled"], {"file": "clip-seedvr2-1080.mp4"})
        self.assertEqual(self.upscale.current(self.clip, self.s),
                         self.upscale.upscaled_path(self.clip, self.s))   # no new upscale needed


class Archiving(Project):
    def test_kept_files_move_checked_and_the_project_folder_goes(self):
        result = archive.archive(self.p, self.store)
        self.assertFalse(self.p.exists())
        dest = Path(result["archive"])
        self.assertEqual(dest, self.store / "song")
        self.assertEqual((dest / "final.mp4").read_bytes(), b"the final cut" * 50)
        self.assertFalse((dest / "shots" / "01").exists())
        manifest = json.loads((dest / archive.MANIFEST).read_text())
        self.assertEqual({k["path"] for k in manifest["kept"]} | {archive.MANIFEST},
                         {str(f.relative_to(dest)) for f in dest.rglob("*") if f.is_file()})
        self.assertTrue(all(len(k["sha256"]) == 64 for k in manifest["kept"]))
        self.assertIn("shots/01/clip.mp4", {d["path"] for d in manifest["dropped"]})
        self.assertEqual(archive.list_archived(self.store)[0]["name"], "Song")

    def test_a_failed_copy_deletes_nothing(self):
        real, calls = archive._copy_checked, []

        def flaky(src, dst, moved=None):
            calls.append(src)
            if len(calls) == 5:
                raise archive.ArchiveError("the copy of x does not match the original")
            return real(src, dst, moved)

        with mock.patch.object(archive, "_copy_checked", flaky):
            with self.assertRaises(archive.ArchiveError):
                archive.archive(self.p, self.store)
        self.assertTrue((self.p / "shots" / "01" / "clip.mp4").is_file())
        self.assertEqual([f.name for f in self.store.iterdir()], [])

    def test_a_second_archive_of_the_same_name_gets_its_own_folder(self):
        archive.archive(self.p, self.store)
        self.setUp_again()
        result = archive.archive(self.p, self.store)
        self.assertNotEqual(result["name"], "song")
        self.assertEqual(len(archive.list_archived(self.store)), 2)

    def setUp_again(self):
        write(self.p / "storyboard.json", json.dumps(self.board).encode())
        write(self.p / "final.mp4", b"again")

    def test_the_archive_folder_must_be_outside_the_projects_folder(self):
        for bad in (self.data, self.data / "archive", self.data.parent):
            with self.assertRaises(archive.ArchiveError):
                archive.check_folder(bad, self.data)
        with self.assertRaises(archive.ArchiveError):
            archive.check_folder(Path("relative/archive"), self.data)
        self.assertEqual(archive.check_folder(self.store, self.data), self.store)


class SharingSummary(Project):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_full_cut_survives_stale_autosave_archive_move_and_restore(self):
        from server.app import _keep_server_render_state
        from server.orchestrator import Orchestrator
        from server.store import default_shot
        store = Store(self.data)
        slug, board = store.create("Demo")
        project = store.project_dir(slug)
        board["defaults"]["resolution"] = "320x176"
        shot = default_shot(board["defaults"])
        shot.update(status="done", runtimeSeconds=123, renderedAs="final",
                    renderedWith=dict(model="ref2va", engine="h3c", steps=30, width=320, height=176))
        board["shots"] = [shot]
        store.save(slug, board)
        clip = project / "shots/01/clip.mp4"
        clip.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x176:r=24",
                        "-t", "1", "-c:v", "libx264", str(clip)], check=True)
        with mock.patch("server.hardware.describe_hardware", return_value={"chip": "Original Mac"}):
            Orchestrator(None, store, self.data)._assemble(slug)
        current = store.load(slug)
        summary = current["finalVideo"]["sharingSummary"]
        for expected in ("Original Mac", "Ref2VA", "h3.c", "320×176", "Clips: 1", "Frames: 24",
                         "Diffusion steps per clip: 30", "Total render time: 2m 03s"):
            self.assertIn(expected, summary)
        _keep_server_render_state(board, current)
        board["defaults"]["resolution"] = "640x352"
        store.save(slug, board)
        archive.archive(project, self.store)
        moved = self.store.with_name("moved")
        self.store.rename(moved)
        archived = json.loads((moved / slug / "storyboard.json").read_text())
        self.assertEqual(archived["finalVideo"]["sharingSummary"], summary)
        archive.restore(moved, slug, self.data)
        self.assertEqual(store.load(slug)["finalVideo"]["sharingSummary"], summary)
        self.assertTrue((project / "final.mp4").is_file())

    def test_legacy_partial_cut_uses_only_included_scenes_before_reset(self):
        self.board["shots"][0]["runtimeSeconds"] = 100
        self.board["shots"][1]["runtimeSeconds"] = 8
        self.board["finalVideo"] = {"seconds": 1, "parts": [{"shot": "02 Second"}]}
        (self.p / "storyboard.json").write_text(json.dumps(self.board))
        archive.archive(self.p, self.store)
        archive.restore(self.store, "song", self.data)
        board = json.loads((self.p / "storyboard.json").read_text())
        self.assertIsNone(board["shots"][1]["runtimeSeconds"])
        summary = board["finalVideo"]["sharingSummary"]
        self.assertIn("Total render time: 8s", summary)
        self.assertIn("Hardware: unknown", summary)
        self.assertIn("Reconstructed", summary)


class Restoring(Project):
    def test_it_comes_back_with_dropped_scenes_ready_to_render(self):
        archive.archive(self.p, self.store)
        result = archive.restore(self.store, "song", self.data)
        self.assertEqual(result["slug"], "song")
        self.assertEqual(result["reset"], [1, 2, 3])          # scene 4 had never rendered
        self.assertEqual(result["unlocked"], [1])
        self.assertFalse((self.store / "song").exists())
        board = json.loads((self.p / "storyboard.json").read_text())
        one, two, three, four = board["shots"]
        self.assertEqual((one["status"], one["outputs"], one["thumb"], one["locked"]), ("draft", [], None, False))
        self.assertNotIn("upscaled", one)
        self.assertIsNone(two["renderFingerprint"])
        self.assertEqual(two["dialogueAudioUrl"], "/media/song/shots/02/dialogue.wav")
        self.assertTrue((self.p / "shots" / "02" / "dialogue.wav").is_file())
        self.assertEqual(three["startRef"]["path"], "song/shots/03/stills/start.png")
        self.assertTrue((self.p / "shots" / "03" / "stills" / "start.png").is_file())
        self.assertEqual(four["status"], "draft")
        self.assertTrue(board["externalEditRevision"])
        self.assertTrue(list((self.p / "work").glob("archive-manifest-*.json")))
        self.assertEqual((self.p / "final.mp4").read_bytes(), b"the final cut" * 50)

    def test_it_never_writes_over_a_project_of_the_same_name(self):
        archive.archive(self.p, self.store)
        write(self.p / "storyboard.json", b"{}")
        with self.assertRaises(archive.ArchiveError):
            archive.restore(self.store, "song", self.data)
        self.assertEqual((self.p / "storyboard.json").read_bytes(), b"{}")
        self.assertTrue((self.store / "song" / archive.MANIFEST).is_file())

    def test_a_changed_archive_is_refused_and_left_as_it_is(self):
        archive.archive(self.p, self.store)
        write(self.store / "song" / "refs" / "gwen.png", b"changed")
        with self.assertRaises(archive.ArchiveError):
            archive.restore(self.store, "song", self.data)
        self.assertFalse(self.p.exists())
        self.assertTrue((self.store / "song" / "refs" / "gwen.png").is_file())

    def test_only_archive_folders_by_name(self):
        for bad in ("", "../projects", ".song.partial", "nothing"):
            with self.assertRaises(archive.ArchiveError):
                archive.restore(self.store, bad, self.data)


class OverHTTP(Project):
    """What the Settings controls call."""

    def setUp(self):
        super().setUp()
        self.ui = Path(self.tmp.name) / "ui"
        self.ui.mkdir()
        self.batch = False
        self.orch = SimpleNamespace(busy=False, stills_busy=False,
                                    status=lambda: {"projectBatch": {"active": self.batch}})
        ctx = SimpleNamespace(store=Store(workspace=self.data, data_dir=self.data), orch=self.orch,
                              data_dir=self.data, ui_root=self.ui)
        ctx.archive_dir = lambda: Context.archive_dir(ctx)
        self.server = build_server("127.0.0.1", 0, ctx)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        super().tearDown()

    def call(self, method: str, path: str, body: dict | None = None):
        req = Request(f"http://127.0.0.1:{self.server.server_port}{path}", method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req) as response:
                text = response.read()
                if "ndjson" not in response.headers.get("Content-Type", ""):
                    return response.status, json.loads(text)
                events = [json.loads(line) for line in text.splitlines() if line.strip()]
                last = events[-1]
                if last["type"] == "error":
                    return 500, {"error": last["error"]}
                self.events = [e for e in events if e["type"] == "progress"]
                return response.status, last["result"]
        except HTTPError as error:
            out = json.loads(error.read() or b"{}")
            error.close()
            return error.code, out

    def test_macos_blocking_the_folder_is_explained(self):
        self.call("POST", "/api/server-settings", {"archiveDir": str(self.store)})
        refused = PermissionError(errno.EPERM, "Operation not permitted", str(self.store))
        with mock.patch.object(archive, "list_archived", side_effect=refused), \
                mock.patch.object(archive.sys, "platform", "darwin"):
            status, body = self.call("GET", "/api/archive")
        self.assertEqual(status, 403)
        self.assertTrue(body["macosBlocked"])
        self.assertIn("Full Disk Access", body["error"])
        self.assertIn(archive.access_app()["name"], body["error"])
        denied = PermissionError(errno.EACCES, "Permission denied", str(self.store))
        with mock.patch.object(archive, "list_archived", side_effect=denied):
            status, body = self.call("GET", "/api/archive")
        self.assertNotIn("macosBlocked", body)            # a plain permission problem

    def test_the_app_that_needs_access_is_the_one_that_started_storyboard(self):
        with mock.patch.dict(os.environ, {"__CFBundleIdentifier": "com.apple.Terminal"}):
            self.assertEqual(archive.access_app(), {"name": "Terminal", "terminal": True,
                                                    "path": "/System/Applications/Utilities/Terminal.app"})
        with mock.patch.dict(os.environ, {}, clear=True):          # a login item: Python itself
            app = archive.access_app()
        self.assertEqual((app["name"], app["terminal"]), ("Python", False))

    def test_open_the_macos_setting_from_this_mac(self):
        app = {"name": "Terminal", "path": "/x/Terminal.app", "terminal": True}
        with mock.patch.object(archive, "open_access_settings", return_value=app) as opened:
            status, body = self.call("POST", "/api/archive/allow-access", {})
        self.assertEqual((status, body["app"]), (200, app))
        opened.assert_called_once()

    def test_choose_a_folder_plan_archive_and_restore(self):
        status, body = self.call("POST", "/api/archive/plan", {"slug": "song"})
        self.assertEqual(status, 400)
        self.assertIn("archive folder", json.dumps(body))
        status, body = self.call("POST", "/api/server-settings", {"archiveDir": str(self.data / "old")})
        self.assertEqual(status, 409)                       # inside the projects folder
        status, body = self.call("POST", "/api/server-settings", {"archiveDir": str(self.store)})
        self.assertEqual((status, body["archiveDir"]), (200, str(self.store)))
        status, plan = self.call("POST", "/api/archive/plan", {"slug": "song"})
        self.assertEqual(status, 200)
        self.assertEqual(plan["keptFiles"], 17)
        self.assertGreater(plan["freedBytes"], 0)
        status, body = self.call("POST", "/api/archive/project", {"slug": "song", "confirmName": "song"})
        self.assertEqual(status, 400)                       # the board's name is "Song"
        self.assertTrue(self.p.exists())
        self.batch = True
        status, body = self.call("POST", "/api/archive/project", {"slug": "song", "confirmName": "Song"})
        self.assertEqual(status, 409)
        self.batch = False
        status, body = self.call("POST", "/api/archive/project", {"slug": "song", "confirmName": "Song"})
        self.assertEqual(status, 200, body)
        self.assertFalse(self.p.exists())
        copying = [e for e in self.events if e["stage"] == "copying"]
        self.assertEqual(copying[0]["file"], 1)                        # shown as soon as it starts
        self.assertEqual((copying[-1]["file"], copying[-1]["files"]), (17, 17))
        self.assertEqual(copying[-1]["bytes"], copying[-1]["totalBytes"])  # ends at 100%
        self.assertEqual(self.events[-1]["stage"], "removing")
        status, listing = self.call("GET", "/api/archive")
        self.assertEqual([e["folder"] for e in listing["projects"]], ["song"])
        status, body = self.call("POST", "/api/archive/restore", {"folder": "song"})
        self.assertEqual((status, body["slug"]), (200, "song"))
        self.assertEqual(self.events[-1]["bytes"], self.events[-1]["totalBytes"])
        self.assertTrue((self.p / "storyboard.json").is_file())
        self.assertEqual(self.call("GET", "/api/archive")[1]["projects"], [])


if __name__ == "__main__":
    unittest.main()
