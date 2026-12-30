"""Strict JSON parser rejecting duplicate object keys and non-finite numeric constants."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Tuple

from .errors import InputContractError


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]], context: str) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            prefix = f"{context}: " if context else ""
            raise InputContractError(f"{prefix}duplicate JSON key {key!r}")
        obj[key] = val
    return obj


def _reject_non_finite_constant(token: str, context: str) -> Any:
    prefix = f"{context}: " if context else ""
    raise InputContractError(f"{prefix}non-finite JSON constant {token!r} is not allowed")


def loads_strict_json(raw_text: str, *, context: str = "") -> Any:
    """Parse JSON strictly, rejecting duplicate keys at any nesting depth and NaN/Infinity."""
    try:
        return json.loads(
            raw_text,
            object_pairs_hook=lambda pairs: _reject_duplicate_keys(pairs, context),
            parse_constant=lambda token: _reject_non_finite_constant(token, context),
        )
    except json.JSONDecodeError as exc:
        prefix = f"{context}: " if context else ""
        raise InputContractError(f"{prefix}invalid JSON input: {exc}") from exc


def load_strict_json_file(path: Path) -> Any:
    """Read UTF-8 JSON file strictly without allowing duplicate keys or non-finite numbers."""
    if path.is_symlink():
        raise InputContractError(f"Refusing to follow symlink JSON input: {path}")
    if not path.is_file():
        raise InputContractError(f"JSON file not found: {path}")
    return loads_strict_json(path.read_text(encoding="utf-8"), context=path.name)
