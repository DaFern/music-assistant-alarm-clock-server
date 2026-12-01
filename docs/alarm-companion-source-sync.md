# Alarm companion source sync — 30 November 2026

This source-only change brings `ha-alarmclock-2.10.14`'s alarm commands and
required Stop/Pause hooks into parity with the companion already deployed in
Music Assistant `2.10.14-alarmclock.3`.

Reference sources:

- HA-Alarm-Clock: `9e03a2d3168d242e58c50765d72a791dfa451968`.
- App wrapper: `c039201d5a0f0d52a0873722b3ddc0b89b91ec00`.
- Previous server source: `6beb203123a01337161d13262cccff91ba28fd38`.

The sync includes the 30-second fresh-zero watchdog, one ownership-checked
music-only recovery per ring, queue-mode leasing/restoration and scoped external
command dismissal. Retries retain the alarm item and restoration metadata,
preserve manual volume, never re-arm speech and fail closed after uncertainty.
The mixer itself is unchanged. Regression tests exercise the actual native
controller and playback-lock decorator without starting a server or sending audio.

To repeat the source-parity check with the reference alarm checkout:

```sh
python -B scripts/check_alarm_companion_sync.py --alarm-project /path/to/HA-Alarm-Clock
pytest tests/controllers/player_queues/test_alarm_companion.py
```

The parity checker compares all 16 companion/control method ASTs and the complete
mixer. Formatting, class-method placement and static-only typing/lint comments
may differ; runtime method code may not. New private helpers live at the bottom
of the controller, without moving unrelated existing methods.

## Validation

- All 613 native queue-controller tests passed, including 27 dedicated companion
  cases. No real speaker or running server was used by the new companion tests.
- All 16 companion/control method ASTs and the complete unchanged mixer matched
  the reference alarm checkout.
- Targeted Ruff lint/format checks and mypy passed for the changed controller,
  parity checker and companion tests.
- Full-repository hooks were audited in isolated candidate and clean-baseline
  copies, so automatic fixers could not change unrelated source in this checkout.
  The baseline already had method-order failures and 137 type errors in 44 files;
  the source sync does not claim to fix that unrelated repository-wide debt.
  The final candidate reproduced exactly those same diagnostics, with no new
  method-order or full-tree typing findings. All other hooks passed.

## Deployment boundaries

No app image/source pin, dependency, provider, database schema, saved alarm or
live installation is changed by this commit. Existing Plex changes and unrelated
controller methods are retained. The app's separate Alexa offset-recovery and
timeline overlays remain in the app repository, unchanged; this is not a claim
that the entire server tree is identical to the wrapped image.

The running `.3` wrapper still uses its existing immutable base and checksum-pinned
templates. Do not point its hash-guarded installers blindly at a newly built server
from this branch: a future base-image promotion must deliberately reconcile the
now-native companion code with those installers, avoid double-applying the
Stop/Pause hooks, and pass the existing build/import/regression checks.

No deployment, restart or physical playback test accompanies this source sync.
# 1 December player-report freshness correction

The watchdog is now synced to HA-Alarm-Clock `9afed6a`. It observes advancing
player position-report timestamps rather than locally refreshed queue timestamps.
Missing, stale or invalid player anchors do not authorize recovery; a provider
without progress telemetry is not thereby proven audible. The native test
fixtures now model explicit player reports, with regressions for queue-only
refreshes and fresh player reports independent of queue timestamps.

The app's `.4` wrapper uses the matching templates on the unchanged immutable
base. This server-source sync does not promote a new base or alter unrelated
Alexa/Plex code. The original sync evidence below remains historical.
