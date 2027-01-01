#!/usr/bin/env python3
"""Safely search Prowlarr and queue selected results in VPN-isolated Transmission."""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import syslog
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

PROWLARR_CONFIG = Path("/var/lib/prowlarr/config.xml")
PROWLARR_API = "http://127.0.0.1:9696/api/v1"
PROWLARR_DOCKER_GATEWAY = "172.17.0.1:9696"
# Prowlarr definition names survive renames and re-adding an indexer.
QUICK_SOURCES = ("yts", "nyaasi", "Knaben", "TorrentsCSV", "rutor")
ARCHIVE = "internetarchive"
TRANSMISSION_DOWNLOAD_DIR = "/downloads/library/manual"
TEMP_TORRENT = "/tmp/media-queue.torrent"
WATCH_STATE = Path("/var/lib/media-queue/watch-state.json")
SEARCH_CACHE = Path("/var/lib/media-queue/search-cache.json")
ORGANIZER_EVENT_DIR = Path("/var/lib/media-queue/events")
AVAILABILITY_STATE = Path("/var/lib/media-queue/availability")
MOVIE_LIBRARY = Path("/srv/data/media/library/movies")
TRANSMISSION = [
    "docker", "exec", "transmission-vpn", "sh", "-ceu",
    'export TR_AUTH="$USER:$PASS"; exec transmission-remote 127.0.0.1:9091 --authenv "$@"',
    "--",
]


class QueueError(RuntimeError):
    pass


def command(args, *, quiet=False):
    completed = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, check=False)
    if completed.returncode != 0:
        raise QueueError("A protected media pipeline command failed.")
    return completed.stdout.strip() if quiet else completed.stdout


def require_root():
    if os.geteuid() != 0:
        raise QueueError("Run this command as: sudo media-queue …")


def prowlarr_key():
    try:
        contents = PROWLARR_CONFIG.read_text(encoding="utf-8")
    except OSError as error:
        raise QueueError("Cannot read the local Prowlarr configuration.") from error
    match = re.search(r"<ApiKey>([^<]+)</ApiKey>", contents)
    if not match:
        raise QueueError("Prowlarr API key is unavailable.")
    return match.group(1)


def api_get(path, query=None, *, timeout=45):
    url = f"{PROWLARR_API}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    request = Request(url, headers={
        "X-Api-Key": prowlarr_key(),
        # Make returned download URLs reachable from Transmission's Docker
        # namespace; this is private Docker bridge traffic, not a LAN service.
        "Host": PROWLARR_DOCKER_GATEWAY,
    })
    return api_request(request, timeout=timeout)


def api_request(request, *, timeout=45):
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except (HTTPException, OSError, ValueError) as error:
        raise QueueError("Prowlarr API is unavailable.") from error


def sync_indexers():
    tasks = [t for t in api_get("/system/task") if t["taskName"] == "ApplicationIndexerSync"]
    if len(tasks) != 1 or tasks[0]["interval"] != 360:
        raise QueueError("Check the Prowlarr sync schedule before waking the managers.")
    due = datetime.fromisoformat(tasks[0]["nextExecution"]).timestamp()
    if due - time.time() > 350 * 60:
        print("Prowlarr recently synchronized. No managers started.")
        return
    with ExitStack() as cleanup:
        for name in ("sonarr", "radarr"):
            state = command(["systemctl", "show", "-p", "ActiveState", "--value", name], quiet=True)
            if state == "inactive":
                cleanup.callback(command, ["media-library", "stop", name])
                command(["media-library", "start", name])
            elif state != "active":
                raise QueueError(f"{name} is not ready for indexer sync.")
        request = Request(f"{PROWLARR_API}/command", headers={
            "X-Api-Key": prowlarr_key(), "Content-Type": "application/json",
        }, data=b'{"name":"ApplicationIndexerSync"}')
        task = api_request(request)
        deadline = time.monotonic() + 240
        while task["status"] in ("queued", "started") and time.monotonic() < deadline:
            time.sleep(2)
            task = api_get(f"/command/{task['id']}")
        if task["status"] != "completed":
            raise QueueError("Prowlarr indexer sync did not complete.")
        print("Prowlarr indexer sync completed.")


