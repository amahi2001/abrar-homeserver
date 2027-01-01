# Whole-series cleanup

1. Inspect all jobs with `sudo media-cleanup list`. Use the exact Sonarr title and premiere year. Check for season packs, separate episodes, other years, revivals and similarly named shows.
2. Verify series support with `sudo media-cleanup --help`. For permanent removal of one whole series run `sudo media-cleanup plan-series "Exact title" YEAR` once. Use the installed wrapper with its shared lock. Allow time for lock contention and file checks. If it times out, inspect the lock holder and process before retrying any operation.
3. Compare the preview against the full queue and the library. Stop on missing jobs, ambiguous ownership, unexpected hard links or a scope mismatch. Present the exact IDs, full hashes, names, source trees, organized links and subtitle targets. Attach a complete private path manifest for long lists. Keep the approval token private.
4. Explain that the tool will stop and remove those jobs, permanently unlink the listed files and rescan Sonarr. Other files and the series record remain. There is no undo. A failure can leave partial changes. Ask once for explicit approval of this precise preview. The initial request does not count.
5. On approval run `sudo media-cleanup apply TOKEN --confirm` once. On refusal use `sudo media-cleanup cancel TOKEN`. Never regenerate and apply under old approval. Expiry or changed scope requires a new preview and confirmation.
6. After execution inspect `sudo media-cleanup series-status BATCH`, the queue, listed paths, manager state and neighboring titles. Report only verified effects. Do not promise reclaimed space.

## Interrupted operations

If execution times out, first check whether the wrapper is still running. Never rerun apply or kill the lock holder. Use the batch identifier from the preview for `series-status` or omit it for the most recent execution. The root-only journal records the snapshot, intents, completed steps, removed jobs and rescan progress. An intent without verified completion might already have taken effect. Inspect the exact paths and hashes. Report completed, uncertain and unattempted work separately. Check Sonarr startup and rescan state. Resolve any orphaned paths through a fresh guarded plan and explicit confirmation. Never resume a partial batch automatically.

Never remount a filesystem, weaken the gateway sandbox, bypass VPN isolation or use direct deletion commands. Report a read-only path and consult the host allowlist. For a subset, unrelated jobs or an older installation without batch support, use the single-job flow in `media-cleanup`. Plan, preview, confirm, apply and verify each exact job before planning the next one. A new single-job plan invalidates the old token.
