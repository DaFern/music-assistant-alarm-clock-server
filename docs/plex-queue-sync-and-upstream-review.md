# Plex queue synchronization and upstream review — 2026-11-28

The later [stable 2.10.14 integration report](2.10.14-integration.md) supersedes
the pending-integration status below on the integration branch only.

## Scope and deployment

This branch contains a queue synchronization repair and a read-only upstream
integration assessment. It does not update the deployed app, its image pin, or
the server deployment branch. The live app was last verified as
`2.10.12-alarmclock.10`, with server source
`afbf2fa71225f7100727233d17b5d0cd14750c7c`.

## Queue synchronization findings

Two startup queue creation sequences failed when the follow-up
`GET /playQueues/{id}` returned HTTP 404. Other queues succeeded. This identifies
a queue lookup failure, not a missing library file or a general Plex outage.

The source had two independently demonstrable problems:

1. Per-player advertised identities were not used for queue create/read/ownership
   requests. These requests used the provider's shared PlexServer identity.
2. Creation errors were swallowed after partially installing queue identifiers.
   Callers then remembered the MA queue as synchronized even after failure.

Plex's [official API reference](https://developer.plex.tv/pms/) describes a play
queue as belonging to a device, identifies clients with
`X-Plex-Client-Identifier`, and documents ownership transfer with `own=1`.
Concurrent queue replacement under a shared client identity is a plausible
explanation for the live 404s, **not a confirmed diagnosis of this Plex server**.
The regression fake explicitly models one audio queue per client; it is not a
recording or proof of the actual server's behavior.

### Repair

- Use a per-player request adapter for queue POST/GET/ownership operations,
  preserving the source's authenticated connection and profile-scoped token.
  Shared headers, authentication and sessions are not mutated.
- Commit queue IDs and item mappings only after creation and required window
  retrieval succeed. Failed attempts clear stale queue context.
- Record only the successfully requested snapshot. Failed attempts remain eligible
  on a later queue update event; there is no timer/retry loop or owner-token fallback.
- Serialize initial/event/shuffle synchronization per player so duplicate events
  cannot race to replace its queue.
- Do not create a partial mirror if resolving a Plex track fails. Mixed-source
  queues retain the original MA position for Plex item mappings.
- Include player identity and exception class in failure messages, but omit raw
  Plex exception text, which can include URLs containing credentials.

### Acceptance still required

After an independently approved build/deployment, verify concurrent startup on
multiple players, a queue longer than the initial Plex response window, Plexamp
Up Next / skip / reorder / shuffle, source permission failures, and recovery on a
subsequent queue update. Recheck the startup 404s rather than assuming they are
eliminated. Do not run audible tests or restart MA without approval.

### Validation

- 844 tests passed across `tests/providers/plex_connect`, `tests/providers/plex`
  and `tests/controllers/player_queues`.
- Plex Connect lint, format and targeted mypy checks (including the new tests)
  passed.
- Full-project mypy retained exactly the same 135 diagnostics as untouched
  deployed source. The private-method ordering check likewise retained the
  same 26 pre-existing controller diagnostics.
- Full pre-commit was run in an isolated validation worktree to contain automatic
  formatting/generation. The remaining failures were those two unchanged baseline
  checks; no unrelated baseline changes were folded into this repair.
- These are offline source/regression checks, not an image build or live Plex
  acceptance. Existing alarm controller/stream patches were not modified.

## Upstream comparison

Pinned references used for this review:

| Component | Fork/reference | Upstream target |
| --- | --- | --- |
| Server base | `2.10.12`, `6ab5bfa63f02d0daa237d342097a42feae5c5aae` | `2.10.14`, `a7af18f396439d2557a64c4d192b06c8ea56e6d7` |
| Server deployment | `afbf2fa71225f7100727233d17b5d0cd14750c7c` | Same stable target |
| App main | `cb2169d0d02f519245e1e5139e2ddab55dc58c6f` | `b5943217d5590fab979a152b037725e482155736` |
| App common ancestor | `7984738ef989511745b623bd5225dc2dd889342d` | `music-assistant/home-assistant-addon:main` |

The server has 74 upstream commits since the 2.10.12 common ancestor and nine
fork-side commits at the deployed source. The app comparison has 23 upstream
commits and 16 fork-side commits. These are ancestry counts, not 74 or 23
independent bug fixes.

### Worth taking from stable 2.10.13 / 2.10.14

- Playback resumes at its previous position after a lost speaker connection
  (#7878), queue correctness after Next (#7955), and next-track race handling
  (#8101).
- Cast-session ownership (#7811), Cast dropout prevention (#8014), keeping a
  group playing after a member fails (#8019), and short Sendspin/Cast sounds
  (#8119).
- AirPlay stream restart, metadata, group/announcement and takeover fixes, plus
  `airplay-cli` updates through v0.5.19.
- Saved playlists shared across provider instances (#7774) and restarting fully
  played audiobook/podcast items at the beginning (#7772).
- Security/hardening: OAuth return URL validation (#7759), initial setup timeout
  (#7410), safe playlist artwork deletion (#7781), and masking tokens in failed
  image fetch warnings (#7855).
- Plex setup connection-error reporting (#7957), which needs to be reconciled
  with the fork's new profile reauthorization handling.
- Updated aiohttp, certifi, Pillow and frontend dependencies. These must come
  from a rebuilt/verified base image, not a Python-source-only overlay.

None of the 74 upstream commits modifies `plex_connect`. Updating upstream alone
therefore does not supply this queue-sync repair or replace the fork's profile
implementation.

### Conflicts and build implications

A non-mutating `git merge-tree --write-tree --name-only` of deployed source
`afbf2fa` with stable `a7af18f` reported two textual conflicts:

- `music_assistant/providers/plex/setup_flow.py`: upstream connection errors
  versus the fork's fail-closed managed-profile exceptions.
- `music_assistant/translations/en.json`: regenerate/reconcile translations
  without losing profile strings.

The alarm-bearing queue controller and stream audio files auto-merge textually,
but that is **not** behavioral verification. Both change upstream; the app's
Alexa-recovery installers currently require their exact 2.10.12 source hashes.
Those guards must be deliberately regenerated and tested against the merged
sources, never disabled.

The image pipeline also needs to move its immutable official base image and
`candidate/prepare.py` comparison base from 2.10.12 to verified 2.10.14, while
exporting the complete fork delta. Native amd64/arm64 checks must cover the
updated dependencies, AirPlay binary and image entrypoint changes (including
`tini`), not just Python file hashes.

The original app repository's 23 new commits are version/changelog updates for
stable, beta, dev and nightly, plus the separate Local Audio 0.3.0 app. They do
not alter our custom app directory. Blindly merging these manifests will not
upgrade the custom image and unnecessarily mixes unrelated apps into this
change.

### Recommendation

Prepare an isolated integration branch based on **stable 2.10.14**, not dev or
2.11 beta. Preserve and test the alarm controller, one-shot helper, Plex Connect,
managed-profile security and the new queue repair. Resolve the two known
conflicts, regenerate the guarded recovery/queue installers as required, and
publish a native-tested candidate image.

Only after reviewing that candidate should a separately approved app release,
fresh app backup and MA-only update take place. Upstream integration and live
deployment have **not** been performed by this review.
