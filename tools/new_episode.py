#!/usr/bin/env python3
"""Make a tutorial episode's project from a short JSON file. Nothing is rendered.

    python3 tools/new_episode.py episode.json --server http://localhost:9877

The presenter, voice, scene description and green start pictures are copied
from the "source" project (the last finished episode), so every episode
matches. Scene 1 is the welcome and takes the voice of the source's scene 1;
the others take the voice of its scene 2. The welcome keeps the source's tested prompt.
Each other scene needs a title, a dialogue line, an action and a pose;
"presenter" is lower-right (default) or lower-left. Every scene but the last
also ends on its start picture, so the cuts match; do not write an ending in
the pose of those scenes.
"""
import argparse
import copy
import json
import urllib.error
import urllib.parse
import urllib.request

MAX_WORDS = 11          # fits a slow, clear line in 124 frames (5.2 s)
SETTLE = (" As she finishes she turns back to her monitors and settles into exactly the pose and gentle smile "
          "she began with, matching the end frame.")
START = {"lower-right": "green-gwen.png", "lower-left": "green-gwen-left.png"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("episode")
    parser.add_argument("--server", default="http://localhost:9877")
    args = parser.parse_args()

    def call(method, path, body=None):
        request = urllib.request.Request(args.server.rstrip("/") + path, method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            return json.load(urllib.request.urlopen(request, timeout=60))
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"{method} {path} failed: {exc.read().decode()[:300]}")

    with open(args.episode) as file:
        episode = json.load(file)
    for number, scene in enumerate(episode["scenes"], 1):
        count = len(scene["dialogue"].split())
        if count > MAX_WORDS:
            raise SystemExit(f"Scene {number} has {count} words. Use {MAX_WORDS} or fewer, or split the scene")
        if scene.get("presenter", "lower-right") not in START:
            raise SystemExit(f"Scene {number}: presenter must be lower-right or lower-left")
    if any(b["name"] == episode["name"] for b in call("GET", "/api/boards")["boards"]):
        raise SystemExit(f"A project called {episode['name']!r} already exists. Nothing was changed")

    source = call("GET", "/api/boards/" + urllib.parse.quote(episode["source"]))
    source = source.get("board", source)
    model, later = source["shots"][:2]
    made = call("POST", "/api/boards", {"name": episode["name"]})
    slug, board = made["slug"], made["board"]

    def bring(name):
        ref = call("POST", f"/api/boards/{slug}/refs/adopt", {"path": f"{episode['source']}/refs/{name}"})
        return {"kind": "upload", "path": ref["path"], "url": ref["url"], "label": name}

    pictures = {corner: bring(name) for corner, name in START.items()}
    cast = copy.deepcopy(source["characters"])
    for person in cast:
        for part in ("image", "voice"):
            if person.get(part):
                person[part].update(bring(person[part]["path"].rsplit("/", 1)[1]))
    board.update(characters=cast, sceneDescription=source["sceneDescription"], defaults=copy.deepcopy(source["defaults"]),
                 renderStyle=source["renderStyle"], soundscape=source["soundscape"])
    framing = model["prompt"].split("\n\n")[0]
    for number, scene in enumerate(episode["scenes"], 1):
        corner, last = scene.get("presenter", "lower-right"), number == len(episode["scenes"])
        call("POST", f"/api/boards/{slug}/shots", {
            "title": scene["title"], "dialogue": scene["dialogue"], "dialogueSource": "native",
            "dialogueStyle": model["dialogueStyle"], "characterIds": (model if number == 1 else later)["characterIds"], "startRef": pictures[corner],
            "endRef": None if last else dict(pictures[corner]),
            "resolution": model["resolution"], "frames": model["frames"], "steps": model["steps"], "seed": model["seed"],
            "prompt": scene.get("prompt") or (model["prompt"] if number == 1 else
                f"{framing}\n\nPicture-in-picture: Gwen, with platinum silver curls, round tortoiseshell glasses and a "
                f"classic silver top, {scene['pose']}{'' if last else SETTLE} "
                "Her shoulders stay toward the desk and one hand rests on the mouse. Her room keeps its natural warm light "
                f"and colours.\n\nAction: {scene['action']} All movement stays inside the inset.")})
    fresh = call("GET", f"/api/boards/{slug}")
    fresh = fresh.get("board", fresh)
    fresh.update({k: board[k] for k in ("characters", "sceneDescription", "defaults", "renderStyle", "soundscape")})
    saved = call("PUT", f"/api/boards/{slug}", fresh)["board"]
    voices = {person["id"]: person["voice"]["label"] for person in saved["characters"] if person.get("voice")}
    print(f"Made {slug}")
    for number, shot in enumerate(saved["shots"], 1):
        print(f"{number}. {shot['title']} | {shot['dialogue']} | {shot['frames']} frames | {shot['startRef']['label']} | "
              f"{'ends on the same picture' if shot.get('endRef') else 'no end frame'} | "
              + ", ".join(voices.get(i, "no voice") for i in shot["characterIds"]))


if __name__ == "__main__":
    main()
