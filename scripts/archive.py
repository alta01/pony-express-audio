#!/usr/bin/env python3
"""Archive every Pony Express service recording Mixlr still serves.

Mixlr drops old recordings from its API, and its audio links expire after 7 days, so
anything not saved in time is lost. For each recording not yet archived, this script:

  1. downloads Mixlr's original into originals/ (scratch, never committed),
  2. stores that original in the private repo's monthly release,
  3. compresses it to 64 kbps mono and publishes it in this repo's monthly release,
  4. deletes the scratch files once both uploads are checked.

Releases are tagged YYYY-MM and assets are named <date>_<mixlr id>.mp3, where the date is
the Kentucky-local service date. audio.json (id -> public url) is rebuilt from this repo's
releases on every run; the church site copies it to show Download links.

Auth: GH_TOKEN for this repo, ORIGINALS_TOKEN (scoped to the private repo) for originals.
Run locally without ORIGINALS_TOKEN, gh's own login is used for both.

Usage:
  python scripts/archive.py [--ids ID ...] [--dry-run]
  python scripts/archive.py --backfill DIR --dates recordings.json   # upload local <id>.mp3 originals
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ORIGINALS = ROOT / "originals"
COMPRESSED = ROOT / "compressed"
MANIFEST = ROOT / "audio.json"
PUBLIC_REPO = "Alta01/pony-express-audio"
PRIVATE_REPO = "Alta01/pony-express-audio-originals"
MIXLR_API = "https://apicdn.mixlr.com/v3/channels/ponyexpress/recordings"
MIXLR_ORIGIN = "https://ponyexpress.mixlr.com"
BITRATE = "64k"
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d+)\.mp3$")


def log(msg):
    print(msg, flush=True)


def tool(name):
    """Find a CLI tool on PATH, or in $PONY_TOOLS_DIR (e.g. a local ffmpeg\\bin folder)."""
    found = shutil.which(name)
    if not found and os.environ.get("PONY_TOOLS_DIR"):
        found = shutil.which(name, path=os.environ["PONY_TOOLS_DIR"])
    if not found:
        sys.exit(f"{name} not found")
    return found


def run(cmd, env=None):
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          env=env if env is not None else gh_env(None))
    if proc.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} {cmd[1]} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout


def gh_env(repo):
    """The private repo gets its own scoped token; everything else (public-repo gh calls,
    ffmpeg, ffprobe) uses the ambient GH_TOKEN and never sees ORIGINALS_TOKEN."""
    env = dict(os.environ)
    token = env.pop("ORIGINALS_TOKEN", None)
    if repo == PRIVATE_REPO and token:
        env["GH_TOKEN"] = token
    return env


# --- dates ------------------------------------------------------------------

def _nth_sunday(year, month, n):
    first = datetime(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def eastern_date(utc):
    """Kentucky-local (US Eastern) date of a UTC datetime, with US DST rules.

    Hand-rolled so the script needs no tzdata package (Windows Python lacks it).
    DST runs from 2 AM on the second Sunday in March to 2 AM on the first Sunday in November.
    """
    y = utc.year
    dst_start = _nth_sunday(y, 3, 2).replace(hour=7, tzinfo=timezone.utc)   # 2 AM EST
    dst_end = _nth_sunday(y, 11, 1).replace(hour=6, tzinfo=timezone.utc)    # 2 AM EDT
    offset = -4 if dst_start <= utc < dst_end else -5
    return (utc + timedelta(hours=offset)).date().isoformat()


def service_date(created_at, seconds):
    """Same rule as the site's fetch-recordings.js: created_at is about when the broadcast
    ended, so step back by the duration to get the start."""
    utc = datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone(timezone.utc)
    return eastern_date(utc - timedelta(seconds=seconds))


# --- Mixlr ------------------------------------------------------------------

def mixlr_recordings():
    recs, page, total = [], 1, 1
    while page <= min(total, 20):
        req = urllib.request.Request(
            f"{MIXLR_API}?page%5Bsize%5D=50&page%5Bnumber%5D={page}",
            headers={"Accept": "application/json", "Origin": MIXLR_ORIGIN,
                     "Referer": MIXLR_ORIGIN + "/"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.load(resp)
        batch = data.get("data", [])
        if not batch:
            break
        for raw in batch:
            attr = raw.get("attributes", {})
            seconds = round(float(attr.get("duration") or 0))
            if not attr.get("url") or not attr.get("created_at"):
                log(f"WARNING skipping Mixlr recording {raw.get('id')}: "
                    f"missing {'url' if not attr.get('url') else 'created_at'}")
                continue
            date = service_date(attr["created_at"], seconds)
            recs.append({"id": str(raw["id"]), "date": date, "url": attr["url"],
                         "seconds": seconds, "name": f"{date}_{raw['id']}.mp3"})
        total = data.get("meta", {}).get("total_pages", 1)
        page += 1
        time.sleep(0.5)
    return recs


def download(url, dest, ffprobe=None, seconds=0):
    """Stream to a .part file; a short read must never pass for a whole recording.

    Without a Content-Length the byte count proves nothing, so fall back to ffprobe: the
    file must parse and be about as long as Mixlr says the recording is."""
    part = dest.with_suffix(".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as resp:
            expected = int(resp.headers.get("Content-Length") or -1)
            with open(part, "wb") as f:
                shutil.copyfileobj(resp, f, 1 << 20)
        got = part.stat().st_size
        if expected >= 0:
            if got != expected:
                raise RuntimeError(f"downloaded {got} bytes, Content-Length said {expected}")
        else:
            if ffprobe is None:
                raise RuntimeError(f"downloaded {got} bytes, no Content-Length and no ffprobe to check")
            length = duration(ffprobe, part)
            if length <= 0 or (seconds and length < seconds * 0.95 - 5):
                raise RuntimeError(f"no Content-Length; ffprobe length {length:.0f}s, Mixlr says {seconds}s")
            log(f"  no Content-Length for {dest.name}; ffprobe length {length:.0f}s accepted")
        part.replace(dest)
    except BaseException:  # incl. IncompleteRead: never leave a .part behind
        part.unlink(missing_ok=True)
        raise


# --- compression ------------------------------------------------------------

def duration(ffprobe, path):
    out = run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float(out.strip())


def compress(ffmpeg, ffprobe, src, dest, date):
    tmp = dest.with_suffix(".tmp.mp3")
    run([ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(src), "-map", "0:a",
         "-ac", "1", "-c:a", "libmp3lame", "-b:a", BITRATE, "-map_metadata", "-1",
         "-metadata", f"title=Service, {date}",
         "-metadata", "artist=Pony Express Holiness Church",
         "-metadata", "album=Service recordings",
         "-metadata", f"date={date[:4]}",
         "-id3v2_version", "3", str(tmp)])
    # A truncated encode must never be published: lengths must agree to the second.
    a, b = duration(ffprobe, src), duration(ffprobe, tmp)
    if abs(a - b) > 2:
        tmp.unlink()
        raise RuntimeError(f"compressed length {b:.0f}s != original {a:.0f}s")
    tmp.replace(dest)


# --- releases ---------------------------------------------------------------

def release_assets(gh, repo):
    """{tag: {asset name: size}} for every fully uploaded asset in the repo.
    Zero-byte assets are skipped so an empty upload counts as missing and is redone."""
    env = gh_env(repo)
    tags = json.loads(run([gh, "release", "list", "--repo", repo, "--limit", "500",
                           "--json", "tagName"], env))
    out = {}
    for t in tags:
        tag = t["tagName"]
        view = json.loads(run([gh, "release", "view", tag, "--repo", repo, "--json", "assets"], env))
        out[tag] = {a["name"]: a["size"] for a in view["assets"]
                    if a.get("state", "uploaded") == "uploaded" and a["size"] > 0}
    return out


def has(assets, name):
    return name in assets.get(name[:7], {})


def upload(gh, repo, assets, path, kind):
    """Upload path to its month's release, creating the release if needed, then re-read the
    asset list and require the stored size to match the local file."""
    tag, env = path.name[:7], gh_env(repo)
    if tag not in assets:
        year, month = tag.split("-")
        run([gh, "release", "create", tag, "--repo", repo,
             "--title", f"Services, {MONTHS[int(month) - 1]} {year}",
             "--notes", f"Pony Express Holiness Church service recordings ({kind})."], env)
        assets[tag] = {}
    run([gh, "release", "upload", tag, str(path), "--repo", repo, "--clobber"], env)
    view = json.loads(run([gh, "release", "view", tag, "--repo", repo, "--json", "assets"], env))
    stored = {a["name"]: a["size"] for a in view["assets"]}
    size = path.stat().st_size
    if stored.get(path.name) != size:
        raise RuntimeError(f"{repo} stored {stored.get(path.name)} bytes of {path.name}, expected {size}")
    assets[tag][path.name] = size


def fetch_original(gh, name, dest):
    """Download an original from the private repo's release (uses ORIGINALS_TOKEN)."""
    tmpdir = dest.parent
    run([gh, "release", "download", name[:7], "--repo", PRIVATE_REPO, "--pattern", name,
         "--dir", str(tmpdir), "--clobber"], gh_env(PRIVATE_REPO))
    if not dest.exists() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"could not fetch {name} from {PRIVATE_REPO}")


