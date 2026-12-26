#!/usr/bin/env python3
"""Use a finished scene again in another project, without rendering it.

    python3 tools/reuse_scene.py FROM_SLUG 1 TO_SLUG 1

Copies scene 1's clip into the other project's scene 1 and locks it, so
"Render all" leaves it alone. Meant for a series' welcome scene. Both scenes
must have the same line and length. Run it on the Mac that holds the projects,
with nothing rendering, then refresh the Storyboard page.
"""
import argparse
import json
import re
import shutil
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import scene_versions as sv  # noqa: E402
from server.store import Store, artifact_filename, render_fingerprint  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source")
    parser.add_argument("source_scene", type=int)
    parser.add_argument("target")
    parser.add_argument("target_scene", type=int)
    parser.add_argument("--server", default="http://localhost:9877")
    parser.add_argument("--projects", default=str(ROOT.parent / "storyboard-projects"))
    args = parser.parse_args()

    def call(path, body=None):
        request = urllib.request.Request(args.server.rstrip("/") + path, headers={"Content-Type": "application/json"},
                                         data=None if body is None else json.dumps(body).encode())
        return json.load(urllib.request.urlopen(request, timeout=60))

    status = call("/api/status")
    if status["busy"] or (status.get("stills") or {}).get("busy"):
        raise SystemExit("Something is rendering. Try again when it has finished")
    store = Store(Path(args.projects))
    source, target = store.load(args.source), store.load(args.target)
    old, new = source["shots"][args.source_scene - 1], target["shots"][args.target_scene - 1]
    if old.get("status") != "done" or not old.get("outputs"):
        raise SystemExit("The scene to copy has no finished clip")
    if new.get("outputs") or new.get("locked"):
        raise SystemExit("The other scene already has a clip or is locked. Nothing was changed")
    if (old["dialogue"], old["frames"]) != (new["dialogue"], new["frames"]):
        raise SystemExit("The two scenes have different lines or lengths. Nothing was changed")

    here, there = (store.data_dir / store.shot_rel_dir(slug, n) for slug, n in
                   ((args.source, args.source_scene), (args.target, args.target_scene)))
    if there.exists() and any(there.iterdir()):
        raise SystemExit(f"{there} is not empty. Nothing was changed")
    there.mkdir(parents=True, exist_ok=True)
    for item in here.iterdir():
        if not sv.TAKE.fullmatch(item.name) or item.name == "clip.render.json" or " - scene " in item.name:
            continue
        (shutil.copytree if item.is_dir() else shutil.copy2)(item, there / item.name)
    named = there / artifact_filename(target["name"], args.target_scene, "clip", ".mp4")
    shutil.copy2(there / "clip.mp4", named)

    def moved(text: str) -> str:
        if text.startswith(f"/media/{args.source}/"):
            name = text.split("?")[0].split(f"{here.name}/", 1)[1]
            path = named if " - scene " in name else there / name
            return sv._url(store, path)
        return re.sub(re.escape(args.source), args.target, text)

    new.update({key: sv._map(old[key], moved) for key in sv.FIELDS if key in old})
    for key in ("seed", "steps", "prompt"):     # what the clip was made with
        new[key] = old[key]
    new["renderFingerprint"] = render_fingerprint(new, target)
    store.save(args.target, target)
    sv.record_completed_clip(store, args.target, new, args.target_scene)
    call(f"/api/boards/{args.target}/shots/{new['id']}/lock", {"locked": True})
    print(f"Scene {args.target_scene} of {args.target} now uses {args.source} scene {args.source_scene}, and is locked")


if __name__ == "__main__":
    main()
