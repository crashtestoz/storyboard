"""Putting new scenes mid-board: later clips, paths and numbers move along.

Run:  python3 tests/scene_insert.py
"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scene_swap as swap_tests  # noqa: E402
from server import scene_insert, song_sync  # noqa: E402
from server.app import build_server  # noqa: E402
from server.assemble import shot_clip  # noqa: E402
from server.store import Store, render_fingerprint, stale_reason  # noqa: E402
from server.storyboard_chat import CHAT_SYSTEM_PROMPT, validate_actions  # noqa: E402


# H3 makes clips of 17n + 5 frames, so the 48 frames asked for below come out
# as 56, and that is how far a new scene moves the ones after it.
NEW_SCENE = round(56 / 24, 4)


class InsertCase(swap_tests.SwapCase):
    """Intro, Trumpet, Verse (sings), Drums: all rendered and current."""

    def insert(self, *pairs):
        return scene_insert.insert(self.store, self.slug, [
            {"shot": {"title": t, "frames": 48}, "beforeShotId": b} for t, b in pairs])["board"]

    def titles(self, board=None):
        return [s["title"] for s in (board or self.board())["shots"]]

    def check_clips(self, board):
        """Every rendered scene's position holds its own clip, and every path exists."""
        for n, shot in enumerate(board["shots"], 1):
            folder = self.root / self.slug / "shots" / f"{n:02d}"
            if not shot["outputs"]:
                self.assertIsNone(shot_clip(folder, shot))
                continue
            self.assertEqual(self.clip(n), shot["title"].encode() * 400)
            self.assertIn(f"/shots/{n:02d}/Jazz Night - scene {n:02d} - clip.mp4", shot["outputs"][0])
            for url in shot["outputs"] + [shot["thumb"]]:
                self.assertTrue((self.root / url[len("/media/"):].split("?")[0]).is_file(), url)