def public_size(url):
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=60) as resp:  # follows GitHub's redirect
        return int(resp.headers.get("Content-Length", -1))


def public_url(name):
    return f"https://github.com/{PUBLIC_REPO}/releases/download/{name[:7]}/{name}"


def write_manifest(public):
    recordings = {}
    for files in public.values():
        for name, size in files.items():
            m = NAME_RE.match(name)
            if m:
                recordings[m.group(2)] = {"date": m.group(1), "url": public_url(name), "bytes": size}
    recordings = dict(sorted(recordings.items(), key=lambda kv: (kv[1]["date"], kv[0]), reverse=True))
    MANIFEST.write_text(json.dumps({"repo": PUBLIC_REPO, "recordings": recordings}, indent=2) + "\n",
                        encoding="utf-8")
    log(f"wrote audio.json ({len(recordings)} recordings)")


# --- modes ------------------------------------------------------------------

def archive(gh, ids, dry_run):
    ffmpeg, ffprobe = tool("ffmpeg"), tool("ffprobe")
    recs = mixlr_recordings()
    if not recs:
        sys.exit("Mixlr API returned zero usable recordings; refusing to continue (API change or outage?)")
    if ids:
        recs = [r for r in recs if r["id"] in ids]
    public, private = release_assets(gh, PUBLIC_REPO), release_assets(gh, PRIVATE_REPO)
    todo = [r for r in recs if not (has(public, r["name"]) and has(private, r["name"]))]
    log(f"Mixlr lists {len(recs)} recording(s); {len(todo)} not yet archived in both repos")
    for r in todo:
        log(f"  todo {r['name']} (public: {has(public, r['name'])}, original: {has(private, r['name'])})")
    if dry_run:
        return 0

    ORIGINALS.mkdir(exist_ok=True)
    COMPRESSED.mkdir(exist_ok=True)
    failures = 0
    for r in sorted(todo, key=lambda r: r["name"]):
        original, small = ORIGINALS / r["name"], COMPRESSED / r["name"]
        try:
            if has(private, r["name"]) and not has(public, r["name"]):
                # Mixlr's link may have expired; the saved original is the better source.
                fetch_original(gh, r["name"], original)
            else:
                download(r["url"], original, ffprobe, r["seconds"])
            if not has(private, r["name"]):
                upload(gh, PRIVATE_REPO, private, original, "original Mixlr MP3")
            if not has(public, r["name"]):
                compress(ffmpeg, ffprobe, original, small, r["date"])
                upload(gh, PUBLIC_REPO, public, small, "64 kbps mono MP3")
                try:
                    got = public_size(public_url(r["name"]))
                except Exception as exc:  # the upload is already verified; this is a spot check
                    log(f"WARNING {r['name']}: could not check the public URL: {exc}")
                else:
                    if got != small.stat().st_size:
                        raise RuntimeError(f"public URL serves {got} bytes, expected {small.stat().st_size}")
        except Exception as exc:  # report and keep going; the next run retries
            failures += 1
            log(f"ERROR {r['name']}: {exc}")
            continue
        original.unlink()
        small.unlink(missing_ok=True)
        log(f"OK {r['name']}")

    write_manifest(public)
    left = sorted(p.name for p in ORIGINALS.iterdir())
    log(f"originals/: {len(left)} file(s) left {left if left else ''}".rstrip())
    log(f"{failures} failure(s)")
    return 1 if failures else 0


