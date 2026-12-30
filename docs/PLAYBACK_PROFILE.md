# Playback library attribution (issue #1, local candidate)

## Queue semantics

An established non-empty queue retains its private `PlayerQueueData.userid` on
Add, Play next and tail-only replacement. Default enqueue options are resolved
before choosing the profile. Autoplay continues to use that profile. With
**Player Queues → Playback → Library Guard** off (the default on new installs
and upgrades), finite additions use MA's native requester permissions and
per-item playback attribution. Dynamic sources are still checked for the owner.

A successful explicit Play/Replace or first enqueue onto an empty queue establishes
fresh attribution. A trusted anonymous start records a known shared context.
Unattributed old caches stay unknown; clearing an actual queue removes attribution.
The optional `playback_profile_known` cache field is backward compatible and is not
part of the public `PlayerQueue` model.

With Library Guard enabled, additions play under the retained profile.
Resolution uses the intersection of the requester and playback profile's provider
instances. Domain aliases bind to a permitted concrete instance before lookup.
Authoritative source metadata and expanded leaves are checked, and playback
mappings are constrained on copies rather than mutating cached metadata. The
resolution context does not grant the caller another user's role or impersonation
scope. The built-in endless-mix plugin is a virtual container: its seed and generated
tracks are checked, not treated as an additional user provider account.

Permission failures reject the entire batch. Empty or timed-out resolutions do not
change ownership, seeds, sources, history or playback items. Dynamic pool resolution
is staged against isolated queue/deque state before commit; additions preserve
existing entries rather than replacing their tail. Container history is credited
only after validation and successful enqueue.

The commit guard restores in-memory queue/profile metadata on an exception. It
cannot undo an audio command already sent to a physical device, reconstruct released
audio buffers or prove that a speaker resumed after a transport failure. Uncertain
device outcomes must not be automatically retried.

## Viewer-authorized display

`player_queues/playback_profile` requires `queues.read` and the existing player
permission check. It returns only `status` and `display_name`:

| Status | Meaning |
| --- | --- |
| `named` | Owner's explicit display name, visible to self or existing `users.read` viewers |
| `private` | Account attribution exists but this viewer cannot read the name |
| `shared` | Confirmed anonymous attribution |
| `unknown` | Legacy/missing attribution, missing display name or a changed read context |
| `external` | The queue is not the active playback source |
| `empty` | No queued items; no stale name is returned |

There is no username fallback; email-like display names and the internal user ID
are not returned. Names/IDs are never added to queue events. The frontend shares
one authorized read between mini-player and expanded Now Playing and invalidates
names on queue/player/viewer/source/connection changes. Denied reads and late
responses cannot retain a previous profile name. Names are rendered as text.

## Scope and acceptance

No speaker routing, provider configuration, permission settings or issue #2
stable/security upgrade is included. The frontend remains on `2.17.297.post4`
with a reproducible source patch and local wheel in the existing app project.
The cumulative `.12` package receives exact guarded edits, not replacement copies
of controllers that would erase the packaged-only chapter/Alexa/alarm fixes.

Speaker transfer is a separate pre-existing gap: `transfer_queue` copies items
and settings but does not assign source attribution to the target queue. This
candidate does not fix that behavior.

This is development-only until separately approved for normal release-build
wiring, commit/push, publication and deployment. Local mocks, metadata rollback
tests and a built wheel do not establish physical Android/speaker acceptance.
