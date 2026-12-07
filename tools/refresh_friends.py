#!/usr/bin/env python3
"""Refresh the "Shop my friends" row from IMVU's public user lookup.

Each row in index.html is keyed by IMVU's numeric user id (`data-imvu-id`),
which never changes. Looking the row up by id rather than by name means a
creator who renames their avatar is followed rather than lost: the row's label
is refreshed to their current username, its shop link to their current creator
id, and its portrait to their current profile picture.

    python tools/refresh_friends.py

Needs Pillow (`pip install pillow`). Safe to run repeatedly: unchanged data
produces no file changes.

The page cannot do this in the browser: api.imvu.com sends no
Access-Control-Allow-Origin header, so a fetch from the site is blocked. This
script and the scheduled workflow are the equivalent of that fetch.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import re
import sys
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"
FRIENDS_DIR = ROOT / "assets" / "friends"
# Records each portrait's source URL so an unchanged picture is never re-encoded.
MANIFEST = FRIENDS_DIR / "manifest.json"

ROW = re.compile(r'<a class="friend"[^>]*data-imvu-id="(\d+)"[^>]*>.*?</a>', re.DOTALL)
PORTRAIT_SIZE = 160
# An animated portrait is capped so one busy avatar cannot bloat the page.
MAX_FRAMES = 40
MIN_FRAME_MS = 40
UA = "Mozilla/5.0 (compatible; choking-lotus-site-refresh/1.0)"
TIMEOUT = 30


def get_json(url: str) -> dict:
    request = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def get_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read()


def look_up(user_id: str) -> dict:
    payload = get_json(f"https://api.imvu.com/user/user-{user_id}")
    if payload.get("status") != "success" or not payload.get("denormalized"):
        raise RuntimeError(f"lookup failed ({payload.get('error', 'no data')})")

    data = next(iter(payload["denormalized"].values()))["data"]

    username = str(data.get("username") or "").strip()
    if not username:
        raise RuntimeError("no username in the response")

    thumbnail = data.get("thumbnail_url")
    if not thumbnail:
        raise RuntimeError("no thumbnail in the response")

    return {
        "id": user_id,
        "username": username,
        "creator_id": data.get("legacy_cid") or int(user_id),
        "thumbnail": thumbnail,
    }


def load_manifest() -> dict:
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_manifest(manifest: dict) -> None:
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n" keeps the file LF on Windows, matching the checkout rules in
    # .gitattributes instead of writing CRLF where the deployed copy has LF.
    MANIFEST.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


def square(image: Image.Image, mode: str) -> Image.Image:
    # Square crop weighted slightly above centre keeps faces in frame.
    return ImageOps.fit(image.convert(mode), (PORTRAIT_SIZE, PORTRAIT_SIZE), method=Image.LANCZOS, centering=(0.5, 0.38))


def sample_frames(images: list[Image.Image], durations: list[int]) -> tuple[list[Image.Image], list[int]]:
    """Keep at most MAX_FRAMES, folding the dropped frames' time into the kept ones."""
    if len(images) <= MAX_FRAMES:
        return images, durations
    step = len(images) / MAX_FRAMES
    kept: list[Image.Image] = []
    kept_durations: list[int] = []
    for slot in range(MAX_FRAMES):
        start = int(slot * step)
        end = len(images) if slot == MAX_FRAMES - 1 else int((slot + 1) * step)
        kept.append(images[start])
        kept_durations.append(sum(durations[start:end]))
    return kept, kept_durations


def write_portrait(user_id: str, payload: bytes) -> tuple[int, int]:
    """Write the portrait as WebP and report its size and frame count.

    Creators often use an animated GIF as their profile picture; saving every
    frame keeps that animation instead of flattening it to the first still.
    """
    image = Image.open(io.BytesIO(payload))
    target = FRIENDS_DIR / f"{user_id}.webp"
    target.parent.mkdir(parents=True, exist_ok=True)

    frames = getattr(image, "n_frames", 1)
    if frames > 1:
        images: list[Image.Image] = []
        durations: list[int] = []
        for index in range(frames):
            image.seek(index)
            images.append(square(image, "RGBA"))
            durations.append(max(int(image.info.get("duration") or 0), MIN_FRAME_MS))
        images, durations = sample_frames(images, durations)
        images[0].save(
            target,
            "WEBP",
            save_all=True,
            append_images=images[1:],
            duration=durations,
            loop=int(image.info.get("loop") or 0),
            quality=84,
            method=6,
            allow_mixed=True,
        )
        return target.stat().st_size, len(images)

    square(image, "RGB").save(target, "WEBP", quality=84, method=6)
    return target.stat().st_size, 1


def rewrite_row(row: str, info: dict) -> str:
    name = html.escape(info["username"])
    row = re.sub(r"manufacturers_id=\d+", f"manufacturers_id={info['creator_id']}", row, count=1)
    row = re.sub(r'src="assets/friends/[^"]+"', f'src="assets/friends/{info["id"]}.webp"', row, count=1)
    row = re.sub(
        r'aria-label="Shop [^"]*"',
        f'aria-label="Shop {name} on IMVU, opens in a new tab"',
        row,
        count=1,
    )
    row = re.sub(
        r'(<span class="friend__name">).*?(</span>)',
        lambda match: match.group(1) + name + match.group(2),
        row,
        count=1,
        flags=re.DOTALL,
    )
    return row


def main() -> int:
    markup = INDEX.read_text(encoding="utf-8")
    ids = list(dict.fromkeys(ROW.findall(markup)))
    if not ids:
        print('no friends rows with data-imvu-id found in index.html', file=sys.stderr)
        return 1

    manifest = load_manifest()
    found: dict[str, dict] = {}
    failures: list[str] = []

    for user_id in ids:
        try:
            info = look_up(user_id)
            payload = get_bytes(info["thumbnail"])
            target = FRIENDS_DIR / f"{user_id}.webp"
            recorded = manifest.get(user_id, {})
            # Compare the bytes rather than the URL: a creator can replace the
            # picture behind an unchanged filename without changing the link.
            digest = hashlib.sha256(payload).hexdigest()
            if target.exists() and recorded.get("source_sha256") == digest:
                size = target.stat().st_size
                note = "unchanged"
            else:
                size, frames = write_portrait(user_id, payload)
                note = "updated" if frames == 1 else f"updated, {frames} frames"
            manifest[user_id] = {
                "thumbnail": info["thumbnail"],
                "username": info["username"],
                "creator_id": info["creator_id"],
                "source_sha256": digest,
            }
        except Exception as error:  # noqa: BLE001 - report and keep the shipped row
            failures.append(f"{user_id}: {error}")
            print(f"  {user_id}: FAILED - {error}", file=sys.stderr)
            continue
        found[user_id] = info
        print(f"  {user_id}: {info['username']} cid {info['creator_id']} portrait {size} B ({note})")

    if found:
        updated = ROW.sub(
            lambda row: rewrite_row(row.group(0), found[row.group(1)]) if row.group(1) in found else row.group(0),
            markup,
        )
        if updated != markup:
            INDEX.write_text(updated, encoding="utf-8", newline="\n")
    save_manifest(manifest)

    if failures:
        print(f"{len(failures)} of {len(ids)} lookups failed", file=sys.stderr)
        return 1
    print(f"friends refreshed ({len(found)}/{len(ids)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