def backfill(gh, folder, dates_file, ids, dry_run):
    """Upload originals already on disk (<id>.mp3) to the private repo."""
    dates = {r["id"]: r["date"] for r in
             json.loads(Path(dates_file).read_text(encoding="utf-8"))["recordings"]}
    files = sorted(Path(folder).glob("*.mp3"))
    if ids:
        files = [f for f in files if f.stem in ids]
    missing = [f.stem for f in files if f.stem not in dates]
    if missing:
        sys.exit(f"no date for: {', '.join(missing)}")
    private = release_assets(gh, PRIVATE_REPO)
    todo = [f for f in files
            if private.get(dates[f.stem][:7], {}).get(f"{dates[f.stem]}_{f.stem}.mp3") != f.stat().st_size]
    log(f"{len(files)} local original(s); {len(todo)} to upload")
    if dry_run:
        return 0
    ORIGINALS.mkdir(exist_ok=True)
    failures = 0
    for f in todo:
        staged = ORIGINALS / f"{dates[f.stem]}_{f.stem}.mp3"
        try:
            try:
                os.link(f, staged)   # same volume: no copy needed
            except OSError:
                shutil.copy2(f, staged)
            upload(gh, PRIVATE_REPO, private, staged, "original Mixlr MP3")
        except Exception as exc:
            failures += 1
            log(f"ERROR {staged.name}: {exc}")
        else:
            log(f"OK {staged.name} {f.stat().st_size / 1e6:.1f} MB")
        finally:
            staged.unlink(missing_ok=True)
    log(f"{failures} failure(s)")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ids", nargs="*", help="only these Mixlr ids")
    parser.add_argument("--dry-run", action="store_true", help="report what would be done")
    parser.add_argument("--backfill", metavar="DIR", help="upload local <id>.mp3 originals instead")
    parser.add_argument("--dates", help="site recordings.json, for --backfill dates")
    args = parser.parse_args()

    gh = tool("gh")
    # In Actions the private repo is only reachable with ORIGINALS_TOKEN; fail before any work.
    if os.environ.get("GITHUB_ACTIONS") == "true" and not os.environ.get("ORIGINALS_TOKEN"):
        sys.exit("ORIGINALS_TOKEN secret is not set; originals cannot be saved, so nothing was done")
    try:
        if run([gh, "api", f"repos/{PRIVATE_REPO}", "--jq", ".private"], gh_env(PRIVATE_REPO)).strip() != "true":
            sys.exit(f"{PRIVATE_REPO} is not private; refusing to store originals there")
    except RuntimeError as exc:
        sys.exit(f"cannot reach {PRIVATE_REPO} (token expired or missing access?): {exc}")

    ids = set(args.ids or [])
    if args.backfill:
        if not args.dates:
            sys.exit("--backfill needs --dates")
        return backfill(gh, args.backfill, args.dates, ids, args.dry_run)
    return archive(gh, ids, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
