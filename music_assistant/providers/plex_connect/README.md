# Plex Connect

Each Plex Connect instance advertises one Music Assistant player as a Plex Companion
receiver. Linking it to plex.tv helps clients discover it. Linking does not sign a
controller in or give it access to a music library.

## Library Guard and trusted speakers

**Anyone who can reach a compatible receiver can see what's playing and control
the active Plex queue, including private music.** There is no network or IP
allowlist. This applies by default on both new installations and upgrades,
including upgrades from releases with a per-speaker trust switch.

| Player Queues → Playback → Library Guard | Plex Connect → Trusted speaker | Private Plexamp handoff |
| --- | --- | --- |
| Off or unset | Either | Stock-style queue and playback controls |
| On | Off or unset | Authenticated controls only |
| On | On | Stock-style queue and playback controls |

An administrator can enable **Library Guard** globally, then enable **Trusted
speaker** only for individual ungrouped players that should keep shared controls.
Start a fresh authenticated handoff after enabling sharing. To withdraw it, turn
on Library Guard and leave the speaker untrusted. The next request checks both
settings. Stock Plexamp needs no companion app.

Library Guard also governs the additional queue-owner catalogue checks across
Music Assistant clients. It is independent of Family Guard, source permissions,
parental restrictions and seasonal Autoplay settings.

### What a caller without credentials can do

- Poll for the current title, Plex server address and identifier, metadata key,
  state, timing, controls, queue ID, version, container and current item ID.
  Plexamp uses its own Plex access to fetch the queue and artwork. The response
  does not include server credentials, audio URLs or listening history.
- Pause, unpause a retained stream, stop, or seek within the current playing track
  at whole-second precision. Stopping ends shared access.
- Step back or forward within a track, skip to an adjacent track, or select an
  unambiguous existing entry by Plex queue item ID or exact metadata key. The
  receiver never looks up a new selection from a shared skip request.
- Set the speaker volume, repeat mode or shuffle state.

The shared path does not allow browsing, playing a new selection, queue creation,
refresh or editing the membership, changing playback source, grouping or transfer.
Subscriptions do not inherit private poll access. The normal
rules for explicitly whole-home sources and authenticated controls still apply.

### Authorization and lifetime

A verified handoff establishes the queue owner and exact server, section, source
instance and recording for each accepted entry. A verified refresh can retain a
matching queue's existing entries. A successful reverse sync can reorder verified
items and extend an existing queue with MA-marked Autoplay picks checked against
the same account and PMS sections. While the new tail awaits synchronization,
the original queue remains available; shared skips cannot select the new tracks
until the mirror succeeds. A manual addition cannot extend the grant.
A Music Assistant queue or a reverse sync alone cannot establish a grant.
A player link, cookie, connection, controller identifier
or previous listener never identifies the caller. Invalid or conflicting credentials
do not fall back to sharing.

Each shared operation rechecks the player, active session, ordered queue, owner,
permissions, source and applicable content restrictions under the receiver and
playback locks. The caller stays anonymous. Playback history and progress stay
with the original listener. Grouped, hidden, private and unavailable players are
ineligible. Restarting the receiver, withdrawing the owner's account access or
disabling sharing invalidates the grant. Start a new authenticated handoff to
restore it.

Transport requests require a numeric `commandID`. A receiver remembers up to
65,536 distinct command/ID pairs for its lifetime and refuses duplicates and
further shared commands at capacity. Different clients reusing an ID for the
same command can therefore collide. This detects retries, not the origin or age
of a previously unseen request. A reachable caller can always issue a fresh
command while sharing is active.

### Checking with stock Plexamp

With Library Guard unset, check an existing ungrouped receiver without changing
its settings. Repeat with Library Guard on and only one of two speakers trusted.
On the compatible speaker, start permitted ordinary and seasonal music and check
title, artwork, active queue before and after Autoplay, progress, pause,
resume, seek, both skip directions and reconnect. Check the original listener's
history in Music Assistant. Confirm a restricted profile cannot start a disallowed
selection. Check the second receiver stays strict, then turn sharing off during
playback and verify private metadata and shared control disappear on the next
request. Synthetic tests cannot establish what a particular Plexamp version renders.
