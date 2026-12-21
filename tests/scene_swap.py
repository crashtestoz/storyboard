"""Swapping two scenes' places in the cut: clips, paths, lengths and what
needs rendering again.

Run:  python3 tests/scene_swap.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import scene_swap, song_sync  # noqa: E402
from server.app import build_server  # noqa: E402
from server.assemble import final_stale_reason  # noqa: E402
from server.store import Store, default_shot, render_fingerprint, stale_reason  # noqa: E402
from server.storyboard_chat import CHAT_SYSTEM_PROMPT, validate_actions  # noqa: E402


class SwapCase(unittest.TestCase):
    """Four rendered scenes: an intro, a trumpet cutaway (5 s clip, 4 s in the
    cut), a singing scene, and a drums cutaway (5 s clip, 3 s in the cut)."""

    SONG = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(workspace=self.root, data_dir=self.root)
        self.slug, board = self.store.create("Jazz Night")
        shots = []
        for title, frames, trim_out, extra in (
                ("Intro", 96, 0.0, {}),
                ("Trumpet", 120, 1.0, {}),
                ("Verse", 120, 0.0, {"dialogue": "A sung line", "dialogueSource": "native", "muteAudio": True}),
                ("Drums", 120, 2.0, {})):
            shots.append(dict(default_shot(board["defaults"]), title=title, frames=frames, trimOut=trim_out, **extra))
        board["shots"] = shots
        if self.SONG:
            (self.root / self.slug / "music").mkdir(parents=True)
            (self.root / self.slug / "music" / "song.mp3").write_bytes(b"song")
            board["soundtrack"] = {"enabled": True, "source": "upload", "lipSync": True}
            board["assembly"] = {"backgroundAudio": {"path": f"{self.slug}/music/song.mp3", "contentHash": "abc"}}
        for n, shot in enumerate(shots, 1):
            folder = self.root / self.slug / "shots" / f"{n:02d}"
            (folder / "frames").mkdir(parents=True)
            (folder / "clip.mp4").write_bytes(shot["title"].encode() * 400)
            named = f"Jazz Night - scene {n:02d} - clip.mp4"
            (folder / named).write_bytes(shot["title"].encode() * 400)
            (folder / "frames" / "frame-0001.png").write_bytes(shot["title"].encode())
            shot.update(status="done", outputs=[f"/media/{self.slug}/shots/{n:02d}/{named}?t=1"],
                        thumb=f"/media/{self.slug}/shots/{n:02d}/frames/frame-0001.png?t=1",
                        logUrl=f"/media/{self.slug}/shots/{n:02d}/run.log?t=1")
        board["finalVideo"] = {"settingsFingerprint": "whatever", "parts": []}
        # Saved once first: the store fills in the song's real content hash,
        # which is part of a singing scene's fingerprint.
        self.store.save(self.slug, board)
        board = self.store.load(self.slug)
        for shot in board["shots"]:
            shot["renderFingerprint"] = render_fingerprint(shot, board)
        self.store.save(self.slug, board)
        self.ids = [s["id"] for s in board["shots"]]
        self.assertEqual([stale_reason(s, self.board()) for s in self.board()["shots"]], ["", "", "", ""])

    def tearDown(self):
        self.tmp.cleanup()

    def board(self):
        return self.store.load(self.slug)

    def clip(self, n: int) -> bytes:
        return (self.root / self.slug / "shots" / f"{n:02d}" / "clip.mp4").read_bytes()

    def starts(self, board):
        return {s["title"]: round(song_sync.cut_start(s["id"], board), 3) for s in board["shots"]}


class OnASongBoard(SwapCase):
    def test_the_scenes_and_their_clips_change_places(self):
        done = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        board = done["board"]
        self.assertEqual([s["title"] for s in board["shots"]], ["Intro", "Drums", "Verse", "Trumpet"])
        self.assertEqual(self.clip(2), b"Drums" * 400)
        self.assertEqual(self.clip(4), b"Trumpet" * 400)
        folder = self.root / self.slug / "shots"
        self.assertTrue((folder / "02" / "Jazz Night - scene 02 - clip.mp4").is_file())
        self.assertFalse((folder / "02" / "Jazz Night - scene 04 - clip.mp4").exists())
        self.assertEqual((folder / "04" / "Jazz Night - scene 04 - clip.mp4").read_bytes(), b"Trumpet" * 400)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["01", "02", "03", "04"])   # nothing left behind

    def test_every_stored_path_follows_its_scene(self):
        board = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])["board"]
        drums, trumpet = board["shots"][1], board["shots"][3]
        self.assertEqual(drums["outputs"], [f"/media/{self.slug}/shots/02/Jazz Night - scene 02 - clip.mp4?t=1"])
        self.assertEqual(trumpet["thumb"], f"/media/{self.slug}/shots/04/frames/frame-0001.png?t=1")
        self.assertEqual(trumpet["logUrl"], f"/media/{self.slug}/shots/04/run.log?t=1")
        for shot in board["shots"]:
            for url in shot["outputs"] + [shot["thumb"]]:
                self.assertTrue((self.root / url[len("/media/"):].split("?")[0]).is_file(), url)

    def test_each_takes_the_length_of_its_new_place_so_nothing_else_moves(self):
        before = self.starts(self.board())
        board = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])["board"]
        after = self.starts(board)
        self.assertEqual(after["Intro"], before["Intro"])
        self.assertEqual(after["Verse"], before["Verse"])             # the singing scene stays on its words
        self.assertEqual(after["Drums"], before["Trumpet"])
        self.assertEqual(after["Trumpet"], before["Drums"])
        drums, trumpet = board["shots"][1], board["shots"][3]
        self.assertEqual((drums["trimIn"], drums["trimOut"]), (0.0, 1.0))      # 3 s -> the 4 s place
        self.assertEqual((trumpet["trimIn"], trumpet["trimOut"]), (0.0, 2.0))  # 4 s -> the 3 s place

    def test_the_trimmed_off_head_is_used_when_the_tail_is_not_enough(self):
        board = self.board()
        board["shots"][3].update(trimIn=1.5, trimOut=0.5)             # still 3 s, but 1.5 s into the clip
        self.store.save(self.slug, board)
        drums = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])["board"]["shots"][1]
        self.assertEqual((drums["trimIn"], drums["trimOut"]), (1.0, 0.0))

    def test_silent_cutaways_stay_current_and_the_final_cut_goes_out_of_date(self):
        done = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        board = done["board"]
        self.assertEqual(done["rerender"], [])
        self.assertEqual([stale_reason(s, board) for s in board["shots"]], ["", "", "", ""])
        (self.root / self.slug / "final.mp4").write_bytes(b"old cut")
        self.assertIn("changed", final_stale_reason(board, self.root / self.slug))
        self.assertIn("Swapped scenes 2 and 4", done["summary"])
        self.assertIn("cut from 4.00s to 3.00s", done["summary"])

    def test_a_scene_that_performs_to_the_song_needs_rendering_again(self):
        board = self.board()
        board["shots"][3].update(songInstrumental=True, muteAudio=True)      # the drums play to their stretch
        board["shots"][3]["renderFingerprint"] = render_fingerprint(board["shots"][3], board)
        self.store.save(self.slug, board)
        done = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        self.assertEqual(done["rerender"], [self.ids[3]])
        self.assertTrue(stale_reason(done["board"]["shots"][1], done["board"]))
        self.assertFalse(stale_reason(done["board"]["shots"][3], done["board"]))
        self.assertIn("needs rendering again", done["summary"])

    def test_a_clip_too_short_for_the_place_is_refused_and_nothing_moves(self):
        intro = self.ids[0]                                           # 4 s clip; the verse's place is 5 s
        with self.assertRaisesRegex(ValueError, r"4\.00s long, too short for the 5\.00s place scene 3 holds"):
            scene_swap.swap(self.store, self.slug, intro, self.ids[2])
        self.assertEqual([s["title"] for s in self.board()["shots"]], ["Intro", "Trumpet", "Verse", "Drums"])
        self.assertEqual(self.clip(1), b"Intro" * 400)

    def test_an_open_tab_has_to_reload_and_the_old_board_is_kept(self):
        before = self.board().get("externalEditRevision")
        board = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])["board"]
        self.assertTrue(board["externalEditRevision"])
        self.assertNotEqual(board["externalEditRevision"], before)
        backups = list((self.root / self.slug / "work" / "board-backups").glob("before-swap-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertIn('"Trumpet"', backups[0].read_text())

    def test_locked_and_chained_scenes_are_refused(self):
        board = self.board()
        board["shots"][1]["locked"] = True
        self.store.save(self.slug, board)
        with self.assertRaisesRegex(ValueError, "is locked"):
            scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        board["shots"][1]["locked"] = False
        board["shots"][3]["startRef"] = {"kind": "chain", "from": self.ids[2]}
        self.store.save(self.slug, board)
        with self.assertRaisesRegex(ValueError, "chained frame"):
            scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        with self.assertRaisesRegex(ValueError, "itself"):
            scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[1])
        with self.assertRaisesRegex(ValueError, "not on this storyboard"):
            scene_swap.swap(self.store, self.slug, self.ids[1], "nope")

    def test_the_folders_go_back_when_the_board_cannot_be_saved(self):
        with patch.object(Store, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        self.assertEqual(self.clip(2), b"Trumpet" * 400)
        self.assertEqual(self.clip(4), b"Drums" * 400)
        self.assertTrue((self.root / self.slug / "shots" / "02" / "Jazz Night - scene 02 - clip.mp4").is_file())
        self.assertEqual([s["title"] for s in self.board()["shots"]], ["Intro", "Trumpet", "Verse", "Drums"])

    def test_an_unrendered_scene_can_be_swapped_too(self):
        import shutil
        shutil.rmtree(self.root / self.slug / "shots" / "04")
        scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        self.assertFalse((self.root / self.slug / "shots" / "02").exists())
        self.assertEqual(self.clip(4), b"Trumpet" * 400)


class WithoutASoundtrack(SwapCase):
    SONG = False

    def test_the_scenes_keep_their_own_lengths(self):
        done = scene_swap.swap(self.store, self.slug, self.ids[1], self.ids[3])
        drums, trumpet = done["board"]["shots"][1], done["board"]["shots"][3]
        self.assertEqual((drums["trimOut"], trumpet["trimOut"]), (2.0, 1.0))
        self.assertIn("kept their own lengths", done["summary"])
        # and a short clip is no obstacle
        scene_swap.swap(self.store, self.slug, self.ids[0], self.ids[2])


class TheADsAction(SwapCase):
    def test_the_prompt_offers_it(self):
        self.assertIn('{"tool":"swap_shots","shotId":"existing id","withShotId":"existing id"}', CHAT_SYSTEM_PROMPT)
        self.assertIn("Never move a singing scene off its words", CHAT_SYSTEM_PROMPT)

    def test_a_swap_is_kept_and_a_refused_one_says_why(self):
        notes: list[str] = []
        actions = validate_actions([
            {"tool": "swap_shots", "shotId": self.ids[1], "withShotId": self.ids[3]},
            {"tool": "swap_shots", "shotId": self.ids[0], "withShotId": self.ids[2]},
            {"tool": "swap_shots", "shotId": self.ids[1], "withShotId": "nope"},
        ], self.board(), notes=notes)
        self.assertEqual(actions, [{"tool": "swap_shots", "shotId": self.ids[1], "withShotId": self.ids[3]}])
        self.assertIn("too short", notes[0])
        self.assertIn("not on this storyboard", notes[1])

    def test_swaps_in_one_proposal_are_checked_in_order(self):
        # Trumpet (5 s clip) goes to the 3 s place, then on to the verse's 5 s place: fine.
        # The intro's 4 s clip could not go there, but it is not asked to.
        actions = validate_actions([
            {"tool": "swap_shots", "shotId": self.ids[1], "withShotId": self.ids[3]},
            {"tool": "swap_shots", "shotId": self.ids[1], "withShotId": self.ids[2]},
        ], self.board())
        self.assertEqual(len(actions), 2)

    def test_a_swap_does_not_start_a_render_in_the_same_apply(self):
        from server.storyboard_chat import _separate_render_from_edits
        kept, removed = _separate_render_from_edits([
            {"tool": "swap_shots", "shotId": self.ids[1], "withShotId": self.ids[3]}, {"tool": "start_render"}])
        self.assertTrue(removed)
        self.assertEqual([a["tool"] for a in kept], ["swap_shots"])


class OverHTTP(SwapCase):
    """What the page's Apply button calls."""

    def setUp(self):
        super().setUp()
        self.orch = SimpleNamespace(busy=False, stills_busy=False)
        self.server = build_server("127.0.0.1", 0, SimpleNamespace(store=self.store, orch=self.orch, data_dir=self.root))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        super().tearDown()

    def post(self, a: str, b: str):
        req = Request(f"http://127.0.0.1:{self.server.server_port}/api/boards/{self.slug}/swap-shots",
                      data=json.dumps({"a": a, "b": b}).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            body = json.loads(error.read() or b"{}")
            error.close()
            return error.code, body

    def test_the_page_gets_the_new_board_a_summary_and_what_is_stale(self):
        status, body = self.post(self.ids[1], self.ids[3])
        self.assertEqual(status, 200)
        self.assertEqual([s["title"] for s in body["board"]["shots"]], ["Intro", "Drums", "Verse", "Trumpet"])
        self.assertIn("Swapped scenes 2 and 4, clips included", body["summary"])
        self.assertEqual(body["stale"]["shots"], {})
        self.assertTrue(body["stale"]["final"])
        self.assertEqual(self.clip(2), b"Drums" * 400)

    def test_a_refused_swap_is_a_400_with_the_reason(self):
        status, body = self.post(self.ids[0], self.ids[2])
        self.assertEqual(status, 400)
        self.assertIn("too short", json.dumps(body))
        self.assertEqual([s["title"] for s in self.board()["shots"]], ["Intro", "Trumpet", "Verse", "Drums"])

    def test_nothing_moves_while_a_render_is_running(self):
        self.orch.busy = True
        status, body = self.post(self.ids[1], self.ids[3])
        self.assertEqual(status, 409)
        self.assertIn("render", json.dumps(body))
        self.assertEqual(self.clip(2), b"Trumpet" * 400)


if __name__ == "__main__":
    unittest.main()
