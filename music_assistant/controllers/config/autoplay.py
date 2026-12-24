"""Project per-account Autoplay profiles onto the core settings form."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigValueOption
from music_assistant_models.enums import ProviderType
from music_assistant_models.errors import InvalidDataError

from music_assistant.controllers.player_queues.autoplay_filters import (
    CONF_AUTOPLAY_EXCLUDED_SOURCES,
    CONF_AUTOPLAY_FILTER_USERS,
    CONF_AUTOPLAY_SEASON_INTERVAL_END,
    CONF_AUTOPLAY_SEASON_INTERVAL_START,
    CONF_AUTOPLAY_SEASONAL_SOURCES,
    FILTER_DEFAULTS,
    PROFILE_ROOT,
    autoplay_profile,
    dynamic_intervals,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ConfigEntry, ConfigValueType

    from music_assistant import MusicAssistant

_SOURCE_KEYS = (CONF_AUTOPLAY_EXCLUDED_SOURCES, CONF_AUTOPLAY_SEASONAL_SOURCES)
_SELECTOR = "autoplay_edit_user"
_PREFIX = "autoplay_profile:"
_LEGACY_KEYS = {*FILTER_DEFAULTS, CONF_AUTOPLAY_FILTER_USERS}


@dataclass
class AutoplayEditor:
    """The accounts and sources the caller can edit during this request."""

    users: dict[str, User]
    selected: str
    sources: dict[str, str]

    def entries(self, mass: MusicAssistant, entries: Iterable[ConfigEntry]) -> list[ConfigEntry]:
        """Replace shared fields with a view selector and account-qualified settings."""
        schema = {entry.key: entry for entry in entries}
        result: list[ConfigEntry] = []
        for key, entry in schema.items():
            if key not in _LEGACY_KEYS:
                result.append(entry)
            elif key == CONF_AUTOPLAY_FILTER_USERS and self.users:
                result.append(
                    replace(
                        entry,
                        key=_SELECTOR,
                        translation_key=key,
                        depends_on=None,
                        required=True,
                        value=self.selected,
                        default_value=self.selected,
                        options=[
                            ConfigValueOption(
                                uid,
                                title=f"{user.display_name} ({user.username})"
                                if user.display_name
                                else user.username,
                                translation_key="dynamic",
                            )
                            for uid, user in self.users.items()
                        ],
                    )
                )
                for uid, user in self.users.items():
                    profile = autoplay_profile(mass, user)
                    prefix = f"{_PREFIX}{uid}:"
                    for field in FILTER_DEFAULTS:
                        template = schema[field]
                        row = replace(template, value=profile[field], translation_key=field)
                        if field in _SOURCE_KEYS:
                            _populate_source_picker(row, self.sources)
                        row.key = prefix + field
                        if row.depends_on:
                            row.depends_on = prefix + row.depends_on
                        result.append(row)
        return result

    def extract_edit(
        self, mass: MusicAssistant, values: dict[str, ConfigValueType]
    ) -> tuple[User, dict[str, ConfigValueType]] | None:
        """Remove and validate one account's patch before saving any global settings."""
        if _LEGACY_KEYS.intersection(values) or _SELECTOR in values:
            raise InvalidDataError("Reload Playback settings to edit one account at a time")
        changes: dict[str, ConfigValueType] = {}
        owner = None
        for key in list(values):
            if not key.startswith(_PREFIX):
                continue
            uid, _, field = key.removeprefix(_PREFIX).partition(":")
            user = self.users.get(uid)
            if not user or field not in FILTER_DEFAULTS or (owner and owner != user):
                raise InvalidDataError("Invalid Autoplay account or setting")
            owner = user
            value = values.pop(key)
            default = FILTER_DEFAULTS[field]
            if value is None:
                value = default
            elif field in _SOURCE_KEYS:
                if not isinstance(value, list):
                    raise InvalidDataError("Expected a list of source selections")
                value = _source_text(value, self.sources, autoplay_profile(mass, user)[field])
            elif type(value) is not type(default) or (type(value) is int and not 2 <= value <= 25):
                raise InvalidDataError(f"Invalid value for {field}")
            changes[field] = value
        if (
            owner
            and (
                CONF_AUTOPLAY_SEASON_INTERVAL_START in changes
                or CONF_AUTOPLAY_SEASON_INTERVAL_END in changes
            )
            and not dynamic_intervals({**autoplay_profile(mass, owner), **changes})
        ):
            raise InvalidDataError("The season start interval must exceed the end interval")
        return (owner, changes) if owner else None


async def autoplay_choices(mass: MusicAssistant) -> AutoplayEditor:
    """List account and music source choices only for authorized settings editors."""
    from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
        get_current_user,
        has_scope,
    )

    caller = get_current_user()
    if caller and not all(
        has_scope(caller, scope) for scope in (Scope.CONFIG_CORE_WRITE, Scope.CONFIG_PROVIDERS_READ)
    ):
        return AutoplayEditor({}, "", {})
    accounts = (
        [caller]
        if caller and not has_scope(caller, Scope.USERS_READ)
        else await mass.webserver.auth.list_users()
    )
    users = {
        user.user_id: user
        for user in sorted(accounts, key=lambda u: u.username.casefold())
        if user.enabled and user.user_id and ":" not in user.user_id and "/" not in user.user_id
    }
    selected = caller.user_id if caller and caller.user_id in users else next(iter(users), "")
    sources = await mass.config.get_provider_configs(provider_type=ProviderType.MUSIC)
    names = {
        source.instance_id: source.name or source.default_name or source.instance_id
        for source in sources
        if source.enabled and "," not in source.instance_id
    }
    return AutoplayEditor(users, selected, names)


def save_autoplay_edit(
    mass: MusicAssistant, owner: User, changes: dict[str, ConfigValueType]
) -> None:
    """Merge against the latest profile after the core save has succeeded."""
    profile = autoplay_profile(mass, owner)
    profile.update(changes)
    mass.config.set(f"{PROFILE_ROOT}/{owner.user_id}", profile, immediate=True)


def _populate_source_picker(entry: ConfigEntry, names: dict[str, str]) -> None:
    """Present instance IDs and legacy unique source names as selections."""
    counts = Counter(title.casefold() for title in names.values())
    matches = {key.casefold(): key for key in names}
    for key, title in names.items():
        if counts[title.casefold()] == 1:
            matches.setdefault(title.casefold(), key)
    options = {
        key: title if counts[title.casefold()] == 1 else f"{title} ({key})"
        for key, title in sorted(names.items(), key=lambda item: item[1].casefold())
    }
    selected: list[str] = []
    if isinstance(entry.value, str):
        for token in entry.value.split(","):
            if not (name := token.strip()):
                continue
            value = matches.get(name.casefold(), name)
            # Keep unresolved values selectable so they can be explicitly removed.
            options.setdefault(value, f"Unmatched: {name}")
            if value not in selected:
                selected.append(value)
    entry.multi_value = True
    entry.default_value = []
    entry.value = selected
    entry.options = [
        ConfigValueOption(value, title=title, translation_key="dynamic")
        for value, title in options.items()
    ] or [ConfigValueOption("", translation_key="no_choices", disabled=True)]


def _source_text(value: Iterable[object], names: dict[str, str], stored: ConfigValueType) -> str:
    """Accept visible source IDs and existing unmatched selections only."""
    allowed = set(names)
    if isinstance(stored, str):
        allowed.update(token.strip() for token in stored.split(",") if token.strip())
    tokens: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in allowed or "," in item:
            raise InvalidDataError("Invalid Autoplay source selection")
        tokens.append(item)
    return ", ".join(dict.fromkeys(tokens))
