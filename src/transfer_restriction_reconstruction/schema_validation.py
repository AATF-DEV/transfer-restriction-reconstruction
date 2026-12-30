"""Schema validation separating structural checks (Draft 2020-12) from semantic checks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .errors import ValidationError
from .strict_json import load_strict_json_file


@dataclass(frozen=True)
class SchemaCheckReport:
    """Result of structural schema validation with explicit engine disclosure."""

    valid: bool
    mode: str  # "jsonschema_draft_2020_12" | "stdlib_structural_subset"
    validator_version: str
    full_draft_2020_12_compliant: bool
    errors: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "mode": self.mode,
            "validator_version": self.validator_version,
            "full_draft_2020_12_compliant": self.full_draft_2020_12_compliant,
            "errors": list(self.errors),
        }


def _try_jsonschema() -> Optional[Any]:
    try:
        import importlib.metadata as meta

        import jsonschema  # type: ignore[import-untyped]

        return (jsonschema, meta.version("jsonschema"))
    except Exception:
        return None


def _stdlib_check_type(val: Any, spec: Any, path: str, errors: List[str]) -> bool:
    allowed = spec if isinstance(spec, list) else [spec]
    for t in allowed:
        if t == "null" and val is None:
            return True
        if t == "boolean" and isinstance(val, bool):
            return True
        if t == "integer" and isinstance(val, int) and not isinstance(val, bool):
            return True
        if t == "number" and isinstance(val, (int, float)) and not isinstance(val, bool):
            return True
        if t == "string" and isinstance(val, str):
            return True
        if t == "array" and isinstance(val, list):
            return True
        if t == "object" and isinstance(val, dict):
            return True
    errors.append(f"{path}: expected type {allowed}, got {type(val).__name__} ({val!r})")
    return False


def _stdlib_validate_node(instance: Any, schema: Mapping[str, Any], path: str, errors: List[str]) -> None:
    """Partial stdlib structural validator fallback (explicitly NOT full Draft 2020-12)."""
    if "const" in schema and (instance != schema["const"] or type(instance) is not type(schema["const"])):
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")
        return
    if "enum" in schema:
        if not any(instance == e and type(instance) is type(e) for e in schema["enum"]):
            errors.append(f"{path}: value {instance!r} not in enum {schema['enum']}")
    if "type" in schema:
        if not _stdlib_check_type(instance, schema["type"], path, errors):
            return
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
    if isinstance(instance, int) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: integer {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: integer {instance} > maximum {schema['maximum']}")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: array length {len(instance)} < minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: array length {len(instance)} > maxItems {schema['maxItems']}")
        if "items" in schema and isinstance(schema["items"], Mapping):
            for idx, item in enumerate(instance):
                _stdlib_validate_node(item, schema["items"], f"{path}[{idx}]", errors)
    if isinstance(instance, dict):
        req = schema.get("required", [])
        props = schema.get("properties", {})
        for k in req:
            if k not in instance:
                errors.append(f"{path}: missing required key {k!r}")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(instance.keys()) - set(props.keys()))
            if extra:
                errors.append(f"{path}: unexpected additional properties {extra}")
        for k, v in instance.items():
            if k in props and isinstance(props[k], Mapping):
                _stdlib_validate_node(v, props[k], f"{path}.{k}", errors)


def validate_structural(
    instance: Any,
    schema: Mapping[str, Any],
    *,
    require_full_validator: bool = False,
) -> SchemaCheckReport:
    """Validate instance structurally against a Draft 2020-12 JSON Schema."""
    js = _try_jsonschema()
    if js is not None:
        jsonschema_mod, ver = js
        validator = jsonschema_mod.Draft202012Validator(dict(schema))
        errs = [
            f"{'/'.join(str(p) for p in e.absolute_path) or '$'}: {e.message}"
            for e in sorted(validator.iter_errors(instance), key=lambda x: (list(x.absolute_path), x.message))
        ]
        return SchemaCheckReport(
            valid=len(errs) == 0,
            mode="jsonschema_draft_2020_12",
            validator_version=ver,
            full_draft_2020_12_compliant=True,
            errors=errs,
        )
    if require_full_validator:
        raise ValidationError(
            "Full Draft 2020-12 JSON Schema validator ('jsonschema') is not installed; "
            "refusing to claim full standard compliance with stdlib subset fallback."
        )
    errs = []
    _stdlib_validate_node(instance, schema, "$", errs)
    return SchemaCheckReport(
        valid=len(errs) == 0,
        mode="stdlib_structural_subset",
        validator_version="stdlib-subset-1.0",
        full_draft_2020_12_compliant=False,
        errors=errs,
    )


def assert_structural_valid(
    instance: Any,
    schema: Mapping[str, Any],
    *,
    label: str = "document",
    require_full_validator: bool = False,
) -> SchemaCheckReport:
    report = validate_structural(instance, schema, require_full_validator=require_full_validator)
    if not report.valid:
        raise ValidationError(
            f"{label} failed structural schema validation ({report.mode}): " + "; ".join(report.errors)
        )
    return report


def load_schema(schema_path: Path) -> Dict[str, Any]:
    return load_strict_json_file(schema_path)
