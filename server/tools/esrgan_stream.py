"""Upscale one video with Real-ESRGAN on CoreML, streaming frame by frame.

Run with the upscaler's own Python (it needs coremltools and numpy, which the
server's environment does not have); ``./setup.sh`` or
``setup/add.sh upscaler`` creates it with the model:

    vendor/upscaler/.venv/bin/python esrgan_stream.py IN.mp4 OUT.mp4 \
        --weights vendor/upscaler/weights

Frames are piped from one ffmpeg into the model and on into another, so memory
stays flat however long the clip is.

The tiling (pad, run, unpad, blend overlapping tiles) is adapted from
hanxiao/real-esrgan-coreml (MIT licence), which also publishes the CoreML
conversions of xinntao's Real-ESRGAN models (BSD-3-Clause) that setup
downloads. The source's audio, if any, is copied
across unchanged, so a clip whose own sound is kept in the cut still has it.

Prints ``frame N/TOTAL`` after each frame, for the server's progress display,
and a final ``done WxH`` line.
"""

from __future__ import annotations

import argparse
import json
import queue
import subprocess
import sys
import threading
from fractions import Fraction
from pathlib import Path

import numpy as np

PRE_PAD = 10
SCALES = {"x2plus": 2, "x4plus": 4}


def load_model(weights: Path, model: str, size: int):
    """The CoreML package for *model* at *size* px, on the GPU."""
    import coremltools as ct
    path = weights / f"RealESRGAN_{model}_{size}_fp16.mlpackage"
    if not path.exists():
        raise SystemExit(f"missing model {path} -- run setup/add.sh upscaler")
    m = ct.models.MLModel(str(path), compute_units=ct.ComputeUnit.CPU_AND_GPU)
    return m, m.get_spec().description.output[0].name


def tile_starts(total: int, tile: int, overlap: int) -> list[int]:
    if total <= tile:
        return [0]
    out, pos, stride = [], 0, tile - overlap
    while pos < total:
        if pos + tile >= total:
            out.append(total - tile)
            break
        out.append(pos)
        pos += stride
    return out


def _reflect(img: np.ndarray, bottom: int, right: int) -> np.ndarray:
    return img if not (bottom or right) else np.pad(img, ((0, bottom), (0, right), (0, 0)), mode="reflect")


def prepare_tile(img, y0, x0, y1, x1, size):
    """A tile cut out, pre-padded and padded to the model's square input:
    (CHW, padded_h, padded_w, th, tw)."""
    tile = img[y0:y1, x0:x1, :]
    th, tw = tile.shape[:2]
    tile = _reflect(tile, PRE_PAD, PRE_PAD)
    ph, pw = tile.shape[:2]
    tile = _reflect(tile, max(size - ph, 0), max(size - pw, 0))
    return np.transpose(tile, (2, 0, 1)).astype(np.float32), ph, pw, th, tw


def unpad_tile(out_chw, ph, pw, scale):
    t = np.transpose(out_chw, (1, 2, 0))[:ph * scale, :pw * scale, :]
    t = t[:t.shape[0] - PRE_PAD * scale, :t.shape[1] - PRE_PAD * scale, :]
    return np.clip(t, 0.0, 1.0)


def blend_weight(th, tw, y0, x0, y1, x1, h, w, scale, overlap):
    """Linear ramps across the overlap, so neighbouring tiles fade into each other."""
    weight = np.ones((th * scale, tw * scale, 1), dtype=np.float32)
    n = overlap * scale
    if n > 0:
        ramp = np.linspace(0, 1, n, dtype=np.float32)
        if y0 > 0:
            weight[:n] *= ramp[:, None, None]
        if y1 < h:
            weight[-n:] *= ramp[::-1, None, None]
        if x0 > 0:
            weight[:, :n] *= ramp[None, :, None]
        if x1 < w:
            weight[:, -n:] *= ramp[None, ::-1, None]
    return weight


def probe(path: Path) -> tuple[int, int, str, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=width,height,r_frame_rate,nb_read_packets",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"]), s["r_frame_rate"], int(s.get("nb_read_packets") or 0)


