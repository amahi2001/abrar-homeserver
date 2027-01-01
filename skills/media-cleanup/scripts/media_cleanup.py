#!/usr/bin/env python3
"""Safely remove Transmission jobs and clean up organized media."""

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class CleanupError(RuntimeError):
    pass


MEDIA_ROOT = Path("/srv/data/media")
MANUAL_ROOT = MEDIA_ROOT / "library/manual"
INCOMPLETE_ROOT = MEDIA_ROOT / "incomplete"
LIBRARY_ROOTS = {
    "tv": Path("/srv/data/media/library/tv"),
    "movie": Path("/srv/data/media/library/movies"),
}
TRASH_ROOT = Path("/srv/data/media/.media-cleanup-trash")
PLAN_FILE = Path("/var/lib/media-queue/cleanup-plan.json")
EVENT_DIR = Path("/var/lib/media-queue/events")
PLAN_LIFETIME = 30 * 60
CONTAINER_ROOT = PurePosixPath("/downloads")
TRANSMISSION = [
    "docker", "exec", "transmission-vpn", "sh", "-ceu",
    'export TR_AUTH="$USER:$PASS"; exec transmission-remote 127.0.0.1:9091 --authenv "$@"',
    "--",
]
MANAGERS = {
    "tv": {
        "service": "sonarr.service",
        "base": "http://127.0.0.1:8989/api/v3",
        "config": Path("/var/lib/sonarr/.config/NzbDrone/config.xml"),
        "resource": "series",
        "rescan": "RescanSeries",
        "idKey": "seriesId",
    },
    "movie": {
        "service": "radarr.service",
        "base": "http://127.0.0.1:7878/api/v3",
        "config": Path("/var/lib/radarr/.config/Radarr/config.xml"),
        "resource": "movie",
        "rescan": "RescanMovie",
        "idKey": "movieId",
    },
}
STATUS = {
    0: "stopped",
    1: "checking",
    2: "checking",
    3: "queued",
    4: "downloading",
    5: "queued-to-seed",
    6: "seeding",
}


def require_root():
    if os.geteuid() != 0:
        raise CleanupError("Run this command as: sudo media-cleanup …")


