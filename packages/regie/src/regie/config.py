"""Standalone parsing for Régie's presentation-only configuration."""

from __future__ import annotations

import math
import tomllib
from dataclasses import fields
from pathlib import Path
from typing import Any

from rich.cells import cell_len

from regie.contracts import ProgramSpec, RegieSettings

_MIN_INTERVAL = 0.01
_TRAJECTORY_PAGE_MAX = 2_000
_KNOWN = frozenset(field.name for field in fields(RegieSettings) if field.name != "favourite")
_FLOATS = frozenset(
    {
        "tree_interval",
        "bus_interval",
        "dashboard_sentence_hold_seconds",
        "dashboard_sentence_char_interval",
        "dashboard_tip_hold_seconds",
        "dashboard_tip_char_interval",
    }
)
_POSITIVE_INTS = frozenset({"bus_batch", "cwd_segments", "trajectory_page_size"})
_BOOLEANS = frozenset({"bus_visible", "reduce_motion", "startup_reveal", "usage_visible"})


class SettingsError(ValueError):
    """The standalone Régie configuration cannot be honoured."""


def load_settings(path: Path) -> RegieSettings:
    """Load Régie settings plus Theater's shared favourite-harness choice."""
    document = _read_document(path)
    table = document.get("regie", {})
    if not isinstance(table, dict):
        raise SettingsError(f"{path}: [regie] must be a table")
    unknown = sorted(set(table).difference(_KNOWN))
    if unknown:
        raise SettingsError(f"{path}: unknown [regie] setting {unknown[0]!r}")
    values: dict[str, Any] = {name: _validate(path, name, value) for name, value in table.items()}
    theater_document = document
    main_path = path.parent.parent / "config.toml" if path.parent.name == "regie" else path
    if main_path != path:
        theater_document = _read_document(main_path)
    theater = theater_document.get("theater", {})
    if not isinstance(theater, dict):
        raise SettingsError(f"{main_path}: [theater] must be a table")
    favourite = theater.get("favourite")
    if favourite is not None and (not isinstance(favourite, str) or not favourite):
        raise SettingsError(f"{main_path}: theater.favourite must be a non-empty string")
    values["favourite"] = favourite
    return RegieSettings(**values)


def _read_document(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as config_file:
            return tomllib.load(config_file)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SettingsError(f"{path}: could not read Régie settings: {exc}") from exc


def _validate_float(path: Path, dotted: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise SettingsError(f"{path}: {dotted} must be a finite number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < _MIN_INTERVAL:
        raise SettingsError(f"{path}: {dotted} must be finite and >= {_MIN_INTERVAL}")
    return parsed


def _validate_positive_int(path: Path, dotted: str, name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise SettingsError(f"{path}: {dotted} must be an integer >= 1")
    if name == "trajectory_page_size" and value > _TRAJECTORY_PAGE_MAX:
        raise SettingsError(f"{path}: {dotted} must be <= {_TRAJECTORY_PAGE_MAX}")
    return value


def _validate_sidebar_width(path: Path, dotted: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 40:
        raise SettingsError(f"{path}: {dotted} must be an integer >= 40")
    return value


def _validate_boolean(path: Path, dotted: str, value: Any) -> bool:
    if type(value) is not bool:
        raise SettingsError(f"{path}: {dotted} must be true or false")
    return value


def _validate_participant_detail(path: Path, dotted: str, value: Any) -> str:
    if not isinstance(value, str) or value not in {"cwd", "description"}:
        raise SettingsError(f"{path}: {dotted} must be 'cwd' or 'description'")
    return value


def _validate_dashboard_sentences(path: Path, dotted: str, value: Any) -> list[str]:
    valid = isinstance(value, list) and all(
        isinstance(item, str) and item.strip() for item in value
    )
    if not valid:
        raise SettingsError(f"{path}: {dotted} must be a list of non-blank strings")
    return list(value)


def _validate_string(path: Path, dotted: str, value: Any) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{path}: {dotted} must be a string")
    return value


def _validate_tree_ambience(path: Path, dotted: str, value: Any) -> str:
    from regie.ambience.registry import catalog

    ambiences = catalog(path.parent / "plugins")  # beside config.toml, as in a Régie home
    if value in ambiences.errors and value not in ambiences.scenes:
        raise SettingsError(f"{path}: {dotted} names a broken ambience: {ambiences.errors[value]}")
    if value not in ambiences.names:
        choices = ", ".join(sorted(ambiences.names))
        raise SettingsError(f"{path}: {dotted} must be one of {choices}")
    return str(value)


def _validate_programs(path: Path, value: Any) -> tuple[ProgramSpec, ...]:
    """Parse ``[[regie.programs]]``: named, glyph'd, locally launched programs."""
    dotted = "regie.programs"
    if not isinstance(value, list):
        raise SettingsError(f"{path}: {dotted} must be an array of tables")
    specs: list[ProgramSpec] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        where = f"{dotted}[{index}]"
        if not isinstance(item, dict):
            raise SettingsError(f"{path}: {where} must be a table")
        unknown = sorted(set(item).difference({"name", "argv", "glyph", "cwd"}))
        if unknown:
            raise SettingsError(f"{path}: unknown {where} setting {unknown[0]!r}")
        argv = item.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(arg, str) and arg for arg in argv)
        ):
            raise SettingsError(f"{path}: {where}.argv must be a non-empty list of strings")
        name = item.get("name", argv[0])
        if not isinstance(name, str) or not name:
            raise SettingsError(f"{path}: {where}.name must be a non-empty string")
        if name in seen:
            raise SettingsError(f"{path}: duplicate {where} name {name!r}")
        seen.add(name)
        glyph = item.get("glyph", "$")
        if not isinstance(glyph, str) or cell_len(glyph) != 1:
            raise SettingsError(f"{path}: {where}.glyph must be exactly one cell wide")
        cwd = item.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not cwd):
            raise SettingsError(f"{path}: {where}.cwd must be a non-empty string")
        specs.append(ProgramSpec(name=name, argv=tuple(argv), glyph=glyph, cwd=cwd))
    return tuple(specs)


def _validate(path: Path, name: str, value: Any) -> object:
    dotted = f"regie.{name}"
    if name == "programs":
        return _validate_programs(path, value)
    if name in _FLOATS:
        return _validate_float(path, dotted, value)
    if name in _POSITIVE_INTS:
        return _validate_positive_int(path, dotted, name, value)
    if name == "sidebar_width":
        return _validate_sidebar_width(path, dotted, value)
    if name in _BOOLEANS:
        return _validate_boolean(path, dotted, value)
    if name == "participant_detail":
        return _validate_participant_detail(path, dotted, value)
    if name == "dashboard_sentences":
        return _validate_dashboard_sentences(path, dotted, value)
    if name in {"theme", "cost_window"}:
        return _validate_string(path, dotted, value)
    if name == "tree_ambience":
        return _validate_tree_ambience(path, dotted, value)
    if name == "tree_ambience_when":
        if value not in {"away", "tree"}:
            raise SettingsError(f"{path}: {dotted} must be away or tree")
        return str(value)
    raise SettingsError(f"{path}: unsupported [regie] setting {name!r}")


__all__ = ["SettingsError", "load_settings"]
