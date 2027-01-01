---
name: media-operations
description: Use when coordinating multi-step media lifecycle changes.
---

# Media Operations

Use for requests that affect a media collection, season, episode set, torrent queue, or managed library and require coordination across multiple records or services. Pair with the specialized media skill for the destructive or provider-specific operation; this skill governs orchestration, scope, sequencing, and verification.

## Core workflow

1. Identify the requested scope precisely: title, season, episode range, quality/release, and whether the request means permanent deletion, job removal, or unseeding while retaining library media.
2. Inspect the live queue and managed library. Treat separately listed jobs as separate candidates; do not assume one torrent represents the whole season. For a download status request, read the current queue and report progress, state, and ETA if available; if idle with no ETA, say so without assuming the cause. If a previously requested download has completed, also check organization and continue any pending subtitle verification rather than treating download completion as completion of the whole request.
3. For requests combining a media download with captions/subtitles, split work by readiness: inspect existing organized movies or episodes now; after new media is downloaded and organized, inspect its embedded tracks and sidecars, then source and verify any missing subtitles against the exact release. Treat release-name claims such as `ESubs` as unverified until the files are inspected. If the download is still in progress, report subtitle verification as pending; do not promise automatic verification or subtitle installation unless an actual follow-up mechanism performs it. A download/organizer watcher alone does not verify subtitle tracks.
4. For multi-season queue requests, search and present one season at a time, then queue the user's selected result immediately before running another search. Search result selections can expire when later searches replace the active result set; if they expire, refresh that season's search and obtain a fresh selection before queueing.
5. For permanent deletion of one whole series, follow `references/multi-job-cleanup.md` and the `media-cleanup` skill. Check `sudo media-cleanup --help` for installed batch support. Use one `sudo media-cleanup plan-series "Exact title" YEAR` preview for all matching seasons and standalone episode jobs. Present every target and consequence. Obtain one explicit confirmation for the entire current plan. Apply once using its private token.
6. For other cleanup scopes, or if the installed tool supports only single jobs, identify every matching job including separate episodes. Use the matching guarded single-job or exact-path plan. Process these plans sequentially. Confirm each exact plan before applying it. Never reuse an earlier approval or keep multiple tokens. Never use a series plan for a subset or combine unrelated titles.
7. Check writable paths through the guarded tool. Never remount the host or gateway. Report the blocked path and check the host allowlist.
8. Verify the queue, exact paths, manager state and neighboring titles after every operation. For a failed or interrupted batch, check `sudo media-cleanup series-status BATCH`. Report completed, uncertain and unattempted work separately. Never retry a partial approval.

## Safety rules

- Confirmation covers only the exact guarded plan displayed, whether for one job or a batch. The initial request never counts as approval. After expiry, invalidation or regeneration, show the new effect and obtain fresh confirmation.
- Never continue with a different ID when a planned ID disappears; re-inspect and reconcile scope.
- Preserve identifiers and paths exactly as reported by the management CLI.
- Do not claim reclaimed space, deletion, or queue removal until read-back verification succeeds.
- Never bypass the locked wrapper, VPN isolation, or confirmation gate. Never use raw filesystem, Transmission or Arr deletion commands.
