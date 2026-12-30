"""Non-destructive output directory and full-path symlink safety guards."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .errors import InputContractError

_PROTECTED_SOURCE_DIR_NAMES = frozenset(
    {"src", "tests", "schemas", "fixtures", "examples", "docs", "evm_crosscheck", ".git"}
)

# Platform-intrinsic OS root symlinks (only on macOS where /tmp, /var, /etc alias /private/*).
_ALLOWED_OS_ROOT_SYMLINKS = (
    frozenset({Path("/tmp"), Path("/var"), Path("/etc")}) if sys.platform == "darwin" else frozenset()
)


def _walk_components_no_resolve(raw_path: Path) -> tuple[Path, list[str]]:
    """Return (start_dir, component_names) preserving every caller-supplied segment before resolve()."""
    if raw_path.is_absolute():
        return Path(raw_path.anchor), list(raw_path.parts[1:])
    return Path.cwd(), list(raw_path.parts)


def _check_no_symlink_components(path: Path) -> None:
    """Reject any symlink at target, direct parent, or any higher ancestor component before resolve() (D6)."""
    raw_path = Path(path)
    if str(raw_path) == "":
        raise InputContractError("Output path must not be empty")
    start, parts = _walk_components_no_resolve(raw_path)
    cur = start
    if cur not in _ALLOWED_OS_ROOT_SYMLINKS and cur.is_symlink():
        raise InputContractError(f"Refusing to traverse symlink directory: {cur}")
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = Path(os.path.normpath(str(cur / "..")))
            if cur not in _ALLOWED_OS_ROOT_SYMLINKS and cur.is_symlink():
                raise InputContractError(f"Refusing to traverse symlink ancestor directory: {cur}")
            continue
        cur = cur / part
        if cur not in _ALLOWED_OS_ROOT_SYMLINKS and cur.is_symlink():
            raise InputContractError(f"Refusing to use or traverse symlink path component: {cur} (from {path})")


def _mkdir_parents_safely(raw_path: Path) -> Path:
    """Create missing directory components one step at a time while rejecting symlinks at every step."""
    _check_no_symlink_components(raw_path)
    start, parts = _walk_components_no_resolve(Path(raw_path))
    cur = start
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = Path(os.path.normpath(str(cur / "..")))
            if cur not in _ALLOWED_OS_ROOT_SYMLINKS and cur.is_symlink():
                raise InputContractError(f"Refusing to traverse symlink ancestor directory: {cur}")
            continue
        cur = cur / part
        if cur not in _ALLOWED_OS_ROOT_SYMLINKS and cur.is_symlink():
            raise InputContractError(f"Refusing to create directory through symlink component: {cur}")
        if cur.exists():
            if not cur.is_dir():
                raise InputContractError(f"Path component exists and is not a directory: {cur}")
        else:
            try:
                cur.mkdir(parents=False, exist_ok=False)
            except FileExistsError:
                if (cur not in _ALLOWED_OS_ROOT_SYMLINKS and cur.is_symlink()) or not cur.is_dir():
                    raise InputContractError(f"Path component changed concurrently into non-directory or symlink: {cur}")
    return cur


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _assert_not_protected(resolved: Path, *, protected_roots: Sequence[Path] = (), label: str = "output directory") -> None:
    if resolved == Path(resolved.anchor):
        raise InputContractError(f"Refusing to use filesystem root as {label}: {resolved}")
    home_dir = Path.home().resolve()
    if resolved == home_dir:
        raise InputContractError(f"Refusing to use home directory as {label}: {resolved}")
    if (resolved / ".git").exists() or (resolved / "pyproject.toml").is_file():
        raise InputContractError(f"Refusing to use project root directory as {label}: {resolved}")

    for root in protected_roots:
        r_res = root.resolve()
        if resolved == r_res or _is_within(resolved, r_res):
            raise InputContractError(
                f"Refusing to write {label} inside protected directory: {resolved} (within {r_res})"
            )

    for anc in resolved.parents:
        if (anc / "pyproject.toml").is_file() or (anc / ".git").exists():
            rel_parts = resolved.relative_to(anc).parts
            if rel_parts and rel_parts[0] in _PROTECTED_SOURCE_DIR_NAMES:
                raise InputContractError(
                    f"Refusing to write {label} inside protected source subdirectory: {resolved}"
                )
            break


def assert_safe_target_path(path: Path, *, protected_roots: Sequence[Path] = ()) -> Path:
    """Validate that path is safe to create/use as an output directory without risking source/user data."""
    raw = Path(path)
    _check_no_symlink_components(raw)
    resolved = raw.resolve(strict=False)
    _assert_not_protected(resolved, protected_roots=protected_roots, label="output directory")
    if raw.exists() and not raw.is_dir():
        raise InputContractError(f"Output path exists and is not a directory: {path}")
    return resolved


def assert_safe_file_path(path: Path, *, protected_roots: Sequence[Path] = ()) -> Path:
    """Validate a file path (target + all ancestors + protected source roots) before resolve/open (D6)."""
    raw = Path(path)
    _check_no_symlink_components(raw)
    norm_raw = Path(os.path.normpath(str(raw if raw.is_absolute() else (Path.cwd() / raw))))
    resolved = norm_raw.resolve(strict=False)
    _assert_not_protected(resolved.parent, protected_roots=protected_roots, label="target file parent")
    if norm_raw.exists() and not norm_raw.is_file():
        raise InputContractError(f"Target file path exists and is not a regular file: {path}")
    return resolved


def prepare_safe_output_dir(
    out_dir: Path,
    *,
    create_run_subdir_if_nonempty: bool = False,
    protected_roots: Sequence[Path] = (),
) -> Path:
    """Prepare an output directory non-destructively (NEVER deletes existing user files).

    - Rejects symlinks anywhere along the caller-provided path (target, parent, higher ancestors).
    - If out_dir does not exist: validates path safety and creates missing segments step-by-step.
    - If out_dir exists and is empty: reuses it safely.
    - If out_dir exists and is non-empty:
      - Raises InputContractError by default so no pre-existing files can be deleted or overwritten.
      - When create_run_subdir_if_nonempty=True, creates a unique child directory inside out_dir
        without touching any sibling files.
    """
    raw = Path(out_dir)
    resolved = assert_safe_target_path(raw, protected_roots=protected_roots)
    if not resolved.exists():
        created = _mkdir_parents_safely(raw)
        return created.resolve(strict=True)

    entries = list(resolved.iterdir())
    if not entries:
        return resolved

    if not create_run_subdir_if_nonempty:
        sample = sorted(p.name for p in entries)[:5]
        raise InputContractError(
            f"Refusing to overwrite or delete non-empty output directory: {resolved} "
            f"(contains {len(entries)} item(s), e.g. {sample}). "
            "Supply a fresh empty --out-dir or pass --create-run-subdir."
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    pid = os.getpid()
    for seq in range(1, 1000):
        candidate = resolved / f"run_{stamp}_{pid}_{seq:03d}"
        if not candidate.exists() and not candidate.is_symlink():
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
    raise InputContractError(f"Could not allocate unique run subdirectory inside {resolved}")


def prepare_safe_save_dir(
    save_dir: Path,
    target_filenames: Sequence[str],
    *,
    protected_roots: Sequence[Path] = (),
) -> Path:
    """Validate save_dir non-destructively (including all ancestor symlinks) before writing report files."""
    raw = Path(save_dir)
    resolved = assert_safe_target_path(raw, protected_roots=protected_roots)
    if not resolved.exists():
        created = _mkdir_parents_safely(raw)
        return created.resolve(strict=True)

    existing_entries = list(resolved.iterdir())
    if existing_entries:
        clashes = sorted(name for name in target_filenames if (resolved / name).exists() or (resolved / name).is_symlink())
        if clashes:
            raise InputContractError(
                f"Refusing to overwrite existing file(s) {clashes} in save directory: {resolved}"
            )
        raise InputContractError(
            f"Refusing to write reports into non-empty directory: {resolved} "
            f"(contains {len(existing_entries)} item(s)). Specify a fresh empty --save-dir."
        )
    return resolved


def write_new_file_exclusively(path: Path, content: str) -> None:
    """Create a brand-new UTF-8 file using O_EXCL|O_NOFOLLOW after verifying no ancestor symlinks."""
    raw = Path(path)
    _check_no_symlink_components(raw)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(raw), flags, 0o644)
    except FileExistsError as exc:
        raise InputContractError(f"Refusing to overwrite existing file: {path}") from exc
    except OSError as exc:
        raise InputContractError(f"Refusing unsafe write target {path}: {exc}") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