def command(args):
    result = subprocess.run(
        args,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "command failed"
        raise CleanupError(detail)
    return result.stdout.strip()


def save_private_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def emit_event(message):
    EVENT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    save_private_json(
        EVENT_DIR / f"{time.time_ns()}-cleanup.json",
        {"message": message},
    )


def readable_size(value):
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "unknown"


def transmission_torrents():
    raw = command(TRANSMISSION + ["--json", "--torrent", "all", "--info"])
    try:
        torrents = json.loads(raw)["result"]["torrents"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise CleanupError("Transmission returned an unexpected response.") from error
    if not isinstance(torrents, list):
        raise CleanupError("Transmission returned an unexpected response.")
    return torrents


def find_torrent(reference):
    torrents = transmission_torrents()
    if reference.isdecimal():
        matches = [item for item in torrents if item.get("id") == int(reference)]
    else:
        if len(reference) < 7 or not re.fullmatch(r"[0-9a-fA-F]+", reference):
            raise CleanupError("Use a displayed Transmission ID or at least seven hash characters.")
        matches = [
            item for item in torrents
            if str(item.get("hash_string", "")).lower().startswith(reference.lower())
        ]
    if len(matches) != 1:
        raise CleanupError("That reference does not identify exactly one current torrent.")
    return matches[0]


def source_path(torrent, *, require_exists=True):
    container_dir = PurePosixPath(str(torrent.get("download_dir", "")))
    try:
        relative = container_dir.relative_to(CONTAINER_ROOT)
    except ValueError as error:
        raise CleanupError("Torrent download directory is outside /downloads.") from error
    name = torrent.get("name")
    if not name or Path(name).name != name or name in {".", ".."}:
        raise CleanupError("Unsafe Transmission payload name.")
    source = MEDIA_ROOT / Path(*relative.parts) / name
    if source.resolve() != source or not source.is_relative_to(MANUAL_ROOT) or source == MANUAL_ROOT:
        raise CleanupError("Torrent payload is outside the completed manual library.")
    if require_exists and not source.exists():
        raise CleanupError("Torrent payload is missing from the completed manual library.")
    return source


def regular_files(source):
    if source.is_symlink():
        raise CleanupError("Refusing a symlinked torrent payload.")
    if source.is_file():
        return [source]
    result = []
    for directory, directory_names, file_names in os.walk(source, followlinks=False):
        base = Path(directory)
        for name in directory_names:
            if (base / name).is_symlink():
                raise CleanupError("Refusing a payload containing a symlinked directory.")
        for name in file_names:
            path = base / name
            if path.is_symlink():
                raise CleanupError("Refusing a payload containing a symlinked file.")
            if path.is_file():
                result.append(path)
    return sorted(result)


def library_inode_index():
    index = {}
    for kind, root in LIBRARY_ROOTS.items():
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                stat = path.stat()
                index.setdefault((stat.st_dev, stat.st_ino), []).append((kind, path))
    return index


def file_snapshot(source, index):
    files = []
    for path in regular_files(source):
        stat = path.stat()
        links = [
            {"kind": kind, "path": str(link)}
            for kind, link in sorted(index.get((stat.st_dev, stat.st_ino), []), key=lambda item: str(item[1]))
        ]
        files.append({
            "device": stat.st_dev,
            "inode": stat.st_ino,
            "links": links,
            "mtimeNs": stat.st_mtime_ns,
            "path": str(path),
            "size": stat.st_size,
        })
    return files


def path_target(path):
    raw_path = Path(path)
    if not raw_path.is_absolute() or raw_path.is_symlink():
        raise CleanupError("Use an existing, non-symlinked absolute managed-media path.")
    resolved = raw_path.resolve()
    if resolved != raw_path:
        raise CleanupError("Refusing a redirected managed-media path.")
    if not resolved.exists():
        raise CleanupError(f"Managed-media path does not exist: {resolved}")
    for kind, root in LIBRARY_ROOTS.items():
        if resolved.is_relative_to(root) and resolved != root:
            return {"kind": kind, "path": resolved, "root": root}
    for name, root in {"manual": MANUAL_ROOT, "incomplete": INCOMPLETE_ROOT}.items():
        if resolved.is_relative_to(root) and resolved != root:
            return {"kind": name, "path": resolved, "root": root}
    raise CleanupError("Managed-media path is outside an allowed cleanup root.")


def payload_paths(torrent):
    source = source_path(torrent, require_exists=False)
    for base in (source, INCOMPLETE_ROOT / source.name):
        yield base
        yield base.with_name(base.name + ".part")


def allocated_bytes(files):
    stats = [path.stat() for path in files]
    return sum({(s.st_dev, s.st_ino): s.st_blocks * 512 for s in stats}.values())


def show_leftovers():
    """Only identify candidates. An absent torrent never authorizes deletion."""
    owned = {p for torrent in transmission_torrents() for p in payload_paths(torrent)}
    count = 0
    for root in (INCOMPLETE_ROOT, MANUAL_ROOT):
        for path in sorted(root.iterdir()):
            if any(payload.is_relative_to(path) for payload in owned):
                continue
            files = regular_files(path)
            print(f"Review {path} ({len(files)} files, {readable_size(allocated_bytes(files))} allocated)")
            count += 1
    print(f"{count} payload(s) without a matching job. No changes made.")


def require_all_links(paths):
    stats = {path: path.stat() for path in paths}
    counts = Counter((s.st_dev, s.st_ino) for s in stats.values())
    for path, s in stats.items():
        if counts[s.st_dev, s.st_ino] != s.st_nlink:
            raise CleanupError(f"Unplanned hard links for {path}. Inspect all copies before deleting.")


def require_writable(paths):
    for path in paths:
        if os.statvfs(path.parent).f_flag & os.ST_RDONLY:
            raise CleanupError(f"Read-only media path: {path.parent}. Check the service allowlist.")


def path_snapshot(paths):
    targets = [path_target(path) for path in paths]
    resolved_paths = [target["path"] for target in targets]
    for torrent in transmission_torrents():
        for payload in payload_paths(torrent):
            if any(p.is_relative_to(payload) or payload.is_relative_to(p) for p in resolved_paths):
                raise CleanupError(f"Path belongs to Transmission job {torrent['id']}. Use a job plan.")
    if len(set(resolved_paths)) != len(resolved_paths):
        raise CleanupError("Each managed-media path may be planned only once.")
    if any(
        left != right and left.is_relative_to(right)
        for left in resolved_paths
        for right in resolved_paths
    ):
        raise CleanupError("Do not plan both a managed-media path and one of its children.")
    snapshot = {
        "targets": [
            {
                "kind": target["kind"],
                "path": str(target["path"]),
                "root": str(target["root"]),
                "files": [
                    {
                        "device": (stat := file.stat()).st_dev,
                        "inode": stat.st_ino,
                        "mtimeNs": stat.st_mtime_ns,
                        "path": str(file),
                        "size": stat.st_size,
                    }
                    for file in regular_files(target["path"])
                ],
            }
            for target in targets
        ]
    }
    require_all_links(Path(f["path"]) for t in snapshot["targets"] for f in t["files"])
    return snapshot


def plan_snapshot(torrent, mode):
    source = source_path(torrent, require_exists=(mode != "remove-job"))
    files = [] if mode == "remove-job" or not source.exists() else file_snapshot(source, library_inode_index())
    return {
        "downloadDir": torrent.get("download_dir"),
        "files": files,
        "hash": torrent.get("hash_string"),
        "id": torrent.get("id"),
        "name": torrent.get("name"),
        "size": torrent.get("size_when_done", 0),
        "source": str(source),
    }


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_cleanup_plan(torrent, mode, snapshot):
    complete = torrent.get("left_until_done") == 0
    if mode in {"archive", "purge", "delete"} and not complete:
        raise CleanupError("Archive, purge, and permanent deletion are blocked until the torrent is fully downloaded.")
    if mode == "delete":
        require_all_links(
            Path(entry["path"]) for item in snapshot["files"] for entry in [item, *item["links"]]
        )
    if mode == "archive":
        if not snapshot["files"]:
            raise CleanupError("Archive requires at least one regular payload file.")
        unpublished = [item["path"] for item in snapshot["files"] if not item["links"]]
        if unpublished:
            raise CleanupError(
                "Archive is unsafe because these payload files are not hard-linked into the library: "
                + "; ".join(unpublished)
            )


def show_list():
    torrents = sorted(transmission_torrents(), key=lambda item: int(item.get("id", 0)))
    if not torrents:
        print("Transmission has no torrents.")
        return
    index = library_inode_index()
    for torrent in torrents:
        try:
            source = source_path(torrent, require_exists=False)
            files = file_snapshot(source, index) if source.exists() else []
            published = sum(1 for item in files if item["links"])
            publication = f"published={published}/{len(files)}" if files else "payload=missing"
        except CleanupError as error:
            publication = f"inspection={error}"
        progress = 100 * float(torrent.get("percent_done", 0))
        print(
            f"{torrent.get('id')}. {torrent.get('name', 'unknown')}\n"
            f"   state={STATUS.get(torrent.get('status'), 'unknown')} progress={progress:.1f}% "
            f"size={readable_size(torrent.get('size_when_done', 0))} "
            f"ratio={float(torrent.get('upload_ratio', 0)):.2f} {publication}"
        )


def save_plan(plan):
    # The wrapper holds library.lock across each command. A different request
    # must not silently supersede an outstanding series confirmation.
    if PLAN_FILE.exists():
        old = json.loads(PLAN_FILE.read_text())
        if ("series-delete" in (old["action"], plan["action"])
                and time.time() - old["createdAt"] < PLAN_LIFETIME):
            raise CleanupError("Another cleanup plan is pending. Confirm or cancel it first.")
    save_private_json(PLAN_FILE, plan)


def create_plan(reference, mode):
    torrent = find_torrent(reference)
    snapshot = plan_snapshot(torrent, mode)
    validate_cleanup_plan(torrent, mode, snapshot)
    token = secrets.token_hex(4)
    plan = {
        "action": "cleanup",
        "createdAt": int(time.time()),
        "digest": digest(snapshot),
        "mode": mode,
        "snapshot": snapshot,
        "token": token,
    }
    save_plan(plan)
    print(f"Cleanup plan ({mode}) for Transmission ID {snapshot['id']}: {snapshot['name']}")
    print(f"Source: {snapshot['source']}")
    payload_size = sum(item["size"] for item in snapshot["files"]) or snapshot["size"]
    print(f"Payload: {len(snapshot['files'])} inspected file(s), {readable_size(payload_size)}")
    if mode == "remove-job":
        print("Effect: remove only the Transmission job; every file remains on disk.")
    elif mode == "archive":
        print("Effect: stop seeding, remove the Transmission job, and unlink the manual payload.")
        print("Verified library paths retained:")
        for item in snapshot["files"]:
            for link in item["links"]:
                print(f"  KEEP {link['path']}")
    elif mode == "purge":
        print("Effect: remove the job and move the following source/library paths to quarantine:")
        print(f"  MOVE {snapshot['source']}")
        for path in sorted({link["path"] for item in snapshot["files"] for link in item["links"]}):
            print(f"  MOVE {path}")
        print("Quarantine does not free the media bytes until separately destroyed.")
    else:
        print("Effect: permanently delete the Transmission job and the following source/library paths:")
        print(f"  DELETE {snapshot['source']}")
        for path in sorted({link["path"] for item in snapshot["files"] for link in item["links"]}):
            print(f"  DELETE {path}")
        print("This cannot be recovered after confirmation.")
    print(f"Plan expires in 30 minutes. Apply only after user confirmation: media-cleanup apply {token} --confirm")


def create_path_delete_plan(paths):
    snapshot = path_snapshot(paths)
    token = secrets.token_hex(4)
    plan = {
        "action": "path-delete",
        "createdAt": int(time.time()),
        "digest": digest(snapshot),
        "snapshot": snapshot,
        "token": token,
    }
    save_plan(plan)
    files = [file for target in snapshot["targets"] for file in target["files"]]
    allocated = allocated_bytes(Path(item["path"]) for item in files)
    print(f"Permanent deletion plan for {len(snapshot['targets'])} managed-media path(s)")
    print(f"Files: {len(files)}; allocated: {readable_size(allocated)}")
    for target in snapshot["targets"]:
        print(f"  DELETE {target['path']}")
    print(f"Plan expires in 30 minutes. Apply only after user confirmation: media-cleanup apply {token} --confirm")


def stop_torrent(torrent_id):
    command(TRANSMISSION + ["--torrent", str(torrent_id), "--stop"])


def remove_torrent(torrent_id):
    command(TRANSMISSION + ["--torrent", str(torrent_id), "--remove"])


def stop_and_remove(torrent_id):
    stop_torrent(torrent_id)
    remove_torrent(torrent_id)


def delete_manual_source(source):
    source = source.resolve()
    if not source.is_relative_to(MANUAL_ROOT) or source == MANUAL_ROOT:
        raise CleanupError("Refusing to remove a path outside the manual payload root.")
    if source.is_dir():
        shutil.rmtree(source)
    else:
        source.unlink()


def delete_library_path(kind, path):
    root = LIBRARY_ROOTS[kind]
    path = path.resolve()
    if not path.is_relative_to(root) or path == root:
        raise CleanupError("Refusing to remove a path outside an organized library root.")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    parent = path.parent
    while parent != root:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def delete_managed_path(path, root):
    path = path.resolve()
    if not path.is_relative_to(root) or path == root:
        raise CleanupError("Refusing to remove a path outside a managed cleanup root.")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    parent = path.parent
    while parent != root:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def api_key(kind):
    try:
        key = ET.parse(MANAGERS[kind]["config"]).findtext("ApiKey")
    except (ET.ParseError, OSError) as error:
        raise CleanupError(f"Cannot read the {kind} manager configuration.") from error
    if not key:
        raise CleanupError(f"The {kind} manager API key is unavailable.")
    return key


def manager_api(kind, path, method="GET", body=None, query=None):
    url = MANAGERS[kind]["base"] + path
    if query:
        url += "?" + urlencode(query)
    data = None
    headers = {"X-Api-Key": api_key(kind)}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=60) as response:
            contents = response.read()
    except (HTTPError, URLError, TimeoutError) as error:
        raise CleanupError(f"The {kind} manager API request failed.") from error
    return json.loads(contents) if contents else None


def ensure_manager(kind, started):
    active = subprocess.run(
        ["systemctl", "is-active", "--quiet", MANAGERS[kind]["service"]],
        check=False,
    ).returncode == 0
    if not active:
        started.add(kind)  # A readiness failure can leave the daemon running.
        command(["media-library", "start", "sonarr" if kind == "tv" else "radarr"])


def records_for_paths(kind, paths):
    records = manager_api(kind, f"/{MANAGERS[kind]['resource']}")
    result = set()
    for path in paths:
        matches = []
        for record in records:
            record_path = Path(record.get("path", "")).resolve()
            if path == record_path or path.is_relative_to(record_path):
                matches.append((len(record_path.parts), record))
        if not matches:
            raise CleanupError(f"No {kind} manager record owns library path {path}.")
        result.add(max(matches, key=lambda item: item[0])[1]["id"])
    return result


def wait_for_manager_command(kind, command_id):
    for _ in range(90):
        result = manager_api(kind, f"/command/{command_id}")
        if result.get("status") == "completed":
            return
        if result.get("status") in {"failed", "aborted"}:
            raise CleanupError(f"The {kind} manager rescan {result.get('status')}.")
        time.sleep(1)
    raise CleanupError(f"The {kind} manager rescan timed out.")


def purge_to_quarantine(torrent, snapshot):
    source = Path(snapshot["source"])
    library_paths = {
        kind: sorted({
            Path(link["path"])
            for item in snapshot["files"]
            for link in item["links"]
            if link["kind"] == kind
        })
        for kind in LIBRARY_ROOTS
    }
    started = set()
    record_ids = {}
    try:
        for kind, paths in library_paths.items():
            if paths:
                ensure_manager(kind, started)
                record_ids[kind] = records_for_paths(kind, paths)

        stamp = time.strftime("%Y%m%d-%H%M%S")
        bundle = TRASH_ROOT / f"{stamp}-{str(torrent['hash_string'])[:12]}"
        if bundle.exists():
            raise CleanupError("The generated quarantine bundle already exists.")
        bundle.mkdir(mode=0o700, parents=True)
        manifest = {
            "createdAt": int(time.time()),
            "libraryPaths": [str(path) for paths in library_paths.values() for path in paths],
            "name": torrent["name"],
            "originalSource": str(source),
            "status": "moving",
            "torrentHash": torrent["hash_string"],
            "torrentId": torrent["id"],
        }
        save_private_json(bundle / "manifest.json", manifest)

        stop_torrent(torrent["id"])
        relative_source = source.relative_to(MANUAL_ROOT)
        trash_source = bundle / "manual" / relative_source
        trash_source.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.rename(source, trash_source)

        for kind, paths in library_paths.items():
            for path in paths:
                root = LIBRARY_ROOTS[kind]
                destination = bundle / kind / path.relative_to(root)
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.rename(path, destination)
                parent = path.parent
                while parent != root:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent

        remove_torrent(torrent["id"])
        for kind, ids in record_ids.items():
            for record_id in ids:
                body = {
                    "name": MANAGERS[kind]["rescan"],
                    MANAGERS[kind]["idKey"]: record_id,
                }
                task = manager_api(kind, "/command", "POST", body)
                wait_for_manager_command(kind, task["id"])

        manifest["status"] = "quarantined"
        manifest["quarantineSource"] = str(trash_source)
        save_private_json(bundle / "manifest.json", manifest)
        return bundle
    finally:
        for kind in started:
            subprocess.run(
                ["media-library", "stop", "sonarr" if kind == "tv" else "radarr"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def delete_permanently(torrent, snapshot):
    source = Path(snapshot["source"])
    library_paths = {
        kind: sorted({
            Path(link["path"])
            for item in snapshot["files"]
            for link in item["links"]
            if link["kind"] == kind
        })
        for kind in LIBRARY_ROOTS
    }
    require_writable([source, *(p for paths in library_paths.values() for p in paths)])
    started = set()
    record_ids = {}
    try:
        for kind, paths in library_paths.items():
            if paths:
                ensure_manager(kind, started)
                record_ids[kind] = records_for_paths(kind, paths)

        current = find_torrent(str(torrent["id"]))
        if plan_snapshot(current, "delete") != snapshot:
            raise CleanupError("Torrent changed during manager startup. Create a new plan.")
        validate_cleanup_plan(current, "delete", snapshot)
        stop_torrent(torrent["id"])
        delete_manual_source(source)
        for kind, paths in library_paths.items():
            for path in paths:
                delete_library_path(kind, path)
        remove_torrent(torrent["id"])
        if any(t.get("hash_string") == snapshot["hash"] for t in transmission_torrents()):
            raise CleanupError("Transmission still lists the removed job. Inspect before retrying.")
        if source.exists() or any(p.exists() for paths in library_paths.values() for p in paths):
            raise CleanupError("A planned media path remains. Inspect before retrying.")
        for kind, ids in record_ids.items():
            for record_id in ids:
                body = {
                    "name": MANAGERS[kind]["rescan"],
                    MANAGERS[kind]["idKey"]: record_id,
                }
                task = manager_api(kind, "/command", "POST", body)
                wait_for_manager_command(kind, task["id"])
    finally:
        for kind in started:
            subprocess.run(
                ["media-library", "stop", "sonarr" if kind == "tv" else "radarr"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def apply_path_delete(plan):
    snapshot = plan["snapshot"]
    planned_paths = [target["path"] for target in snapshot["targets"]]
    current = path_snapshot(planned_paths)
    if digest(current) != plan.get("digest"):
        raise CleanupError("Managed-media paths changed after planning. Inspect and create a new deletion plan.")
    targets = current["targets"]
    require_writable(map(Path, planned_paths))
    library_paths = {
        kind: [Path(target["path"]) for target in targets if target["kind"] == kind]
        for kind in LIBRARY_ROOTS
    }
    started = set()
    record_ids = {}
    try:
        for kind, paths in library_paths.items():
            if paths:
                ensure_manager(kind, started)
                record_ids[kind] = records_for_paths(kind, paths)
        if record_ids and path_snapshot(planned_paths) != current:
            raise CleanupError("Media changed during manager startup. Create a new plan.")
        for target in targets:
            delete_managed_path(Path(target["path"]), Path(target["root"]))
        if any(Path(path).exists() for path in planned_paths):
            raise CleanupError("A planned media path remains. Inspect before retrying.")
        for kind, ids in record_ids.items():
            for record_id in ids:
                body = {
                    "name": MANAGERS[kind]["rescan"],
                    MANAGERS[kind]["idKey"]: record_id,
                }
                task = manager_api(kind, "/command", "POST", body)
                wait_for_manager_command(kind, task["id"])
    finally:
        for kind in started:
            subprocess.run(
                ["media-library", "stop", "sonarr" if kind == "tv" else "radarr"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    PLAN_FILE.unlink(missing_ok=True)
    details = ", ".join(target["path"] for target in targets)
    emit_event(f"Managed media permanently deleted: {details}")
    print(f"Permanently deleted {len(targets)} managed-media path(s).")


def series_record(title, year, *, live=False):
    # Preview must not wake Sonarr or trigger a rescan. Check the same binding
    # through its live API after startup, before touching even the first job.
    if live:
        records = manager_api("tv", "/series")
    else:
        database = MANAGERS["tv"]["config"].with_name("sonarr.db")
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute("SELECT Id, Title, Year, TvdbId, Path FROM Series")
                records = [dict(id=i, title=t, year=y, tvdbId=v, path=p) for i, t, y, v, p in rows]
        except sqlite3.Error as error:
            raise CleanupError("Cannot inspect the read-only Sonarr catalog.") from error
    matches = [r for r in records if r["title"] == title and r["year"] == year]
    if len(matches) != 1 or not title or not title.isprintable():
        raise CleanupError("Specify one exact Sonarr title and premiere year.")
    row = matches[0]
    root = Path(row["path"])
    if (root.parent != LIBRARY_ROOTS["tv"] or root.resolve() != root or not root.is_dir()
            or not row["id"] or not row["tvdbId"]):
        raise CleanupError("Invalid Sonarr series identity or managed TV path.")
    for other in records:
        if other is row:
            continue
        path = Path(other["path"]).resolve()
        if path.is_relative_to(root) or root.is_relative_to(path):
            raise CleanupError("Ambiguous Sonarr directory ownership.")
    return {k: row[k] for k in ("id", "title", "year", "tvdbId", "path")}


def series_queue(record):
    title = r"[ ._-]+".join(re.escape(word) for word in record["title"].split())
    # Require a season boundary immediately after the exact title/optional year.
    # A name is only a candidate. Every video must also link to this Sonarr root.
    pattern = re.compile(
        rf"{title}[ ._-]+(?:(?:\({record['year']}\)|{record['year']})[ ._-]+)?"
        r"(?:s\d{1,3}|season[ ._-]+\d{1,3})(?=e\d|[ ._-]|$)", re.I)
    queue = transmission_torrents()
    selected = [t for t in queue if pattern.match(t["name"])]
    ids = Counter(t["id"] for t in queue)
    hashes = Counter(str(t.get("hash_string")).lower() for t in queue)
    for job in selected:
        key = job.get("hash_string")
        if (type(job["id"]) is not int or job["id"] <= 0 or ids[job["id"]] != 1
                or not isinstance(key, str) or not re.fullmatch("[a-fA-F0-9]{40}", key)
                or hashes[key.lower()] != 1):
            raise CleanupError("Duplicate or invalid Transmission identity.")
        if (job.get("left_until_done") != 0 or job.get("percent_done") != 1
                or job.get("error") != 0 or job.get("status") not in (0, 5, 6)
                or not job.get("total_size") or job["total_size"] != job.get("size_when_done")):
            raise CleanupError(f"Job {job['id']} is incomplete, checking or in error.")
        source = source_path(job, require_exists=False)
        for other in queue:
            if other is job:
                continue
            for path in payload_paths(other):
                if source.is_relative_to(path) or path.is_relative_to(source):
                    raise CleanupError(f"Overlapping Transmission jobs {job['id']} and {other['id']}.")
    return [{
        "id": t["id"], "hash": t["hash_string"], "name": t["name"], "added": t["added_date"],
        "downloadDir": t["download_dir"], "source": str(source_path(t, require_exists=False)),
        "size": t["total_size"], "status": t["status"],
    } for t in sorted(selected, key=lambda t: t["id"])]


def tree_entries(root):
    """Do not skip unreadable directories, special files or nested mounts."""
    def visit(path, device):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if (not str(path).isprintable() or info.st_dev != device
                or not (directory or stat.S_ISREG(info.st_mode))):
            raise CleanupError(f"Unsafe series path {str(path)!r}.")
        if directory:
            for child in sorted(path.iterdir()):
                yield from visit(child, device)
        yield {"path": str(path), "device": device, "inode": info.st_ino,
               "directory": directory, "size": info.st_size, "mtime": info.st_mtime_ns,
               "ctime": info.st_ctime_ns, "nlink": info.st_nlink}

    if root.resolve() != root or not root.exists():
        raise CleanupError(f"Missing or redirected series path {root}.")
    return list(visit(root, root.parent.stat().st_dev))


def check_manifest(job, files):
    raw = command(TRANSMISSION + ["--json", "--torrent", job["hash"], "--files"])
    try:
        result, = json.loads(raw)["result"]["torrents"]
        actual = sorted((item["name"], item["length"], item["bytes_completed"]) for item in result["files"])
    except (ValueError, KeyError, TypeError) as error:
        raise CleanupError("Invalid Transmission file manifest.") from error
    base = Path(job["source"]).parent
    expected = sorted((str(Path(f["path"]).relative_to(base)), f["size"], f["size"]) for f in files)
    if (result.get("name") != job["name"] or actual != expected
            or sum(f["size"] for f in files) != job["size"]):
        raise CleanupError(f"Job {job['id']} has missing, incomplete or unexpected payload files.")


VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm", ".mov", ".mpg", ".mpeg"}


def series_snapshot(record, *, manifests=True):
    queue = series_queue(record)
    if not queue:
        raise CleanupError("No season or episode jobs for this exact series.")
    library = tree_entries(Path(record["path"]))
    by_inode = {(f["device"], f["inode"]): f for f in library if not f["directory"]}
    videos = {Path(f["path"]) for f in library if Path(f["path"]).suffix.lower() in VIDEO_SUFFIXES}
    subtitles = {}
    for entry in library:
        path = Path(entry["path"])
        if path.suffix.lower() == ".srt":
            owners = [v for v in videos if v.parent == path.parent and path.name.startswith(v.stem + ".")]
            if owners and (len(owners) != 1 or entry["nlink"] != 1):
                raise CleanupError(f"Ambiguous or hard-linked subtitle {path}.")
            if owners:
                subtitles.setdefault(owners[0], []).append(entry)

    jobs = []
    for job in queue:
        tree = tree_entries(Path(job["source"]))
        files = [f for f in tree if not f["directory"]]
        if manifests:
            check_manifest(job, files)
        organized = []
        captions = []
        for entry in files:
            link = by_inode.pop((entry["device"], entry["inode"]), None)
            if not link or entry["nlink"] != 2 or link["nlink"] != 2:
                raise CleanupError(f"Expected exactly one series hard link for {entry['path']}.")
            path = Path(link["path"])
            if path not in videos or Path(entry["path"]).suffix.lower() not in VIDEO_SUFFIXES:
                raise CleanupError(f"Unrecognized episode file {path}. Inspect this job separately.")
            videos.remove(path)
            organized.append(link)
            captions.extend(subtitles.get(path, []))
        if not files:
            raise CleanupError("Empty series payload.")
        targets = [*tree, *organized, *captions]
        require_all_links(Path(f["path"]) for f in targets if not f["directory"])
        require_writable(Path(f["path"]) for f in targets)
        jobs.append(dict(job, sourceTree=tree, organized=organized, subtitles=captions))
    if videos:
        raise CleanupError(f"Unaccounted series video {min(videos)}. Check for other jobs.")
    return {"record": record, "jobs": jobs, "libraryDirs": [
        [f["path"], f["device"], f["inode"]] for f in library if f["directory"]
    ]}


def create_series_plan(title, year):
    snapshot = series_snapshot(series_record(title, year))
    token = secrets.token_hex(16)
    now = int(time.time())
    save_plan({"action": "series-delete", "createdAt": now, "snapshot": snapshot,
               "token": token, "digest": digest(snapshot)})
    record = snapshot["record"]
    print(f"Permanent series deletion {title} ({year}), Sonarr {record['id']}, TVDB {record['tvdbId']}")
    print(f"Library {record['path']}")
    print("Stop and remove these jobs, delete the listed payloads, organized links and matched SRTs,")
    print("then rescan Sonarr. Other files and the series record stay. No quarantine. Execution is not atomic.")
    for job in snapshot["jobs"]:
        print(f"ID {job['id']}  {job['hash']}  {job['name']}")
        print(f"  {STATUS[job['status']]} 100%  {job['size']} bytes  source {job['source']}")
        for group in ("sourceTree", "organized", "subtitles"):
            for entry in job[group]:
                print(f"  DELETE {group} {entry['path']}")
    print(f"Batch {journal_path(token).stem} expires {time.strftime('%F %T %Z', time.localtime(now + PLAN_LIFETIME))}")
    print(f"Only after explicit confirmation: media-cleanup apply {token} --confirm")


def journal_path(token):
    return PLAN_FILE.parent / f"series-{digest(token)}.jsonl"


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append_event(handle, **event):
    handle.write(json.dumps(dict(event, time=int(time.time())), separators=(",", ":")) + "\n")
    handle.flush()
    os.fsync(handle.fileno())


def series_status(reference):
    paths = list(PLAN_FILE.parent.glob("series-*.jsonl"))
    if reference:
        paths = [p for p in paths if p.stem == reference]
    if not paths:
        raise CleanupError("No matching series journal.")
    path = max(paths, key=lambda p: p.stat().st_mtime_ns)
    print(f"Recovery journal {path}")
    # A killed writer can leave an incomplete final line. Never infer success.
    events = []
    with path.open() as handle:
        for line in handle:
            if not line.endswith("\n"):
                print("Incomplete journal tail. Check the last intent manually.")
                break
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                print("Damaged journal record. Verify the last valid intent manually.")
                break
    if not events:
        raise CleanupError("Journal creation interrupted. Inspect the plan and live state.")
    jobs = events[0]["snapshot"]["jobs"]
    removed = [e["removed"] for e in events if "removed" in e]
    attempted = {e["job"] for e in events if "job" in e}
    remaining = [j["id"] for j in jobs if j["id"] not in attempted]
    intent = next((e for e in reversed(events) if "intent" in e), None)
    print(f"{events[-1].get('status', 'interrupted')} removed={removed} unattempted={remaining}")
    print(f"Last intent {intent}. Rescan and final verification complete={any(e.get('verified') for e in events)}")
    if "error" in events[-1]:
        print(events[-1]["error"])
    for job in jobs:
        print(f"{job['id']} {job['hash']} {job['source']}")
    print("Inspect the journal, queue, exact paths and Sonarr. An intent may have run. Never replay.")


def unlink_planned(entry, linked):
    # Walk from / using directory descriptors. Never follow a swapped ancestor,
    # recursively delete an unlisted child or remove an unplanned parent.
    path = Path(entry["path"])
    fd = os.open("/", os.O_DIRECTORY)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (entry["device"], entry["inode"]):
            raise CleanupError(f"Replaced path {path}.")
        if entry["directory"]:
            os.rmdir(path.name, dir_fd=fd)
        else:
            if (not stat.S_ISREG(info.st_mode) or info.st_size != entry["size"]
                    or info.st_mtime_ns != entry["mtime"] or info.st_nlink != entry["nlink"] - int(linked)
                    or (not linked and info.st_ctime_ns != entry["ctime"])):
                raise CleanupError(f"File or link changed at {path}.")
            os.unlink(path.name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def job_targets(job):
    return [*job["sourceTree"], *job["organized"], *job["subtitles"]]


def verify_absent(jobs):
    queue = transmission_torrents()
    for job in jobs:
        if any(t["id"] == job["id"] or t["hash_string"].lower() == job["hash"].lower() for t in queue):
            raise CleanupError(f"Job {job['id']} still listed or ID reused.")
        for entry in job_targets(job):
            path = Path(entry["path"])
            if path.resolve() != path:
                raise CleanupError(f"Redirected path after deletion {path}.")
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise CleanupError(f"Path still exists after deletion {path}.")


def wait_series_queue(record, before, expected):
    # Transmission can acknowledge a request before the queue reflects it.
    # Poll only the exact old state. Never reissue the command or accept drift.
    for attempt in range(21):
        current = series_queue(record)
        if current == expected:
            return
        if current != before:
            raise CleanupError("Unexpected Transmission change during series cleanup.")
        if attempt < 20:
            time.sleep(0.5)
    raise CleanupError(f"Transmission state change timed out for job {before[0]['id']}.")


def execute_series(plan, handle):
    snapshot = plan["snapshot"]
    record, jobs = snapshot["record"], snapshot["jobs"]
    queue = [{k: v for k, v in j.items() if k not in ("sourceTree", "organized", "subtitles")}
             for j in jobs]
    for index, job in enumerate(jobs):
        number = job["id"]
        pending = dict(snapshot, jobs=jobs[index:])
        # Journal sync or the previous job may have taken a long time.
        if series_snapshot(record, manifests=False) != pending:
            raise CleanupError("Remaining series files or jobs changed.")
        append_event(handle, intent="stop", job=number)
        if index == 0:
            check_expiry(plan)
        stopped = [dict(queue[index], status=0), *queue[index + 1:]]
        if job["status"] != 0:
            stop_torrent(job["hash"])
            wait_series_queue(record, queue[index:], stopped)
        pending["jobs"] = [dict(job, status=0), *jobs[index + 1:]]
        if series_snapshot(record, manifests=False) != pending:
            raise CleanupError("Stop not verified or series changed before unlink.")
        append_event(handle, stopped=number)
        for entry in job_targets(job):
            append_event(handle, intent="unlink", job=number, path=entry["path"])
            unlink_planned(entry, entry in job["organized"])
            append_event(handle, unlinked=entry["path"])
        append_event(handle, intent="remove", job=number)
        if series_queue(record) != stopped:
            raise CleanupError("Transmission identity or state changed before removal.")
        remove_torrent(job["hash"])
        wait_series_queue(record, stopped, queue[index + 1:])
        verify_absent([job])
        append_event(handle, removed=number)

    append_event(handle, intent="rescan", series=record["id"])
    task = manager_api("tv", "/command", "POST", {"name": "RescanSeries", "seriesId": record["id"]})
    append_event(handle, rescanId=task["id"])
    wait_for_manager_command("tv", task["id"])
    if series_record(record["title"], record["year"], live=True) != record:
        raise CleanupError("Sonarr series changed during rescan.")
    remaining = manager_api("tv", "/episodefile", query={"seriesId": record["id"]})
    if remaining != []:
        raise CleanupError("Sonarr still lists episode files after rescan.")
    verify_absent(jobs)
    append_event(handle, verified=True)


def consume_series_plan(plan, path):
    # O_EXCL is the one-use marker, even if a stale plan file is restored.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    handle = os.fdopen(fd, "w", encoding="utf-8")
    try:
        append_event(handle, version=1, status="prepared", snapshot=plan["snapshot"])
        sync_directory(path.parent)
        if load_plan(plan["token"]) != plan:
            raise CleanupError("The pending series plan changed.")
        PLAN_FILE.unlink()
        sync_directory(PLAN_FILE.parent)
        return handle
    except BaseException:
        handle.close()
        raise


def apply_series(plan):
    snapshot = plan["snapshot"]
    record = snapshot["record"]
    path = journal_path(plan["token"])
    handle = None
    started = set()
    try:
        if digest(snapshot) != plan["digest"] or series_snapshot(record) != snapshot:
            raise CleanupError("Series changed since the preview.")
        try:
            ensure_manager("tv", started)
            current = series_record(record["title"], record["year"], live=True)
            if current != record or series_snapshot(current) != snapshot:
                raise CleanupError("Series changed during manager startup.")
            handle = consume_series_plan(plan, path)
            execute_series(plan, handle)
        finally:
            if started:
                prior = sys.exc_info()[1]
                try:
                    command(["media-library", "stop", "sonarr"])
                except Exception as error:
                    if prior:
                        raise CleanupError(f"{prior}. Sonarr shutdown also failed: {error}") from error
                    raise
        append_event(handle, status="completed")
    except Exception as error:
        if handle:
            try:
                append_event(handle, status="failed", error=str(error))
            except OSError:
                pass  # Last durable intent is authoritative if the disk failed.
        if path.exists():
            raise CleanupError(f"Series stopped. Never replay. Inspect {path} and run "
                               f"media-cleanup series-status {path.stem}. Cause: {error}") from error
        raise CleanupError(f"Series preflight failed before any deletion: {error}") from error
    finally:
        if handle:
            handle.close()
    result = f"Verified permanent deletion of series jobs {[j['id'] for j in snapshot['jobs']]}."
    print(f"{result} Journal {path}")
    try:
        emit_event(result)
    except OSError as error:
        raise CleanupError(f"{result} Notification failed: {error}") from error


def check_expiry(plan):
    if not 0 <= time.time() - int(plan.get("createdAt", 0)) < PLAN_LIFETIME:
        raise CleanupError("The cleanup plan expired. Inspect and create a new plan.")


def load_plan(token):
    try:
        plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CleanupError("No valid cleanup plan exists. Create a new plan first.") from error
    if not secrets.compare_digest(str(plan.get("token", "")), token):
        raise CleanupError("The confirmation token does not match the current plan.")
    check_expiry(plan)
    return plan


def apply_plan(token):
    plan = load_plan(token)
    if plan.get("action") == "series-delete":
        if journal_path(token).exists():
            raise CleanupError("Approval already consumed. Inspect the series journal.")
        apply_series(plan)
        return
    if plan.get("action") == "destroy-trash":
        apply_destroy(plan)
        PLAN_FILE.unlink(missing_ok=True)
        return
    if plan.get("action") == "path-delete":
        apply_path_delete(plan)
        return
    if plan.get("action") != "cleanup":
        raise CleanupError("The saved plan has an unsupported action.")
    snapshot = plan["snapshot"]
    torrent = find_torrent(str(snapshot["id"]))
    current = plan_snapshot(torrent, plan["mode"])
    validate_cleanup_plan(torrent, plan["mode"], current)
    if digest(current) != plan.get("digest"):
        raise CleanupError("Torrent files changed after planning. Inspect and create a new plan.")

    mode = plan["mode"]
    if mode == "remove-job":
        stop_and_remove(torrent["id"])
        result = "Transmission job removed; payload left on disk."
        for path in payload_paths(torrent):
            if path.exists():
                result += f"\nRetained {path}. Review with media-cleanup leftovers before planning deletion."
    elif mode == "archive":
        require_writable([Path(snapshot["source"])])
        stop_and_remove(torrent["id"])
        delete_manual_source(Path(snapshot["source"]))
        result = "Transmission job and verified manual source removed; Jellyfin library retained."
    elif mode == "purge":
        bundle = purge_to_quarantine(torrent, snapshot)
        result = f"Transmission job and library media moved to quarantine: {bundle.name}"
    elif mode == "delete":
        delete_permanently(torrent, snapshot)
        result = "Transmission job and all planned media paths permanently deleted."
    else:
        raise CleanupError("The saved cleanup mode is invalid.")
    PLAN_FILE.unlink(missing_ok=True)
    emit_event(f"Media cleanup complete: {snapshot['name']} — {result}")
    print(result)


def trash_bundles():
    if not TRASH_ROOT.exists():
        return []
    return sorted(
        [path for path in TRASH_ROOT.iterdir() if path.is_dir() and not path.is_symlink()],
        key=lambda path: path.name,
    )


def trash_snapshot(bundle):
    files = regular_files(bundle)
    return {
        "bundle": bundle.name,
        "files": [
            {
                "device": (stat := path.stat()).st_dev,
                "inode": stat.st_ino,
                "mtimeNs": stat.st_mtime_ns,
                "path": str(path),
                "size": stat.st_size,
            }
            for path in files
        ],
    }


def show_trash():
    bundles = trash_bundles()
    if not bundles:
        print("Media cleanup quarantine is empty.")
        return
    for number, bundle in enumerate(bundles, 1):
        snapshot = trash_snapshot(bundle)
        unique = {(item["device"], item["inode"]): item["size"] for item in snapshot["files"]}
        print(f"{number}. {bundle.name} files={len(snapshot['files'])} retained={readable_size(sum(unique.values()))}")


def find_bundle(name):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{12}", name):
        raise CleanupError("Use an exact quarantine bundle name from media-cleanup trash.")
    bundle = (TRASH_ROOT / name).resolve()
    if not bundle.is_relative_to(TRASH_ROOT) or not bundle.is_dir() or bundle.is_symlink():
        raise CleanupError("That quarantine bundle does not exist.")
    return bundle


def create_destroy_plan(name):
    bundle = find_bundle(name)
    snapshot = trash_snapshot(bundle)
    token = secrets.token_hex(4)
    save_plan({
        "action": "destroy-trash",
        "createdAt": int(time.time()),
        "digest": digest(snapshot),
        "snapshot": snapshot,
        "token": token,
    })
    unique = {(item["device"], item["inode"]): item["size"] for item in snapshot["files"]}
    print(f"Permanent deletion plan: {bundle.name}")
    print(f"Files: {len(snapshot['files'])}; retained bytes: {readable_size(sum(unique.values()))}")
    for item in snapshot["files"]:
        print(f"  DELETE {item['path']}")
    print(f"Plan expires in 30 minutes. Apply only after user confirmation: media-cleanup apply {token} --confirm")


def apply_destroy(plan):
    bundle = find_bundle(plan["snapshot"]["bundle"])
    current = trash_snapshot(bundle)
    if digest(current) != plan.get("digest"):
        raise CleanupError("Quarantine contents changed after planning. Create a new deletion plan.")
    name = bundle.name
    shutil.rmtree(bundle)
    emit_event(f"Media cleanup quarantine permanently deleted: {name}")
    print(f"Permanently deleted quarantine bundle: {name}")


def self_test():
    assert readable_size(1024) == "1.0 KiB"
    assert digest({"b": 2, "a": 1}) == digest({"a": 1, "b": 2})
    assert STATUS[6] == "seeding"
    print("Media cleanup unit tests passed.")


def cancel_plan(token=None):
    if PLAN_FILE.exists():
        plan = json.loads(PLAN_FILE.read_text())
        if (token or plan["action"] == "series-delete") and token != plan["token"]:
            raise CleanupError("Use the exact pending token to cancel this series plan.")
        PLAN_FILE.unlink()
        print("Cancelled the pending media cleanup plan.")
    else:
        print("No media cleanup plan is pending.")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list", help="list current Transmission media")
    subparsers.add_parser("leftovers", help="review manual and incomplete payloads without a job")
    plan = subparsers.add_parser("plan", help="create a guarded cleanup plan")
    plan.add_argument("reference", help="Transmission ID or torrent hash prefix")
    plan.add_argument(
        "--mode",
        choices=("remove-job", "archive", "delete"),
        default="delete",
        help="cleanup mode (default: delete permanently)",
    )
    series = subparsers.add_parser("plan-series", help="preview permanent deletion for an exact Sonarr series")
    series.add_argument("title")
    series.add_argument("year", type=int)
    status = subparsers.add_parser("series-status", help="inspect a series deletion journal (default latest)")
    status.add_argument("reference", nargs="?")
    path_delete = subparsers.add_parser("plan-path", help="plan permanent deletion of exact managed-media paths without a Transmission job")
    path_delete.add_argument("path", nargs="+", help="absolute path below a managed library, manual, or incomplete root")
    apply = subparsers.add_parser("apply", allow_abbrev=False, help="apply the current confirmed plan")
    apply.add_argument("token")
    apply.add_argument("--confirm", action="store_true", required=True)
    subparsers.add_parser("cancel", help="cancel the current pending plan").add_argument("token", nargs="?")
    subparsers.add_parser("trash", help="list recoverable quarantine bundles")
    destroy = subparsers.add_parser("plan-destroy", help="plan permanent quarantine deletion")
    destroy.add_argument("bundle")
    subparsers.add_parser("self-test")
    return parser.parse_args()


def main():
    require_root()
    args = parse_args()
    if args.command == "list":
        show_list()
    elif args.command == "leftovers":
        show_leftovers()
    elif args.command == "plan":
        create_plan(args.reference, args.mode)
    elif args.command == "plan-series":
        create_series_plan(args.title, args.year)
    elif args.command == "series-status":
        series_status(args.reference)
    elif args.command == "plan-path":
        create_path_delete_plan(args.path)
    elif args.command == "apply":
        apply_plan(args.token)
    elif args.command == "cancel":
        cancel_plan(args.token)
    elif args.command == "trash":
        show_trash()
    elif args.command == "plan-destroy":
        create_destroy_plan(args.bundle)
    elif args.command == "self-test":
        self_test()


if __name__ == "__main__":
    try:
        main()
    except (CleanupError, OSError, ValueError) as error:
        print(f"media-cleanup: {error}", file=sys.stderr)
        raise SystemExit(2)
