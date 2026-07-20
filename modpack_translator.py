#!/usr/bin/env python3
"""
modpack_translator.py

Translates Minecraft modpacks between launcher formats:
  - Modrinth (.mrpack)  <->  CurseForge (manifest.json zip)

Matching strategy (this is the part that matters for accuracy):
  - Modrinth -> CurseForge: each mod file is downloaded and hashed with the
    "murmur2" fingerprint algorithm CurseForge uses internally, then looked
    up via CurseForge's /v1/fingerprints endpoint. This matches the exact
    file, not just a similarly-named mod.
  - CurseForge -> Modrinth: CurseForge's file metadata already includes a
    sha1 hash, which is looked up directly against Modrinth's
    /v2/version_files endpoint. No download needed for matching.

Anything that can't be matched by hash falls back to a name search on the
target platform and is clearly flagged as "uncertain" in the report, or
flagged as "unmatched" if even that fails. Nothing is silently dropped.

Usage:
    python modpack_translator.py INPUT --to {curseforge,modrinth} -o OUTPUT.zip \
        [--cf-api-key KEY] [--user-agent "you/your-tool/1.0 (email)"]

  CurseForge API key: get one free at https://console.curseforge.com/
  (needed for BOTH directions, since CurseForge lookups happen either way)

Output:
  - OUTPUT.zip: the translated modpack, ready to import into the target launcher.
  - OUTPUT.report.md: a human-readable report of matched / uncertain / unmatched mods.
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field

import requests

MODRINTH_API = "https://api.modrinth.com/v2"
CURSEFORGE_API = "https://api.curseforge.com/v1"
CURSEFORGE_MC_GAME_ID = 432
CURSEFORGE_MODS_CLASS_ID = 6

DEFAULT_USER_AGENT = "modpack-translator/1.0 (contact: set-your-email-here)"


# --------------------------------------------------------------------------
# CurseForge murmur2 "fingerprint" hash
# CurseForge strips whitespace-ish bytes (space, tab, CR, LF) from the file
# before hashing, then runs the classic 32-bit murmur2 algorithm, seed=1.
# --------------------------------------------------------------------------
def curseforge_fingerprint(data: bytes) -> int:
    filtered = bytes(b for b in data if b not in (0x09, 0x0A, 0x0D, 0x20))
    return _murmur2_32(filtered, seed=1)


def _murmur2_32(data: bytes, seed: int) -> int:
    m = 0x5BD1E995
    r = 24
    length = len(data)
    h = (seed ^ length) & 0xFFFFFFFF

    n_blocks = length // 4
    for i in range(n_blocks):
        i4 = i * 4
        k = (
            data[i4]
            | (data[i4 + 1] << 8)
            | (data[i4 + 2] << 16)
            | (data[i4 + 3] << 24)
        )
        k = (k * m) & 0xFFFFFFFF
        k ^= k >> r
        k = (k * m) & 0xFFFFFFFF
        h = (h * m) & 0xFFFFFFFF
        h ^= k

    tail = length & 3
    tail_start = length - tail
    if tail == 3:
        h ^= data[tail_start + 2] << 16
    if tail >= 2:
        h ^= data[tail_start + 1] << 8
    if tail >= 1:
        h ^= data[tail_start]
        h = (h * m) & 0xFFFFFFFF

    h ^= h >> 13
    h = (h * m) & 0xFFFFFFFF
    h ^= h >> 15
    return h & 0xFFFFFFFF


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class ModEntry:
    name: str
    source_id: str = ""          # project id / mod id on the source platform
    download_url: str = ""
    sha1: str = ""                # if already known
    filename: str = ""
    required: bool = True

    # filled in during matching:
    match_status: str = "pending"  # matched | uncertain | unmatched
    target_ids: dict = field(default_factory=dict)  # e.g. {"projectID":.., "fileID":..}
    note: str = ""


class Report:
    def __init__(self):
        self.matched = []
        self.uncertain = []
        self.unmatched = []

    def add(self, entry: ModEntry):
        if entry.match_status == "matched":
            self.matched.append(entry)
        elif entry.match_status == "uncertain":
            self.uncertain.append(entry)
        else:
            self.unmatched.append(entry)

    def write(self, path):
        lines = ["# Modpack Translation Report\n"]
        lines.append(f"- Matched exactly: {len(self.matched)}")
        lines.append(f"- Uncertain matches (verify manually): {len(self.uncertain)}")
        lines.append(f"- Unmatched (need a manual replacement or removal): {len(self.unmatched)}\n")

        if self.uncertain:
            lines.append("## Uncertain matches — please double check these\n")
            for e in self.uncertain:
                lines.append(f"- **{e.name}** -> guessed target: `{e.target_ids}` — {e.note}")
            lines.append("")

        if self.unmatched:
            lines.append("## Unmatched — not found on target platform\n")
            for e in self.unmatched:
                lines.append(f"- **{e.name}** ({e.note or 'no match found'})")
            lines.append("")

        if self.matched:
            lines.append("## Matched\n")
            for e in self.matched:
                lines.append(f"- {e.name}")

        with open(path, "w") as f:
            f.write("\n".join(lines))


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def download_bytes(session, url, retries=3):
    for attempt in range(retries):
        try:
            r = session.get(url, timeout=60)
            r.raise_for_status()
            return r.content
        except requests.RequestException:
            if attempt == retries - 1:
                raise
            time.sleep(1.5)


def detect_format(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if "modrinth.index.json" in names:
            return "modrinth"
        if "manifest.json" in names:
            return "curseforge"
    raise ValueError("Could not detect modpack format (expected modrinth.index.json or manifest.json)")


def extract_overrides(zf: zipfile.ZipFile, dest_dir: str):
    for name in zf.namelist():
        if name.startswith("overrides/") or name.startswith("client-overrides/") or name.startswith("server-overrides/"):
            zf.extract(name, dest_dir)


# --------------------------------------------------------------------------
# Loading source packs
# --------------------------------------------------------------------------
def load_mrpack(path):
    with zipfile.ZipFile(path) as z:
        index = json.loads(z.read("modrinth.index.json"))
        tmpdir = tempfile.mkdtemp(prefix="mt_overrides_")
        extract_overrides(z, tmpdir)
    return index, tmpdir


def load_curseforge_pack(path):
    with zipfile.ZipFile(path) as z:
        manifest = json.loads(z.read("manifest.json"))
        tmpdir = tempfile.mkdtemp(prefix="mt_overrides_")
        extract_overrides(z, tmpdir)
    return manifest, tmpdir


# --------------------------------------------------------------------------
# Modrinth -> CurseForge
# --------------------------------------------------------------------------
def translate_mrpack_to_curseforge(index, overrides_dir, cf_headers, session, out_path):
    report = Report()
    mc_version = index.get("dependencies", {}).get("minecraft", "")
    loader_map = {
        "fabric-loader": "fabric",
        "quilt-loader": "quilt",
        "forge": "forge",
        "neoforge": "neoforge",
    }
    loader_id = None
    loader_version = None
    for key, val in index.get("dependencies", {}).items():
        if key in loader_map:
            loader_id = loader_map[key]
            loader_version = val

    files_out = []
    fingerprints_to_entry = {}

    print(f"Found {len(index.get('files', []))} mods. Downloading + fingerprinting...")
    for f in index.get("files", []):
        name = f["path"].rsplit("/", 1)[-1]
        entry = ModEntry(name=name, filename=name)
        urls = f.get("downloads", [])
        if not urls:
            entry.match_status = "unmatched"
            entry.note = "no download URL in source pack"
            report.add(entry)
            continue
        try:
            data = download_bytes(session, urls[0])
        except requests.RequestException as e:
            entry.match_status = "unmatched"
            entry.note = f"download failed: {e}"
            report.add(entry)
            continue
        fp = curseforge_fingerprint(data)
        fingerprints_to_entry[fp] = entry

    # batch fingerprint lookup
    fps = list(fingerprints_to_entry.keys())
    matches_by_fp = {}
    if fps:
        try:
            resp = session.post(
                f"{CURSEFORGE_API}/fingerprints",
                headers=cf_headers,
                json={"fingerprints": fps},
                timeout=60,
            )
            resp.raise_for_status()
            data = resp.json().get("data", {})
            for m in data.get("exactMatches", []):
                matches_by_fp[m["file"]["fileFingerprint"]] = m
        except requests.RequestException as e:
            print(f"Warning: fingerprint lookup request failed: {e}")

    for fp, entry in fingerprints_to_entry.items():
        m = matches_by_fp.get(fp)
        if m:
            entry.match_status = "matched"
            entry.target_ids = {"projectID": m["file"]["modId"], "fileID": m["file"]["id"]}
            files_out.append({
                "projectID": m["file"]["modId"],
                "fileID": m["file"]["id"],
                "required": True,
            })
        else:
            # fallback: name search on CurseForge
            found = search_curseforge_by_name(session, cf_headers, entry.name)
            if found:
                entry.match_status = "uncertain"
                entry.target_ids = found
                entry.note = "matched by name search, not by exact file hash — please verify version/loader compatibility"
                files_out.append({
                    "projectID": found["projectID"],
                    "fileID": found["fileID"],
                    "required": True,
                })
            else:
                entry.match_status = "unmatched"
                entry.note = "no equivalent mod found on CurseForge"
        report.add(entry)

    manifest = {
        "minecraft": {
            "version": mc_version,
            "modLoaders": [{"id": f"{loader_id}-{loader_version}", "primary": True}] if loader_id else [],
        },
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": index.get("name", "Translated Modpack"),
        "version": index.get("versionId", "1.0.0"),
        "author": "modpack-translator",
        "files": files_out,
        "overrides": "overrides",
    }

    build_output_zip(out_path, manifest, "manifest.json", overrides_dir)
    return report


def search_curseforge_by_name(session, cf_headers, name):
    try:
        resp = session.get(
            f"{CURSEFORGE_API}/mods/search",
            headers=cf_headers,
            params={
                "gameId": CURSEFORGE_MC_GAME_ID,
                "classId": CURSEFORGE_MODS_CLASS_ID,
                "searchFilter": name,
                "pageSize": 1,
            },
            timeout=30,
        )
        resp.raise_for_status()
        results = resp.json().get("data", [])
        if not results:
            return None
        mod = results[0]
        latest_files = mod.get("latestFiles", [])
        if not latest_files:
            return None
        return {"projectID": mod["id"], "fileID": latest_files[0]["id"]}
    except requests.RequestException:
        return None


# --------------------------------------------------------------------------
# CurseForge -> Modrinth
# --------------------------------------------------------------------------
def translate_curseforge_to_mrpack(manifest, overrides_dir, cf_headers, session, out_path, user_agent):
    report = Report()
    mr_headers = {"User-Agent": user_agent}

    mc_version = manifest.get("minecraft", {}).get("version", "")
    loaders = manifest.get("minecraft", {}).get("modLoaders", [])
    dependencies = {"minecraft": mc_version}
    for loader in loaders:
        loader_id = loader.get("id", "")
        if "-" in loader_id:
            lname, lversion = loader_id.split("-", 1)
            key_map = {"fabric": "fabric-loader", "quilt": "quilt-loader", "forge": "forge", "neoforge": "neoforge"}
            if lname in key_map:
                dependencies[key_map[lname]] = lversion

    hash_to_entry = {}
    files_meta = []  # (entry, cf_file_id, project_id, filename)

    print(f"Found {len(manifest.get('files', []))} mods. Fetching CurseForge metadata...")
    for f in manifest.get("files", []):
        project_id = f["projectID"]
        file_id = f["fileID"]
        try:
            resp = session.get(
                f"{CURSEFORGE_API}/mods/{project_id}/files/{file_id}",
                headers=cf_headers,
                timeout=30,
            )
            resp.raise_for_status()
            file_data = resp.json()["data"]
        except requests.RequestException as e:
            entry = ModEntry(name=f"project {project_id}")
            entry.match_status = "unmatched"
            entry.note = f"could not fetch CurseForge file metadata: {e}"
            report.add(entry)
            continue

        name = file_data.get("fileName", f"project {project_id}")
        entry = ModEntry(name=name, source_id=str(project_id))
        sha1 = None
        for h in file_data.get("hashes", []):
            if h.get("algo") == 1:  # 1 = sha1 in CurseForge's enum
                sha1 = h["value"]
        if sha1:
            hash_to_entry[sha1] = entry
        else:
            entry.match_status = "unmatched"
            entry.note = "CurseForge file had no sha1 hash to match against"
            report.add(entry)

    # batch sha1 lookup against modrinth
    sha1_list = list(hash_to_entry.keys())
    matches = {}
    if sha1_list:
        try:
            resp = session.post(
                f"{MODRINTH_API}/version_files",
                headers=mr_headers,
                json={"hashes": sha1_list, "algorithm": "sha1"},
                timeout=60,
            )
            resp.raise_for_status()
            matches = resp.json()
        except requests.RequestException as e:
            print(f"Warning: Modrinth hash lookup failed: {e}")

    output_files = []
    for sha1, entry in hash_to_entry.items():
        version = matches.get(sha1)
        if version:
            entry.match_status = "matched"
            mr_file = version["files"][0]
            output_files.append({
                "path": f"mods/{mr_file['filename']}",
                "hashes": {"sha1": mr_file["hashes"]["sha1"], "sha512": mr_file["hashes"]["sha512"]},
                "env": {"client": "required", "server": "required"},
                "downloads": [mr_file["url"]],
                "fileSize": mr_file["size"],
            })
        else:
            found = search_modrinth_by_name(session, mr_headers, entry.name)
            if found:
                entry.match_status = "uncertain"
                entry.note = "matched by name search, not by exact file hash — please verify version/loader compatibility"
                output_files.append(found)
            else:
                entry.match_status = "unmatched"
                entry.note = "no equivalent mod found on Modrinth"
        report.add(entry)

    index = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": manifest.get("version", "1.0.0"),
        "name": manifest.get("name", "Translated Modpack"),
        "files": output_files,
        "dependencies": dependencies,
    }

    build_output_zip(out_path, index, "modrinth.index.json", overrides_dir)
    return report


def search_modrinth_by_name(session, headers, name):
    try:
        resp = session.get(
            f"{MODRINTH_API}/search",
            headers=headers,
            params={"query": name, "limit": 1},
            timeout=30,
        )
        resp.raise_for_status()
        hits = resp.json().get("hits", [])
        if not hits:
            return None
        project_id = hits[0]["project_id"]
        v_resp = session.get(f"{MODRINTH_API}/project/{project_id}/version", headers=headers, timeout=30)
        v_resp.raise_for_status()
        versions = v_resp.json()
        if not versions:
            return None
        latest = versions[0]
        mr_file = latest["files"][0]
        return {
            "path": f"mods/{mr_file['filename']}",
            "hashes": {"sha1": mr_file["hashes"]["sha1"], "sha512": mr_file["hashes"]["sha512"]},
            "env": {"client": "required", "server": "required"},
            "downloads": [mr_file["url"]],
            "fileSize": mr_file["size"],
        }
    except (requests.RequestException, KeyError, IndexError):
        return None


# --------------------------------------------------------------------------
# Output packaging
# --------------------------------------------------------------------------
def build_output_zip(out_path, manifest_data, manifest_filename, overrides_dir):
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(manifest_filename, json.dumps(manifest_data, indent=2))
        for root, _, files in os.walk(overrides_dir):
            for fname in files:
                full_path = os.path.join(root, fname)
                arcname = os.path.relpath(full_path, overrides_dir)
                z.write(full_path, arcname)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Translate modpacks between Modrinth and CurseForge formats.")
    parser.add_argument("input", help="Path to source modpack (.mrpack or CurseForge export .zip)")
    parser.add_argument("--to", choices=["curseforge", "modrinth"], required=True, help="Target format")
    parser.add_argument("-o", "--output", required=True, help="Output zip path")
    parser.add_argument("--cf-api-key", default=os.environ.get("CURSEFORGE_API_KEY", ""),
                         help="CurseForge API key (or set CURSEFORGE_API_KEY env var). Get one at https://console.curseforge.com/")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT,
                         help="User-Agent for Modrinth API requests (Modrinth asks that this identify you/your tool)")
    args = parser.parse_args()

    if not args.cf_api_key:
        print("ERROR: A CurseForge API key is required for both translation directions "
              "(pass --cf-api-key or set CURSEFORGE_API_KEY env var).\n"
              "Get a free key at https://console.curseforge.com/", file=sys.stderr)
        sys.exit(1)

    cf_headers = {"x-api-key": args.cf_api_key, "Accept": "application/json"}
    session = requests.Session()

    source_format = detect_format(args.input)
    print(f"Detected source format: {source_format}")

    if source_format == args.to:
        print("Source and target formats are the same — nothing to translate.")
        sys.exit(1)

    if source_format == "modrinth" and args.to == "curseforge":
        index, overrides_dir = load_mrpack(args.input)
        report = translate_mrpack_to_curseforge(index, overrides_dir, cf_headers, session, args.output)
    elif source_format == "curseforge" and args.to == "modrinth":
        manifest, overrides_dir = load_curseforge_pack(args.input)
        report = translate_curseforge_to_mrpack(manifest, overrides_dir, cf_headers, session, args.output, args.user_agent)
    else:
        print("Unsupported translation direction.", file=sys.stderr)
        sys.exit(1)

    shutil.rmtree(overrides_dir, ignore_errors=True)

    report_path = os.path.splitext(args.output)[0] + ".report.md"
    report.write(report_path)

    print(f"\nDone. Output: {args.output}")
    print(f"Report: {report_path}")
    print(f"  Matched exactly: {len(report.matched)}")
    print(f"  Uncertain (verify manually): {len(report.uncertain)}")
    print(f"  Unmatched (need manual action): {len(report.unmatched)}")


if __name__ == "__main__":
    main()
