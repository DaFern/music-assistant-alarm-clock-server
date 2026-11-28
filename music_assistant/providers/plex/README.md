# Plex Home profiles

This fork adds Plex Home profile selection to the existing Plex source setup flow.
It is tracked in [HA-Alarm-Clock issue #6](https://github.com/DaFern/HA-Alarm-Clock/issues/6).

## Setup and isolation

After signing in to Plex, select the signed-in account or an available Home
profile, then enter that profile's PIN if prompted. Library selection happens
after profile authorization and uses only that identity's server access.
Accounts without additional Home profiles do not get an extra selection form.
Existing sources are not automatically migrated or rebound.

Each provider instance stores its selected profile id, display name and scoped
account token in Music Assistant's encrypted setup data. Neither the owner's
authorization token nor the PIN is retained for a selected managed profile.
The existing shared-server resolver obtains the selected identity's server
resource token; there is no fallback to the owner or unauthenticated access.
The identity is checked again when the source loads and on account refresh.
Expired, revoked or mismatched credentials require reauthorization.

Create separate source instances for each household member, even when they use
the same server and library. Use Music Assistant's existing user source filters
to assign those instances to the intended MA users. This change does not alter
MA user permissions or introduce a new access-control mechanism.

Reconfiguration defaults to the existing profile. If that profile is no longer
available, the flow aborts instead of silently choosing the owner. The standard
setup engine encrypts saved values and rolls back failed reconfiguration.

The picker and PIN use existing setup-flow form fields and secure-string
handling, so no new frontend field type or API contract is required. English
labels are maintained in `strings.json` and the generated translation source.

## Validation

Offline tests cover owner/local regression behavior, profile filtering,
protected/unprotected profiles, missing/incorrect PINs, selected-identity checks,
credential redaction (including HTTP debug logs), restricted library discovery,
per-profile playlist requests, encrypted persistence, restored provider objects,
separate instances on the same server/library, and reconfiguration rollback.

These mocked tests do not establish acceptance against a real Plex Home account.
Before release, in an explicitly approved test/deployment environment:

1. Add two existing managed profiles, including a PIN-protected profile and one
   with restricted library access. Verify only authorized libraries and each
   profile's personal playlists are visible.
2. Try missing and incorrect PINs, revoked credentials, a deleted profile and a
   profile with no server access. Verify clear reauthorization/access errors and
   no owner fallback.
3. Assign each provider to its intended MA user with the existing source filters.
   Verify personal playlists and the listening-state features supported by Plex.
4. Restart MA and reconfigure one source. Verify the identity persists, the other
   source is unchanged, and failure rolls back the reconfigured source.
5. Inspect redacted diagnostics at normal and debug levels; no PIN or token may
   be disclosed. Do not publish raw account data or credentials.

No real-account validation, source configuration change, build, deployment,
restart or playback test is implied by passing the offline suite.
