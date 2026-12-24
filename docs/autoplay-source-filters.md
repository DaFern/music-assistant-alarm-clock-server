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

## Which selections are filtered?

The settings follow the Music Assistant account that owns playback. Another listener adding
music to the queue does not change the owner. Replacing the queue starts a new selection
under the replacing listener's account. Source permissions still apply.

- **Music Autoplay** filters its library, playlist and similar recommendations.
- **Infinite Mix (Library)** and **Infinite Mix (Favorites)** use the same settings even with
  Autoplay off. The queue filters the first batch, additions, rebuilds, background refills
  (including after restore) and end-of-queue recovery. Both regular and seasonal Favorites
  picks must be the owner's favorites. The interval counts generated mix tracks across
  batches, using the origins saved with the queue. A short batch can leave a seasonal slot
  empty. If no eligible tracks remain, playback can end or a new start may report no playable items.
- **Explicit selections** keep their own scope, including tracks, albums, genres, finite
  playlists, Play Next and shuffling an existing queue. The built-in 500 Random tracks,
  Random Album, Random Artist and All favorited tracks lists are finite selections, even
  when randomized. Smart playlists, seeded radio and other provider feeds retain their own
  rules. Browsing a playlist, podcast continuation and audiobooks are unaffected.

The entire seasonal source is eligible regardless of track metadata. An excluded mapping
wins over a seasonal or regular copy, and seasonal tracks cannot enter as regular picks.
Relaxing recency never relaxes these restrictions. Settings apply when generating new picks,
so changing a setting or crossing a season boundary does not remove already queued tracks.