def network_guardrails():
    health = command(["docker", "inspect", "-f", "{{.State.Health.Status}}", "gluetun"], quiet=True)
    if health != "healthy":
        raise QueueError("VPN guardrail failed: Gluetun is not healthy.")
    network_mode = command(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", "transmission-vpn"], quiet=True)
    if not network_mode.startswith("container:"):
        raise QueueError("VPN guardrail failed: Transmission is not sharing Gluetun's network namespace.")
    command([
        "docker", "exec", "gluetun", "sh", "-ceu",
        "test -d /sys/class/net/tun0 && iptables -S OUTPUT | grep -qx -- '-P OUTPUT DROP'",
    ])


def torrent_hash(item):
    """An absent or invalid hash is never proof of a duplicate."""
    value = item.get("infoHash") or ""
    magnet = item.get("magnetUrl") or ""
    if not isinstance(value, str):
        return None
    if not value and isinstance(magnet, str) and magnet.startswith("magnet:?"):
        topics = parse_qs(magnet[8:]).get("xt", [])
        value = next((t[9:] for t in topics if t.lower().startswith("urn:btih:")), "")
    if re.fullmatch(r"[0-9a-fA-F]{40}", value):
        return value.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", value):
        return base64.b32decode(value.upper()).hex()
    return None


def search_sources():
    try:
        indexers = api_get("/indexer", timeout=3)
        status = api_get("/indexerstatus", timeout=3)
        blocked = {s["indexerId"] for s in status if s.get("disabledTill")
                   and datetime.fromisoformat(s["disabledTill"]).timestamp() > time.time()}
        return {i["definitionName"]: i["id"] for i in indexers
                if i["enable"] and i["supportsSearch"] and i["protocol"] == "torrent"
                and isinstance(i["id"], int) and i["id"] > 0 and i["id"] not in blocked}
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise QueueError("Unexpected Prowlarr indexer status.") from error


def search_source(name, indexer_id, query, limit, deadline):
    start = time.monotonic()
    if start >= deadline:
        return None, 0
    try:
        # Omitting indexerIds would send the query to every enabled source.
        data = api_get("/search", {
            "query": query, "type": "search", "indexerIds": indexer_id,
            "limit": max(limit, 1), "offset": 0,
        }, timeout=deadline - start)
        if not isinstance(data, list) or any(not isinstance(row, dict) or
                                             row.get("indexerId") != indexer_id for row in data):
            raise QueueError("Unexpected Prowlarr search response.")
        # TorrentsCSV can return only a bare magnet GUID. Never follow an arbitrary GUID.
        if name == "TorrentsCSV":
            for row in data:
                if not row.get("downloadUrl") and not row.get("magnetUrl"):
                    digest = torrent_hash(row)
                    magnet = f"magnet:?xt=urn:btih:{digest}"
                    if digest and str(row.get("guid", "")).lower() == magnet:
                        row["magnetUrl"] = magnet
        rows = [r for r in data if r.get("protocol") == "torrent" and
                any(isinstance(r.get(k), str) and r[k] for k in ("downloadUrl", "magnetUrl"))]
    except QueueError:
        rows = None
    return rows, round((time.monotonic() - start) * 1000)


def seeded(item):
    return isinstance(item.get("seeders"), int) and item["seeders"] > 0


def english_audio_label(title):
    # A translated title or English subtitles say nothing about the audio track.
    return bool(re.search(r"(?i)\b(?:eng(?:lish)?[\W_]+(?:audio|dub(?:bed)?)|"
                          r"(?:audio|dub(?:bed)?)[\W_]+eng(?:lish)?)\b", title or ""))


def search_results(query, limit, *, deep=False):
    deadline = time.monotonic() + 40
    sources = search_sources()
    results, positions, failures = [], {}, []
    syslog.openlog("media-queue-search")
    names = (*QUICK_SOURCES, ARCHIVE)
    if not any(name in sources for name in names):
        raise QueueError("No search sources are currently available.")
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        quick_deadline = time.monotonic() + 6
        jobs = {n: pool.submit(search_source, n, sources[n], query, limit,
                               deadline if n == ARCHIVE else quick_deadline)
                for n in names if n in sources and (n != ARCHIVE or deep)}

        # Consume in source order so response timing never changes result numbers.
        for name in names:
            if name == ARCHIVE and not deep and any(map(seeded, results)):
                break
            if name not in sources:
                syslog.syslog(f"source={name} status=unavailable")
                if name == ARCHIVE:
                    print("Internet Archive unavailable. Quick results only.", file=sys.stderr)
                continue
            if name in jobs:
                rows, ms = jobs[name].result()
            else:
                rows, ms = search_source(name, sources[name], query, limit, deadline)
            if rows is None:
                failures.append(name)
                syslog.syslog(f"source={name} status=failed latency_ms={ms}")
                continue
            before = len(results)
            filtered = 0
            for item in rows:
                if name == "rutor":
                    labeled = english_audio_label(item.get("title"))
                    if not labeled and not deep:
                        filtered += 1
                        continue
                    item["audioHint"] = "English-labeled" if labeled else "unverified"
                key = torrent_hash(item)
                if key in positions:
                    slot = positions[key]
                    if seeded(item) and not seeded(results[slot]) and item.get("audioHint") != "unverified":
                        results[slot] = item
                    continue
                if key:
                    positions[key] = len(results)
                results.append(item)
            status = "ok" if rows else "empty"
            syslog.syslog(f"source={name} status={status} latency_ms={ms} "
                          f"usable={len(rows) - filtered} unique={len(results) - before} filtered={filtered}")
    if failures:
        message = "Search incomplete. Failed sources: " + ", ".join(failures)
        if not results:
            raise QueueError(message)
        print(message, file=sys.stderr)
    return results


def readable_size(value):
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "unknown"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "unknown"


def print_results(results, indices=None):
    if not results:
        print("No torrent results found.")
        return
    for number, result in enumerate(results, start=1):
        if indices is not None and number not in indices:
            continue
        print(
            f"{number}. {result.get('title', 'Untitled')}\n"
            f"   source={result.get('indexer', 'unknown')} "
            f"size={readable_size(result.get('size'))} "
            f"seeders={result.get('seeders', '?')} "
            f"leechers={result.get('leechers', '?')}"
            + (f" audio={result['audioHint']}" if result.get("audioHint") else "")
        )


def movie_matches(name, title, year):
    normalize = lambda value: re.sub(r"[\W_]+", " ", value.casefold()).strip()
    return any(normalize(name[:match.start()]) == normalize(title)
               for match in re.finditer(rf"(?<!\d){year}(?!\d)", name))


def movie_owned(title, year):
    network_guardrails()
    if any(movie_matches(item.get("name", ""), title, year)
           for item in transmission_torrents()):
        return True
    # A library folder alone is not proof: failed imports can leave empty folders.
    return any(folder.is_dir() and movie_matches(folder.name, title, year)
               and any(path.is_file() and path.suffix.lower() in
                       {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts"}
                       for path in folder.rglob("*"))
               for folder in MOVIE_LIBRARY.iterdir())


def check_availability(title, year, limit):
    if movie_owned(title, year):
        return
    query = f"{title} {year}"
    state_file = AVAILABILITY_STATE / (hashlib.sha256(query.encode()).hexdigest() + ".json")
    try:
        seen = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(seen, list):
            raise ValueError("expected a list")
    except FileNotFoundError:
        seen = []
    except (OSError, ValueError) as error:
        raise QueueError("Cannot read availability history; refusing to repeat alerts.") from error
    results = search_results(query, limit, deep=True)
    qualifying = []
    for number, result in enumerate(results, start=1):
        name = result.get("title", "")
        resolution = re.search(r"(?i)(?<!\d)(2160|1440|1080)p\b", name)
        if (result.get("audioHint") == "unverified" or not movie_matches(name, title, year) or not resolution
                or re.search(r"(?i)\b(?:cam|camrip|hdcam|telesync)\b", name)):
            continue
        size = result.get("size")
        if not isinstance(size, (int, float)) or size <= 0:
            continue
        if resolution[1] == "2160" and size >= 25 * 1024 ** 3:
            continue
        identity = [result.get("indexer", "unknown"), name]
        if identity not in seen:
            qualifying.append((number, int(resolution[1]), result, identity))
    if not qualifying:
        return
    # Recheck after the indexer request in case the movie was queued meanwhile.
    if movie_owned(title, year):
        return
    cache_search_results(query, results)
    preferred = min(qualifying, key=lambda item: (
        -item[1], "yts" not in (item[2].get("indexer", "") + item[2]["title"]).lower(),
        -(item[2].get("seeders") or 0), item[2]["size"],
    ))
    print(f"New qualifying releases: {title} ({year})")
    print(f"Recommended result: {preferred[0]}")
    print_results(results, {item[0] for item in qualifying})
    print(f'Nothing queued. Reply with a result number for "{query}"; expired results require a fresh search.')
    sys.stdout.flush()
    save_private_json(state_file, seen + [item[3] for item in qualifying])


def save_private_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def cache_search_results(query, results):
    # Download URLs are intentionally retained only in this root-owned cache so
    # result numbers remain stable between the search and the user's selection.
    save_private_json(SEARCH_CACHE, {
        "query": query,
        "created_at": time.time(),
        "results": results,
    })


def selected_results(query, indices):
    try:
        cached = json.loads(SEARCH_CACHE.read_text(encoding="utf-8"))
        created_at = float(cached["created_at"])
        results = cached["results"]
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise QueueError("Search first, then choose the displayed result numbers.") from error
    if cached.get("query") != query or time.time() - created_at > 30 * 60 or not isinstance(results, list):
        raise QueueError("Those search results have expired. Search again and choose displayed result numbers.")
    invalid = [str(index) for index in indices if index < 1 or index > len(results)]
    if invalid:
        raise QueueError(
            "These result numbers are no longer available: " + ", ".join(invalid) + ". Search again and choose displayed numbers."
        )
    # Preserve the user's order while avoiding an accidental duplicate queue.
    seen = set()
    return [results[index - 1] for index in indices if not (index in seen or seen.add(index))]


def validate_download_url(value):
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.netloc != PROWLARR_DOCKER_GATEWAY:
        raise QueueError("Prowlarr did not return a private Docker-bridge download URL.")


def normalize_prowlarr_download_url(value):
    # Prowlarr may return localhost in magnetUrl; Transmission reaches it
    # through the Docker bridge gateway inside the protected namespace.
    if value.startswith("http://127.0.0.1:9696"):
        value = "http://" + PROWLARR_DOCKER_GATEWAY + value[len("http://127.0.0.1:9696"): ]
    validate_download_url(value)
    return value


def validate_magnet_uri(value):
    parsed = urlparse(value)
    if parsed.scheme != "magnet" or not re.search(r"(?:^|&)xt=urn%3Abtih%3A|(?:^|&)xt=urn:btih:", parsed.query, re.IGNORECASE):
        raise QueueError("Prowlarr returned an invalid magnet link.")


def magnet_from_download_redirect(download_url):
    """Resolve a Prowlarr magnet redirect from inside Gluetun.

    BusyBox wget follows redirects automatically and cannot directly add a
    magnet URI. Its response headers still contain the Location value, which
    we capture without ever exposing it to the caller or logs.
    """
    completed = subprocess.run([
        "docker", "exec", "-e", f"MEDIA_QUEUE_DOWNLOAD_URL={download_url}",
        "transmission-vpn", "sh", "-ceu",
        'wget -S --timeout=30 --tries=1 -O /dev/null "$MEDIA_QUEUE_DOWNLOAD_URL"',
    ], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    match = re.search(r"(?mi)^\s*Location:\s*(magnet:\?\S+)\s*$", completed.stderr)
    if not match:
        return None
    magnet = match.group(1)
    validate_magnet_uri(magnet)
    return magnet


def transmission_torrents():
    raw = command(TRANSMISSION + ["--json", "--list"], quiet=True)
    try:
        torrents = json.loads(raw)["result"]["torrents"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise QueueError("Transmission returned an unexpected queue response.") from error
    if not isinstance(torrents, list):
        raise QueueError("Transmission returned an unexpected queue response.")
    return torrents


def load_watch_state():
    try:
        state = json.loads(WATCH_STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"watched": {}, "pipeline": "healthy"}
    except (OSError, json.JSONDecodeError):
        return {"watched": {}, "pipeline": "healthy"}
    if not isinstance(state, dict):
        return {"watched": {}, "pipeline": "healthy"}
    state.setdefault("watched", {})
    state.setdefault("pipeline", "healthy")
    if not isinstance(state["watched"], dict):
        state["watched"] = {}
    return state


def save_watch_state(state):
    save_private_json(WATCH_STATE, state)


def record_watched_torrents(before_ids, results):
    after = transmission_torrents()
    new_torrents = [torrent for torrent in after if torrent.get("id") not in before_ids]
    if not new_torrents:
        return 0
    state = load_watch_state()
    for torrent in new_torrents:
        torrent_id = str(torrent["id"])
        state["watched"][torrent_id] = {
            "name": torrent.get("name", "queued media"),
            "state": None,
        }
    save_watch_state(state)
    return len(new_torrents)


def selected_source(result):
    if result.get("downloadUrl"):
        validate_download_url(result["downloadUrl"])
        return result["downloadUrl"]
    magnet = result.get("magnetUrl")
    if not magnet:
        raise QueueError("The selected indexer did not provide a usable torrent or magnet link.")
    if not magnet.startswith("magnet:"):
        return normalize_prowlarr_download_url(magnet)
    # Pass only the validated hash to Transmission, never arbitrary magnet parameters.
    digest = torrent_hash({"magnetUrl": magnet})
    if not digest or digest != torrent_hash(result):
        raise QueueError("Invalid or mismatched magnet hash.")
    return f"magnet:?xt=urn:btih:{digest}"


def fetch_descriptor(download_url):
    descriptor = subprocess.run([
        "docker", "exec", "-e", f"MEDIA_QUEUE_DOWNLOAD_URL={download_url}",
        "transmission-vpn", "sh", "-ceu",
        f"umask 077; rm -f {TEMP_TORRENT}; "
        f"wget -q --timeout=30 --tries=1 -O {TEMP_TORRENT} \"$MEDIA_QUEUE_DOWNLOAD_URL\"; "
        f"test -s {TEMP_TORRENT}",
    ], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if descriptor.returncode == 0:
        return TEMP_TORRENT
    # Some Prowlarr downloads redirect to a magnet inside Gluetun.
    magnet = magnet_from_download_redirect(download_url)
    if not magnet:
        raise QueueError("The selected indexer did not provide a usable torrent or magnet link.")
    return magnet


def queue_results(results, dry_run):
    network_guardrails()
    sources = [selected_source(result) for result in results]
    if dry_run:
        for result in results:
            print(f"Guardrails passed. Would queue: {result.get('title', 'selected result')}")
        return
    before_ids = {torrent.get("id") for torrent in transmission_torrents()}
    try:
        for source in sources:
            add_source = source if source.startswith("magnet:") else fetch_descriptor(source)
            command(TRANSMISSION + [
                "--add", add_source, "--download-dir", TRANSMISSION_DOWNLOAD_DIR,
                "--no-start-paused",
            ])
    finally:
        subprocess.run(["docker", "exec", "transmission-vpn", "rm", "-f", TEMP_TORRENT],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    watched = record_watched_torrents(before_ids, results)
    for result in results:
        print(f"Queued through VPN-isolated Transmission: {result.get('title', 'selected result')}")
    print("Final location: /srv/data/media/library/manual")
    print("After completion, the automatic organizer will publish recognized media to Jellyfin.")
    if watched:
        print(f"Watching {watched} newly queued item(s) for paused, no-peer, failed, and completed states.")


def torrent_state(torrent):
    if torrent.get("error") or torrent.get("error_string"):
        return "failed"
    status = torrent.get("status")
    left = torrent.get("left_until_done", 1)
    if left == 0 and status in (5, 6):
        return "completed"
    if status == 0:
        if left and not torrent.get("peers_sending_to_us"):
            return "paused-no-peers"
        return "paused"
    if status == 3 or (status == 4 and not torrent.get("rate_download") and not torrent.get("peers_sending_to_us")):
        return "waiting-for-peers"
    if status == 4:
        return "downloading"
    if status in (1, 2):
        return "checking"
    return "queued"


def watch_message(name, state, torrent):
    if state == "completed":
        return f"Media download finished: {name}. Organization and Jellyfin indexing are still being checked; wait for the Ready in Jellyfin alert."
    if state == "paused":
        return f"Media download paused before completion: {name}"
    if state == "paused-no-peers":
        return f"Media download paused before completion with no connected peers: {name}"
    if state == "waiting-for-peers":
        return f"Media download is waiting for peers (no active download peers): {name}"
    if state == "failed":
        detail = torrent.get("error_string") or "Transmission reported an error"
        return f"Media download failed: {name} — {detail}"
    return f"Media download resumed: {name}"


def read_organizer_events():
    messages = []
    pending = []
    try:
        events = sorted(ORGANIZER_EVENT_DIR.glob("*.json"))
    except OSError:
        return messages, pending
    for event in events:
        try:
            data = json.loads(event.read_text(encoding="utf-8"))
            message = data.get("message") if isinstance(data, dict) else None
            if not isinstance(message, str) or not message.strip():
                raise ValueError("missing event message")
            messages.append(message)
            pending.append(event)
        except (OSError, ValueError):
            messages.append(
                f"Media organizer event needs inspection: {event.name}. "
                "Ask Hermes to inspect the event file; it has been preserved for recovery."
            )
    return messages, pending


def deliver_watch_messages(state, messages, pending):
    save_watch_state(state)
    # Hand the events to Hermes cron before acknowledging local consumption.
    # A failed poll or stdout write must not silently delete a review request.
    # Cron's later Telegram delivery has no acknowledgement back to this CLI;
    # unresolved reviews therefore also have organizer reminders.
    print("\n".join(messages), flush=True)
    for event in pending:
        try:
            event.unlink()
        except OSError:
            pass


def watch_downloads():
    state = load_watch_state()
    messages, pending = read_organizer_events()
    failure_context = "VPN guardrail"
    try:
        network_guardrails()
        failure_context = "Transmission polling failure"
        torrents = {str(torrent.get("id")): torrent for torrent in transmission_torrents()}
    except QueueError as error:
        detail = f"{failure_context}: {error}"
        if state.get("pipeline") != "failed" or state.get("pipelineError") != detail:
            messages.append(f"Media download watcher stopped by a {detail}")
        state["pipeline"] = "failed"
        state["pipelineError"] = detail
        deliver_watch_messages(state, messages, pending)
        return
    recovered = state.get("pipeline") == "failed"
    state["pipeline"] = "healthy"
    state.pop("pipelineError", None)
    if recovered:
        messages.append("Media download watcher restored its protected connection.")
    now = time.time()
    for torrent_id, torrent in torrents.items():
        if torrent_id in state["watched"]:
            continue
        current = torrent_state(torrent)
        recently_added = now - float(torrent.get("added_date", 0)) < 30 * 60
        state["watched"][torrent_id] = {
            "name": torrent.get("name", "queued media"),
            # Notify when a manually added torrent completes between polls, but
            # silently baseline older torrents that predate this watcher.
            "state": None if recently_added else current,
        }
    alert_states = {"completed", "paused", "paused-no-peers", "waiting-for-peers", "failed"}
    for torrent_id, watched in list(state["watched"].items()):
        torrent = torrents.get(torrent_id)
        previous = watched.get("state")
        name = watched.get("name", "queued media")
        if torrent is None:
            if previous not in ("completed", "removed"):
                messages.append(f"Media download was removed before completion: {name}")
            watched["state"] = "removed"
            continue
        current = torrent_state(torrent)
        if previous is None:
            if current in alert_states:
                messages.append(watch_message(name, current, torrent))
        elif current != previous:
            if current in alert_states:
                messages.append(watch_message(name, current, torrent))
            elif previous in {"paused", "paused-no-peers", "waiting-for-peers", "failed"} and current in {"downloading", "checking", "queued"}:
                messages.append(watch_message(name, "resumed", torrent))
        watched["state"] = current
    deliver_watch_messages(state, messages, pending)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("health", help="verify VPN and Transmission isolation")
    subparsers.add_parser("status", help="show the Transmission queue")
    subparsers.add_parser("sync-indexers", help="run scheduled Prowlarr sync with sleeping managers")
    search = subparsers.add_parser("search", help="search configured Prowlarr indexers")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--deep", action="store_true", help="include Internet Archive even when quick results have seeders")
    availability = subparsers.add_parser("availability", help="notify only for new releases of a missing movie; silent if queued or owned")
    availability.add_argument("title")
    availability.add_argument("--year", required=True, type=int, choices=range(1900, 2101), metavar="YYYY")
    availability.add_argument("--limit", type=int, default=10)
    queue = subparsers.add_parser("queue", help="queue selected current search results")
    queue.add_argument("--query", required=True)
    queue.add_argument("--index", type=int, nargs="+", required=True)
    queue.add_argument("--confirm", action="store_true", help="required after the user selects displayed result numbers")
    queue.add_argument("--dry-run", action="store_true", help="validate without queueing")
    subparsers.add_parser(
        "watch",
        help="emit changed states for all Transmission items and organizer events",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    require_root()
    if args.command == "health":
        network_guardrails()
        print("VPN guardrails passed: Gluetun healthy, kill switch active, Transmission isolated.")
    elif args.command == "sync-indexers":
        sync_indexers()
    elif args.command == "status":
        network_guardrails()
        print(command(TRANSMISSION + ["--list"]), end="")
    elif args.command == "search":
        results = search_results(args.query, args.limit, deep=args.deep)
        cache_search_results(args.query, results)
        print_results(results)
    elif args.command == "availability":
        check_availability(args.title, args.year, args.limit)
    elif args.command == "queue":
        if not args.confirm:
            raise QueueError("Queueing requires --confirm after the user selects displayed result numbers.")
        queue_results(selected_results(args.query, args.index), args.dry_run)
    elif args.command == "watch":
        watch_downloads()


if __name__ == "__main__":
    try:
        main()
    except QueueError as error:
        print(f"media-queue: {error}", file=sys.stderr)
        raise SystemExit(2)
