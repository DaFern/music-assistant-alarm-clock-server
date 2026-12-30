# Plex Connect

Each Plex Connect instance advertises one Music Assistant player as a Plex Companion
receiver. Linking it to plex.tv helps clients discover it. Linking does not sign a
controller in or give it access to a music library.

## Trusted speaker — allow shared playback controls

**Off by default, including on existing installations. Anyone who can reach an
opted-in receiver can see what's playing and control that queue, even when the
music is private.** This is a shared speaker, not a private listening session.
There is no network or IP allowlist. Leave this off where that exposure is unsuitable.

An administrator can edit the Plex Connect instance for one ungrouped player,
read the warning, turn on **Trusted speaker — allow shared playback controls** and
save. Start a new authenticated Plexamp handoff to that speaker. Enabling this
option does not share a queue already playing. Stock Plexamp needs no companion app.

Turn the option off and save to withdraw shared access immediately. A trust-only
change does not restart the listener or stop playback. Disable sharing before
changing the configured player or Plex source. A missing setting means off.

### What a caller without credentials can do

- Poll for the current title, Plex server identifier and track rating key, state,
  elapsed time, duration and available playback controls. The client may use its
  own Plex access to fetch artwork. The shared response contains no artwork URL,
  library path, source address, queue ID, track list or history.
- Pause, unpause a retained stream, stop, or seek within the current playing track
  at whole-second precision. Stopping ends shared access.
- Move to an authorized adjacent track already in the queue. Repeated skips can
  reveal successive titles. There is no wraparound, arbitrary jump, selection by
  key, or fallback to another item if the requested one cannot be prepared.

The shared path does not allow browsing, playing a new selection, queue creation,
refresh or editing, changing playback source, grouping, transfer, shuffle, repeat
or volume changes. Subscriptions do not inherit private poll access. The normal
rules for explicitly whole-home sources and authenticated controls still apply.

### Authorization and lifetime

A verified handoff establishes the queue owner and exact server, section, source
instance and recording for each accepted entry. A verified refresh can retain a
matching queue's existing entries. A Music Assistant queue or a reverse sync alone
cannot establish a grant. A player link, cookie, connection, controller identifier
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

Use two ungrouped receivers, only one opted in. On the trusted speaker, start
permitted ordinary and seasonal music and check title, artwork, progress, pause,
resume, seek, both skip directions and reconnect. Check the original listener's
history in Music Assistant. Confirm a restricted profile cannot start a disallowed
selection. Check the second receiver stays strict, then turn sharing off during
playback and verify private metadata and shared control disappear on the next
request. Synthetic tests cannot establish what a particular Plexamp version renders.