def read_exact(stream, size: int) -> bytes | None:
    chunks, got = [], 0
    while got < size:
        chunk = stream.read(size - got)
        if not chunk:
            return None
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--weights", required=True, help="folder holding the .mlpackage models")
    ap.add_argument("--model", default="x2plus", choices=sorted(SCALES))
    # 502 + 2 x PRE_PAD = 522, the input size of the published CoreML packages.
    ap.add_argument("--tile", type=int, default=502)
    ap.add_argument("--overlap", type=int, default=32)
    ap.add_argument("--crf", type=int, default=14)
    # H3 decodes its frames in 16-pixel blocks and leaves a faint grid on
    # smooth areas such as skin. Real-ESRGAN takes the grid for real edges and
    # sharpens it into visible squares, so it is smoothed away first.
    ap.add_argument("--deblock", default="weak", choices=["off", "weak", "strong"])
    args = ap.parse_args()

    src, out = Path(args.input), Path(args.output)
    w, h, fps, total = probe(src)
    scale = SCALES[args.model]
    model_size = args.tile + 2 * PRE_PAD
    model, out_key = load_model(Path(args.weights), args.model, model_size)
    ow, oh = w * scale, h * scale

    tile = args.tile
    single = h <= tile and w <= tile
    specs = [(y0, x0, min(y0 + tile, h), min(x0 + tile, w))
             for y0 in tile_starts(h, tile, args.overlap)
             for x0 in tile_starts(w, tile, args.overlap)]
    weights = [] if single else [
        blend_weight(y1 - y0, x1 - x0, y0, x0, y1, x1, h, w, scale, args.overlap)
        for y0, x0, y1, x1 in specs]

    prefilter = [] if args.deblock == "off" else ["-vf", f"deblock=filter={args.deblock}:block=16"]
    decoder = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(src), "-map", "0:v:0", *prefilter,
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE)
    encoder = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{ow}x{oh}", "-r", fps, "-i", "-",
         "-i", str(src), "-map", "0:v:0", "-map", "1:a?", "-c:a", "copy",
         "-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf), "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(out)],
        stdin=subprocess.PIPE)

    frame_bytes = w * h * 3
    inbox: queue.Queue = queue.Queue(maxsize=4)
    outbox: queue.Queue = queue.Queue(maxsize=4)

    def read_worker() -> None:
        while True:
            raw = read_exact(decoder.stdout, frame_bytes)
            if raw is None:
                break
            rgb = np.frombuffer(raw, np.uint8).reshape(h, w, 3).astype(np.float32) / 255.0
            if single:
                tiles = [prepare_tile(rgb, 0, 0, h, w, model_size)]
            else:
                tiles = [prepare_tile(rgb, *s, model_size) for s in specs]
            inbox.put(tiles)
        inbox.put(None)

    def write_worker() -> None:
        while True:
            item = outbox.get()
            if item is None:
                break
            encoder.stdin.write(item)

    reader = threading.Thread(target=read_worker, daemon=True)
    writer = threading.Thread(target=write_worker, daemon=True)
    reader.start()
    writer.start()

    buf = np.empty((1, 3, model_size, model_size), dtype=np.float32)
    done = 0
    while True:
        tiles = inbox.get()
        if tiles is None:
            break
        if single:
            chw, ph, pw, th, tw = tiles[0]
            buf[0] = chw
            frame = unpad_tile(model.predict({"input": buf})[out_key][0], ph, pw, scale)
        else:
            acc = np.zeros((oh, ow, 3), dtype=np.float32)
            wsum = np.zeros((oh, ow, 1), dtype=np.float32)
            for (chw, ph, pw, th, tw), (y0, x0, _, _), bw in zip(tiles, specs, weights):
                buf[0] = chw
                part = unpad_tile(model.predict({"input": buf})[out_key][0], ph, pw, scale)
                oy, ox = y0 * scale, x0 * scale
                acc[oy:oy + th * scale, ox:ox + tw * scale] += part * bw
                wsum[oy:oy + th * scale, ox:ox + tw * scale] += bw
            frame = acc / np.maximum(wsum, 1e-8)
        outbox.put((np.clip(frame, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8).tobytes())
        done += 1
        print(f"frame {done}/{total or '?'}", flush=True)

    outbox.put(None)
    writer.join()
    reader.join()
    encoder.stdin.close()
    enc_rc, dec_rc = encoder.wait(), decoder.wait()
    if dec_rc != 0 or enc_rc != 0 or done == 0:
        print(f"failed: decoder exit {dec_rc}, encoder exit {enc_rc}, {done} frame(s)", file=sys.stderr)
        return 1
    print(f"done {ow}x{oh} {done} frames at {float(Fraction(fps)):.3f} fps", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
