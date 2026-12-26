#!/usr/bin/env python3
"""The prompt layout MiniMax H3 was trained on (server/backends/h3_prompt.py).

Checks what each board field turns into: cast portraits become subjects, a
voice clip is bound to its speaker, the line sits inside ``<d>``, a Start
frame makes the task a keyframe completion, and nothing is phrased as an
order to the model.

Run:  python3 tests/h3_prompt.py
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.backends import h3_prompt, vpipe_backend               # noqa: E402
from server.backends.vpipe_backend import _resolved_prompt         # noqa: E402

SECTIONS = ["subject_definitions:", "summary:", "retention_analysis:",
            "detailed_description:", "overall_soundscape:", "non_diegetic_music:"]


def board(**shot):
    cast = [
        {"id": "c1", "name": "Elias", "image": {"path": "b/cast/elias.png"},
         "description": "Elias Vance, a lean man in his forties in an olive jacket.",
         "voice": {"path": "b/cast/elias.wav"}, "voiceDescription": "Low, dry baritone."},
        {"id": "c2", "name": "Anna", "image": {"path": "b/cast/anna.png"},
         "description": "Anna Reid, a woman in a charcoal suit."},
        {"id": "c3", "name": "Spectral Elias",
         "description": "Elias Vance as a translucent cyan apparition."},
    ]
    base = {"id": "s1", "frames": 124, "characterIds": ["c1", "c2"],
            "prompt": "Elias turns to Anna.", "dialogueSource": "native"}
    base.update(shot)
    return {"renderStyle": "Photorealistic, anamorphic.", "sceneDescription": "A thriller.",
            "characters": cast, "shots": [base],
            "soundtrack": {"enabled": True, "noMusicInShots": True}}, base


def ir(b, s):
    return _resolved_prompt(s, b, model="ref2va", fmt="h3-ir")


class Layout(unittest.TestCase):
    def test_six_sections_in_order(self):
        text = ir(*board())
        at = [text.index(h) for h in SECTIONS]
        self.assertEqual(at, sorted(at))
        for header in SECTIONS:
            self.assertRegex(text, rf"(?m)^{header}$")

    def test_cast_portraits_are_subjects_not_frames(self):
        text = ir(*board())
        self.assertIn("<Subject 1> is Elias, the character shown in <Picture 1>", text)
        self.assertIn("<Subject 2> is Anna, the character shown in <Picture 2>", text)
        self.assertNotRegex(text, r"(?m)^<Picture \d> is")
        self.assertIn("[reference generation]", text)
        self.assertIn("[Shot 1] <Subject 1> turns to <Subject 2>.", text)

    def test_no_orders_to_the_model(self):
        text = ir(*board(dialogue="Run."))
        for phrase in ("Dialogue priority", "do not", "Do not", "must", "use for"):
            self.assertNotIn(phrase, text)

    def test_legacy_stays_available(self):
        b, s = board()
        self.assertNotIn("subject_definitions:", _resolved_prompt(s, b, model="ref2va", fmt="legacy"))

    def test_other_models_and_recreation_keep_the_old_assembly(self):
        b, s = board()
        self.assertNotIn("subject_definitions:", _resolved_prompt(s, b, model="fl2va", fmt="h3-ir"))
        self.assertFalse(h3_prompt.applies({"referenceVideos": [{"path": "v.mp4"}]}, True, "ref2va", "h3-ir"))
        self.assertFalse(h3_prompt.applies({}, False, "ref2va", "h3-ir"))


class SoundAccents(unittest.TestCase):
    def test_timed_accents_follow_the_shot_timeline(self):
        for cast in ([], ["c1"]):
            with self.subTest(cast=cast):
                b, s = board(
                    characterIds=cast, trimIn=1,
                    soundNote="Low electrical hum.\n[00:03] a distant siren fades.\n"
                              "[00:00.0] a pipe rattles.\n[00:02.4] a motor starts.\n"
                              "[00:05.167] Air escapes.",
                )
                b["soundscape"] = "Light rain outside."
                description, soundscape = ir(b, s).split("overall_soundscape:", 1)
                events = [
                    "At about 00:00.000, a pipe rattles.",
                    "At about 00:02.400, a motor starts.",
                    "At about 00:03.000, a distant siren fades.",
                ]
                self.assertEqual([description.index(e) for e in events],
                                 sorted(description.index(e) for e in events))
                self.assertIn("Light rain outside. Low electrical hum. Air escapes.", soundscape)
                self.assertNotIn("At about", soundscape)
                self.assertNotIn("05.167", description + soundscape)


class Speech(unittest.TestCase):
    def test_voice_clip_is_bound_to_the_speaker(self):
        text = ir(*board(dialogue="Who the\nhell are you?", dialogueStyle="A frightened whisper."))
        self.assertIn("<Audio 1> is the voice-timbre reference for <Subject 1> (S1).", text)
        self.assertIn("<Audio 1>: reference - ", text)
        self.assertIn("audio reference]", text)
        self.assertIn("At about 00:00.889, <Subject 1> (S1) says: <d>[English] Who the hell are you?</d>", text)
        self.assertIn("A frightened whisper.", text)
        self.assertIn("<Subject 2> never speaks", text)
        self.assertNotIn("(S2)", text)

    def test_no_clip_means_no_audio_label(self):
        text = ir(*board(dialogue="Stop.", speakerId="c2"))
        self.assertNotIn("<Audio 1>", text)
        self.assertIn("<Subject 2> (S1) says: <d>[English] Stop.</d>", text)

    def test_speaker_off_screen_is_a_voiceover(self):
        text = ir(*board(dialogue="Stop.", characterIds=["c2"], speakerId="c1"))
        self.assertIn("Elias (S1) says in an off-screen voiceover: <d>[English] Stop.</d>", text)
        self.assertIn("<Subject 1> keeps lips completely closed.", text)

    def test_silent_shot(self):
        text = ir(*board())
        self.assertIn("Nobody speaks in this shot: <Subject 1> and <Subject 2> keep lips closed", text)
        self.assertNotIn("<d>", text)
        self.assertRegex(text, r"non_diegetic_music:\nN/A$")

    def test_line_for_a_later_dub_is_not_spoken(self):
        text = ir(*board(dialogue="Stop.", dialogueSource="recording"))
        self.assertNotIn("<d>", text)
        self.assertIn('silently mouths the words "Stop."', text)


class References(unittest.TestCase):
    def test_start_frame_is_a_keyframe(self):
        text = ir(*board(startRef={"kind": "chain", "from": "s0", "resolved": "b/shots/00/f.png"}))
        self.assertIn("[keyframe completion + reference generation]", text)
        self.assertIn("<Picture 1> is the first frame of [Shot 1], the final frame of the preceding shot.", text)
        self.assertIn("<Picture 1> ([Shot 1] first frame): fully_preserved", text)
        self.assertIn("[Shot 1] The shot begins from <Picture 1>", text)
        self.assertIn("<Subject 1> is Elias, the character shown in <Picture 2>", text)

    def test_shot_can_end_on_the_picture_it_starts_from(self):
        for tag in ({}, {"tag": "desk"}):
            b, s = board(startRef={"path": "refs/a.png", **tag}, endRef={"path": "refs/a.png", **tag})
            text = ir(b, s)
            self.assertIn("<Picture 1> is the first frame of [Shot 1]", text)
            self.assertIn("<Picture 2> is the last frame of [Shot 1]", text)
            self.assertIn("The shot ends on <Picture 2>.", text)
            self.assertIn("shown in <Picture 3>", text)
            with tempfile.TemporaryDirectory() as tmp:
                paths = SimpleNamespace(data_dir=Path(tmp), abs_dir=Path(tmp))
                with mock.patch.object(vpipe_backend, "_ref_source", lambda ref, _: ref["path"]):
                    images = vpipe_backend._ref2va_references(s, b, paths, include_audio_refs=False)
            self.assertEqual(images[:2], ["refs/a.png"] * 2)
            self.assertEqual(len(images), len(vpipe_backend._reference_bindings(s, b, "ref2va")))

    def test_tagged_reference_is_a_subject(self):
        ref = {"path": "b/refs/visor.png", "tag": "vr-headset", "role": "object appearance"}
        text = ir(*board(prompt="Elias lifts the @vr-headset.", referenceImages=[ref]))
        self.assertIn("<Subject 3> is the vr headset shown in <Picture 1>", text)
        self.assertIn("<Subject 1> lifts the <Subject 3> (the vr headset).", text)

    def test_unknown_tag_is_still_an_error(self):
        with self.assertRaisesRegex(ValueError, "Unknown or unsupported reference tag @ghost"):
            ir(*board(prompt="Elias lifts the @ghost."))

    def test_unpictured_cast_keep_their_names(self):
        text = ir(*board(characterIds=["c1", "c3"],
                         prompt="Elias watches the spectral Elias sleep; Elias steps back."))
        # "Elias" is also part of "Spectral Elias": tied to its label once, then left alone.
        self.assertIn("Elias (<Subject 1>) watches the spectral Elias sleep; Elias steps back.", text)
        self.assertIn("Spectral Elias: Elias Vance as a translucent cyan apparition.", text)

    def test_nothing_referenced_uses_the_text_only_layout(self):
        b, s = board(characterIds=["c3"], prompt="Fog rolls in.")
        text = ir(b, s)
        self.assertTrue(text.startswith("integrated_multimodal_description: [Shot 1] "))
        self.assertNotIn("subject_definitions:", text)
        self.assertIn("non_diegetic_music: N/A", text)


class OldLabels(unittest.TestCase):
    def test_labelled_paragraphs_become_sentences_in_shot_order(self):
        prompt = ("Pose / Action: Elias sits.\n\nCamera Direction & Framing: Wide shot\n\n"
                  "Clothing / Appearance: Anna wears a red coat.\n\nSetting: A bar at night.")
        text = ir(*board(prompt=prompt))
        self.assertIn("[Shot 1] Wide shot. A bar at night. <Subject 2> wears a red coat. "
                      "<Subject 1> sits.", text)
        for label in ("Pose / Action", "Camera Direction", "Setting:", "Clothing"):
            self.assertNotIn(label, text.split("detailed_description:")[1].split("overall_soundscape:")[0])


if __name__ == "__main__":
    unittest.main(verbosity=1)