class WithoutASong(InsertCase):
    SONG = False

    def test_it_goes_in_the_middle_and_every_clip_follows_its_scene(self):
        board = self.insert(("New", self.ids[2]))
        self.assertEqual(self.titles(board), ["Intro", "Trumpet", "New", "Verse", "Drums"])
        self.check_clips(board)
        new = board["shots"][2]
        self.assertEqual((new["outputs"], new["status"], new["renderFingerprint"]), ([], "draft", None))
        self.assertEqual([stale_reason(s, board) for i, s in enumerate(board["shots"]) if i != 2], [""] * 4)

    def test_several_keep_their_order_and_can_go_to_different_places(self):
        board = self.insert(("A", self.ids[1]), ("B", self.ids[1]), ("C", self.ids[3]), ("Open", self.ids[0]))
        self.assertEqual(self.titles(board), ["Open", "Intro", "A", "B", "Trumpet", "Verse", "C", "Drums"])
        self.check_clips(board)

    def test_locked_scenes_move_up_unchanged(self):
        board = self.board()
        board["shots"][3]["locked"] = True
        self.store.save(self.slug, board)
        board = self.insert(("New", self.ids[1]))
        self.assertTrue(board["shots"][4]["locked"])
        self.assertFalse(board["shots"][1].get("locked"))
        self.check_clips(board)

    def test_a_chained_scene_stays_current_and_its_label_is_renumbered(self):
        board = self.board()
        shot = board["shots"][3]
        shot["startRef"] = {"kind": "chain", "from": self.ids[2], "label": "last frame of shot 3",
                            "resolved": f"{self.slug}/shots/03/frames/frame-0001.png"}
        shot["renderFingerprint"] = render_fingerprint(shot, board)
        self.store.save(self.slug, board)
        board = self.insert(("New", self.ids[1]))
        ref = board["shots"][4]["startRef"]
        self.assertEqual(ref["resolved"], f"{self.slug}/shots/04/frames/frame-0001.png")
        self.assertEqual(ref["label"], "last frame of shot 4")
        self.assertEqual(stale_reason(board["shots"][4], board), "")

    def test_a_scene_already_out_of_date_is_not_made_to_look_current(self):
        board = self.board()
        board["shots"][3]["prompt"] = "something else now"
        self.store.save(self.slug, board)
        board = self.insert(("New", self.ids[1]))
        self.assertTrue(stale_reason(board["shots"][4], board))

    def test_a_folder_left_by_a_deleted_scene_is_kept_aside(self):
        board = self.board()
        board["shots"].pop()                                          # the page's Delete leaves shots/04
        self.store.save(self.slug, board)
        board = self.insert(("New", self.ids[1]))
        self.assertEqual(self.titles(board), ["Intro", "New", "Trumpet", "Verse"])
        self.check_clips(board)
        aside = list((self.root / self.slug / "work" / "unused-scene-folders").iterdir())
        self.assertEqual([(p / "clip.mp4").read_bytes() for p in aside], [b"Drums" * 400])

    def test_everything_goes_back_when_the_board_cannot_be_saved(self):
        with patch.object(Store, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.insert(("New", self.ids[1]))
        self.assertEqual(self.titles(), ["Intro", "Trumpet", "Verse", "Drums"])
        self.check_clips(self.board())

    def test_an_unknown_place_is_refused_and_nothing_moves(self):
        with self.assertRaisesRegex(ValueError, "not on this storyboard"):
            self.insert(("New", self.ids[1]), ("Lost", "nope"))
        self.check_clips(self.board())

    def test_the_old_board_is_kept_and_an_open_tab_has_to_reload(self):
        board = self.insert(("New", self.ids[1]))
        self.assertTrue(board["externalEditRevision"])
        self.assertEqual(len(list((self.root / self.slug / "work" / "board-backups").glob("before-insert-*.json"))), 1)


class OnASongBoard(InsertCase):
    def test_a_singing_scene_that_slides_needs_rendering_again_until_room_is_made(self):
        board = self.insert(("New", self.ids[2]))                     # 2.33 s before the verse
        self.check_clips(board)
        self.assertEqual([bool(stale_reason(s, board)) for s in board["shots"]], [False, False, False, True, False])
        board["shots"][1]["trimOut"] += NEW_SCENE                     # the trumpet gives it up
        board = self.store.save(self.slug, board)
        self.assertEqual([bool(stale_reason(s, board)) for s in board["shots"]], [False] * 5)


class TheADsAction(InsertCase):
    def check(self, *raw):
        notes: list[str] = []
        return validate_actions(list(raw), self.board(), notes=notes), notes

    def add(self, title="New", **place):
        return {"tool": "add_shot", "shot": {"title": title, "frames": 48, "dialogueSource": "native",
                                              "prompt": "Static wide shot: the empty stage holds still under one lamp."}, **place}

    def test_the_prompt_offers_it(self):
        self.assertIn('"afterShotId":"existing id (optional)"', CHAT_SYSTEM_PROMPT)

    def test_after_and_before_name_the_same_place(self):
        (a, b, inner), _ = self.check(
            self.add(afterShotId=self.ids[1]), self.add(beforeShotId=self.ids[2]),
            {"tool": "add_shot", "shot": {"title": "Inside", "afterShotId": self.ids[1]}})
        self.assertEqual([x["beforeShotId"] for x in (a, b, inner)], [self.ids[2]] * 3)
        self.assertNotIn("afterShotId", inner["shot"])

    def test_no_place_or_after_the_last_scene_is_the_end(self):
        actions, notes = self.check(self.add(), self.add(afterShotId=self.ids[3]))
        self.assertEqual([a.get("beforeShotId") for a in actions], [None, None])
        self.assertEqual(notes, [])

    def test_an_unknown_place_is_left_out_and_said(self):
        actions, notes = self.check(self.add(afterShotId="nope"))
        self.assertEqual(actions, [])
        self.assertIn("not on this board", notes[0])

    def test_cut_end_is_measured_from_the_place_not_the_end_of_the_cut(self):
        # The verse starts at frame 107 + 100 = 207 (8.625 s) as H3 renders the two before it.
        (one, two), notes = self.check(
            {"tool": "add_shot", "shot": {"title": "A", "cutEnd": 11}, "afterShotId": self.ids[1]},
            {"tool": "add_shot", "shot": {"title": "B", "cutEnd": 13}, "afterShotId": self.ids[1]})
        board = self.board()
        self.assertEqual(sum(song_sync.kept_frames(s, board) for s in board["shots"][:2]), 207)
        kept = [song_sync.kept_frames(a["shot"], board) for a in (one, two)]
        self.assertEqual([207 + kept[0], 207 + sum(kept)], [11 * 24, 13 * 24])

    def test_the_user_is_told_when_singing_slides_and_not_when_room_is_made(self):
        _, notes = self.check(self.add(afterShotId=self.ids[1]))
        self.assertIn("from scene 3 on, the scenes will start 2.33s later", notes[0])
        self.assertIn("1 of them perform to the song (3, by current number)", notes[0])
        _, notes = self.check({"tool": "update_shot", "shotId": self.ids[1], "fields": {"trimOut": 1 + NEW_SCENE}},
                              self.add(afterShotId=self.ids[1]))
        self.assertEqual(notes, [])

    def test_a_chain_can_only_come_from_a_scene_before_the_place(self):
        raw = self.add(afterShotId=self.ids[1])
        raw["shot"]["chainFrom"] = self.ids[3]
        (action,), notes = self.check(raw)
        self.assertNotIn("startRef", action["shot"])
        self.assertIn("earlier scene", notes[0])


class OverHTTP(InsertCase):
    SONG = False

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

    def post(self, shots):
        req = Request(f"http://127.0.0.1:{self.server.server_port}/api/boards/{self.slug}/insert-shots",
                      data=json.dumps({"shots": shots}).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            body = json.loads(error.read() or b"{}")
            error.close()
            return error.code, body

    def test_the_page_gets_the_new_board(self):
        status, body = self.post([{"shot": {"id": "sabc", "title": "New"}, "beforeShotId": self.ids[1]}])
        self.assertEqual(status, 200)
        self.assertEqual(self.titles(body["board"]), ["Intro", "New", "Trumpet", "Verse", "Drums"])
        self.assertEqual(body["board"]["shots"][1]["id"], "sabc")
        self.assertIn("Inserted scene 2 “New”", body["summary"])
        self.check_clips(body["board"])

    def test_nothing_moves_while_a_render_is_running(self):
        self.orch.busy = True
        self.assertEqual(self.post([{"shot": {"title": "New"}, "beforeShotId": self.ids[1]}])[0], 409)
        self.check_clips(self.board())


# The base case has no tests of its own to repeat here.
del InsertCase

if __name__ == "__main__":
    unittest.main()
