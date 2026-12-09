# Autoplay source filters

Open **Settings → System → Player Queues → Autoplay** and enable **Autoplay source filters**.
Nothing changes until the switch is enabled and at least one Music Assistant username is listed.

- **Filter Autoplay for usernames**: comma-separated account usernames from User management.
- **Sources excluded from Autoplay**: comma-separated Music Assistant source instance IDs or unique
  source names from Music sources. Use IDs if names match another source or include a comma.
- **Seasonal Autoplay sources**: the full music sources eligible to mix into regular recommendations.
  Keep the source's normal library-track sync enabled. No playlist is created or maintained.
- **Season first day**, **Season last day**, **Season timezone**: annual inclusive MM-DD dates and an
  IANA timezone. A start later than the end makes the season wrap around New Year. Invalid dates or
  timezone leave seasonal sources out until corrected.
- **One seasonal track every N tracks**: an upper limit on the seasonal share when filling a queue.
  For example, 8 adds at most one seasonal track after every seven regular tracks. If there aren't
  enough regular tracks, seasonal tracks do not take over the queue.

These rules use the Music Assistant user who owns the queue, not the player name. They only apply
when Autoplay automatically appends **music**. Manual selection, intentional playlist playback,
unknown queue owners, and audiobook or podcast continuation are unchanged. Provider permissions
still apply. The entire seasonal source is eligible even if it contains tracks without holiday
metadata. An exclusion wins if an item maps to both excluded and seasonal sources. These settings
apply when fetching additional tracks and do not remove tracks already queued.
