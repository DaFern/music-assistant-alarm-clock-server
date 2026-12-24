"""Adapt the global Autoplay filter settings to multi-select fields at the API boundary."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigValueOption
from music_assistant_models.enums import ProviderType
from music_assistant_models.errors import InvalidDataError

from music_assistant.controllers.player_queues.autoplay_filters import (
    CONF_AUTOPLAY_EXCLUDED_SOURCES,
    CONF_AUTOPLAY_FILTER_USERS,
    CONF_AUTOPLAY_SEASONAL_SOURCES,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from music_assistant_models.config_entries import ConfigEntry, ConfigValueType

    from music_assistant import MusicAssistant

_SOURCE_KEYS = (CONF_AUTOPLAY_EXCLUDED_SOURCES, CONF_AUTOPLAY_SEASONAL_SOURCES)


async def autoplay_choices(mass: MusicAssistant) -> dict[str, dict[str, str]]:
    """List account and music source choices only for authorized settings editors."""
    from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
        get_current_user,
        has_scope,
    )

    caller = get_current_user()
    if caller and not has_scope(caller, Scope.CONFIG_CORE_WRITE):
        return {}
    choices: dict[str, dict[str, str]] = {}
    if not caller or has_scope(caller, Scope.USERS_READ):
        choices[CONF_AUTOPLAY_FILTER_USERS] = {
            user.username: (
                f"{user.display_name} ({user.username})" if user.display_name else user.username
            )
            for user in await mass.webserver.auth.list_users()
            if user.enabled and "," not in user.username
        }
    if not caller or has_scope(caller, Scope.CONFIG_PROVIDERS_READ):
        sources = await mass.config.get_provider_configs(provider_type=ProviderType.MUSIC)
        names = {
            source.instance_id: source.name or source.default_name or source.instance_id
            for source in sources
            if source.enabled and "," not in source.instance_id
        }
        choices.update(dict.fromkeys(_SOURCE_KEYS, names))
    return choices


def populate_autoplay_pickers(
    entries: Iterable[ConfigEntry], choices: dict[str, dict[str, str]]
) -> None:
    """Present stored usernames, instance IDs and legacy unique source names as selections."""
    for entry in entries:
        if entry.key not in choices:
            continue
        names = choices[entry.key]
        counts = Counter(title.casefold() for title in names.values())
        matches = {key.casefold(): key for key in names}
        if entry.key in _SOURCE_KEYS:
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


def autoplay_storage_values(values: dict[str, ConfigValueType]) -> dict[str, ConfigValueType]:
    """Encode only submitted picker lists; keep existing text clients and resets compatible."""
    result = values.copy()
    for key in (CONF_AUTOPLAY_FILTER_USERS, *_SOURCE_KEYS):
        value = values.get(key)
        if not isinstance(value, list):
            continue
        tokens: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip() or "," in item:
                raise InvalidDataError(f"Invalid selection for {key}")
            tokens.append(item.strip())
        result[key] = ", ".join(dict.fromkeys(tokens))
    return result
