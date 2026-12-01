"""Review and repair the ordering of this Mac's existing zsh configuration.

Planning is read-only. Applying uses normal filesystem permissions, refuses stale
or unfamiliar inputs, and saves private backups before replacing either file.
This module never elevates privileges or modifies SSH, proxy, or app settings.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Callable


class TerminalSetupError(RuntimeError):
    """A configuration cannot safely be repaired or applied."""


GHOSTTY_START = "# >>> Ghostty-only terminal setup >>>"
GHOSTTY_END = "# <<< Ghostty-only terminal setup <<<"
QOL_START = "# >>> Interactive shell quality of life >>>"
QOL_END = "# <<< Interactive shell quality of life <<<"
PLUGIN_START = "# >>> Robot shell plugins >>>"
PLUGIN_END = "# <<< Robot shell plugins <<<"
MANAGED_START = "  # >>> Terminal SSH Manager shell order v1 >>>"
MANAGED_END = "  # <<< Terminal SSH Manager shell order v1 <<<"
COMPLETION_START = "  # >>> Shared zsh completion order >>>"
COMPLETION_END = "  # <<< Shared zsh completion order <<<"
GHOSTTY_MANAGED_START = "# >>> Terminal SSH Manager shared initialization v1 >>>"
GHOSTTY_MANAGED_END = "# <<< Terminal SSH Manager shared initialization v1 <<<"
PLUGIN_GUARD = "# Terminal SSH Manager: interactive plugins"

LEGACY_GHOSTTY_LOADER = '''# >>> Ghostty-only terminal setup >>>
if [[ -o interactive && "${TERM_PROGRAM:-}" == ghostty ]]; then
  [[ -r "$HOME/.config/ghostty/shell.zsh" ]] && source "$HOME/.config/ghostty/shell.zsh"
fi
# <<< Ghostty-only terminal setup <<<'''

LEGACY_PROMPTS = '''  if command -v starship >/dev/null 2>&1; then
    eval "$(starship init zsh)"
  fi
  if command -v zoxide >/dev/null 2>&1; then
    eval "$(zoxide init zsh)"
  fi'''

LEGACY_YY = '''    function yy() {
      local tmp cwd
      tmp="$(mktemp -t yazi-cwd.XXXXXX)"
      yazi "$@" --cwd-file="$tmp"
      if [[ -r "$tmp" ]]; then
        cwd="$(cat "$tmp")"
        [[ -n "$cwd" && -d "$cwd" && "$cwd" != "$PWD" ]] && builtin cd -- "$cwd"
      fi
      rm -f -- "$tmp"
    }'''

SAFE_YY = '''    function yy() {
      local tmp cwd result
      tmp="$(command mktemp -t yazi-cwd.XXXXXX)" || return
      command yazi "$@" --cwd-file="$tmp"
      result=$?
      if [[ -s "$tmp" ]]; then
        cwd="$(<"$tmp")"
        [[ -n "$cwd" && -d "$cwd" && "$cwd" != "$PWD" ]] && builtin cd -- "$cwd"
      fi
      command rm -f -- "$tmp"
      return "$result"
    }'''

COMPLETION_BLOCK = '''  # >>> Shared zsh completion order >>>
  # fzf completion needs compdef; use zsh's normal completion security checks.
  if (( ! $+functions[compdef] )); then
    autoload -Uz compinit
    compinit
  fi
  # <<< Shared zsh completion order <<<'''

INITIALIZATION_BLOCK = '''  # >>> Terminal SSH Manager shell order v1 >>>
  # Apply terminal-specific choices after shared aliases and before the prompt.
  if [[ "${TERM_PROGRAM:-}" == ghostty ]]; then
    [[ -r "$HOME/.config/ghostty/shell.zsh" ]] && source "$HOME/.config/ghostty/shell.zsh"
  elif [[ "${TERM_PROGRAM:-}" == iTerm.app || -n "${ITERM_SESSION_ID:-}" ]]; then
    # A terminal opened from Ghostty may inherit its exported tool settings.
    if [[ -z "${STARSHIP_CONFIG:-}" || "${STARSHIP_CONFIG:-}" == "$HOME/.config/ghostty/starship.toml" ]]; then
      export STARSHIP_CONFIG="$HOME/.config/starship.toml"
    fi
    [[ "${YAZI_CONFIG_HOME:-}" == "$HOME/.config/ghostty/yazi" ]] && unset YAZI_CONFIG_HOME
    [[ "${LG_CONFIG_FILE:-}" == "$HOME/.config/ghostty/lazygit/config.yml" ]] && unset LG_CONFIG_FILE
  fi

  if command -v starship >/dev/null 2>&1; then
    eval "$(starship init zsh)"
  fi
  if command -v zoxide >/dev/null 2>&1; then
    eval "$(zoxide init zsh)"
  fi
  # <<< Terminal SSH Manager shell order v1 <<<'''

LEGACY_GHOSTTY_COMPLETION = '''# Enable installed command completions without changing other terminals.
if (( ! $+functions[compdef] )); then
  autoload -Uz compinit
  compinit -d "$HOME/.config/ghostty/.zcompdump"
fi

if (( $+commands[starship] )); then
  eval "$(starship init zsh)"
fi'''

GHOSTTY_INITIALIZATION_NOTE = '''# >>> Terminal SSH Manager shared initialization v1 >>>
# ~/.zshrc initializes completion and Starship; this file selects Ghostty settings.
# <<< Terminal SSH Manager shared initialization v1 <<<'''


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _replace_once(text: str, old: str, new: str, label: str) -> str:
    if text.count(old) != 1:
        raise TerminalSetupError(f"{label}: expected exactly one known block; no changes made")
    return text.replace(old, new, 1)


def _marked(text: str, start: str, end: str) -> str:
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == start]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == end]
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise TerminalSetupError(f"Missing, duplicated, or unordered markers: {start}")
    return "".join(lines[starts[0]:ends[0] + 1]).rstrip("\n")


def _normalized_transform(value: bytes, transform: Callable[[str], str]) -> bytes:
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TerminalSetupError("Configuration is not UTF-8; refusing to rewrite it") from exc
    crlf = "\r\n" in text and "\n" not in text.replace("\r\n", "")
    normalized = text.replace("\r\n", "\n")
    result = transform(normalized)
    return result.replace("\n", "\r\n").encode("utf-8") if crlf else result.encode("utf-8")


def _repair_zshrc(text: str) -> str:
    if MANAGED_START in text:
        if _marked(text, MANAGED_START, MANAGED_END) != INITIALIZATION_BLOCK:
            raise TerminalSetupError("Managed shell initialization was edited; review it manually")
        if _marked(text, COMPLETION_START, COMPLETION_END) != COMPLETION_BLOCK:
            raise TerminalSetupError("Managed completion block was edited; review it manually")
        plugins = _marked(text, PLUGIN_START, PLUGIN_END)
        plugin_prefix = PLUGIN_START + "\n" + PLUGIN_GUARD + "\nif [[ -o interactive ]]; then\n"
        if (SAFE_YY not in text or GHOSTTY_START in text
                or not plugins.startswith(plugin_prefix)
                or not plugins.endswith("\nfi\n" + PLUGIN_END)
                or text.count("starship init zsh") != 1):
            raise TerminalSetupError("Managed configuration is incomplete; review it manually")
        return text

    loader = _marked(text, GHOSTTY_START, GHOSTTY_END)
    if loader != LEGACY_GHOSTTY_LOADER:
        raise TerminalSetupError("Ghostty loader differs from the inspected version; review it manually")
    text = _replace_once(text, loader + "\n", "", "Ghostty loader")

    old_qol = _marked(text, QOL_START, QOL_END)
    new_qol = _replace_once(old_qol, LEGACY_PROMPTS + "\n", "", "Shared prompt initialization")
    new_qol = _replace_once(new_qol, LEGACY_YY, SAFE_YY, "Yazi directory wrapper")
    fzf_anchor = '  if [[ -r /opt/homebrew/opt/fzf/shell/key-bindings.zsh ]]; then'
    new_qol = _replace_once(new_qol, fzf_anchor, COMPLETION_BLOCK + "\n\n" + fzf_anchor,
                            "Completion initialization")
    new_qol = _replace_once(new_qol, "fi\n" + QOL_END,
                            INITIALIZATION_BLOCK + "\nfi\n" + QOL_END,
                            "Terminal-specific initialization")
    text = _replace_once(text, old_qol, new_qol, "Interactive shell block")

    old_plugins = _marked(text, PLUGIN_START, PLUGIN_END)
    plugin_lines = old_plugins.splitlines()[1:-1]
    new_plugins = (PLUGIN_START + "\n" + PLUGIN_GUARD + "\nif [[ -o interactive ]]; then\n"
                   + "\n".join("  " + line if line else "" for line in plugin_lines)
                   + "\nfi\n" + PLUGIN_END)
    text = _replace_once(text, old_plugins, new_plugins, "Interactive plugins")
    if text.count("starship init zsh") != 1:
        raise TerminalSetupError("Additional Starship initialization found; review it manually")
    return text


def _repair_ghostty(text: str) -> str:
    if GHOSTTY_MANAGED_START in text:
        if _marked(text, GHOSTTY_MANAGED_START, GHOSTTY_MANAGED_END) != GHOSTTY_INITIALIZATION_NOTE:
            raise TerminalSetupError("Managed Ghostty note was edited; review it manually")
        if "starship init zsh" in text or "compinit" in text:
            raise TerminalSetupError("Additional Ghostty initialization found; review it manually")
        return text
    result = _replace_once(text, LEGACY_GHOSTTY_COMPLETION, GHOSTTY_INITIALIZATION_NOTE,
                           "Ghostty duplicate initialization")
    if "starship init zsh" in result or "compinit" in result:
        raise TerminalSetupError("Additional Ghostty initialization found; review it manually")
    return result


@dataclass(frozen=True)
class FileEdit:
    path: Path
    before: bytes
    after: bytes
    mode: int

    @property
    def changed(self) -> bool:
        return self.before != self.after

    def to_dict(self) -> dict:
        before = self.before.decode("utf-8").splitlines(keepends=True)
        after = self.after.decode("utf-8").splitlines(keepends=True)
        return {
            "path": str(self.path), "changed": self.changed,
            "before_sha256": _digest(self.before), "after_sha256": _digest(self.after),
            "diff": "".join(difflib.unified_diff(before, after,
                                                   fromfile=str(self.path),
                                                   tofile=str(self.path) + " (proposed)")),
        }


@dataclass
class SetupPlan:
    home: Path
    edits: list[FileEdit] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def can_apply(self) -> bool:
        return not self.errors

    @property
    def changed(self) -> bool:
        return any(edit.changed for edit in self.edits)

    def to_dict(self) -> dict:
        return {"home": str(self.home), "can_apply": self.can_apply, "changed": self.changed,
                "files": [edit.to_dict() for edit in self.edits],
                "errors": list(self.errors), "warnings": list(self.warnings),
                "permission_boundary": "Apply uses normal filesystem permissions; no privilege escalation."}


def plan(home: Path | str | None = None) -> SetupPlan:
    """Read only the two known shell files and return a reviewable repair plan."""
    home_path = Path(home or Path.home()).expanduser().absolute()
    result = SetupPlan(home_path)
    sources = ((home_path / ".zshrc", _repair_zshrc),
               (home_path / ".config/ghostty/shell.zsh", _repair_ghostty))
    for path, transform in sources:
        try:
            if path.is_symlink():
                raise TerminalSetupError("Symlinked configuration requires manual review")
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise TerminalSetupError("Configuration is not a regular file")
            before = path.read_bytes()
            result.edits.append(FileEdit(path, before, _normalized_transform(before, transform),
                                         stat.S_IMODE(info.st_mode)))
        except (OSError, TerminalSetupError) as exc:
            result.errors.append(f"{path}: {exc}")
    return result


def _check_unchanged(edit: FileEdit) -> None:
    if edit.path.is_symlink() or not edit.path.is_file() or edit.path.read_bytes() != edit.before:
        raise TerminalSetupError(f"Configuration changed since preview: {edit.path}; generate a new plan")


def _stage(path: Path, value: bytes, mode: int) -> Path:
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.terminal-setup-", dir=path.parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        return staged
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def _default_backup_root(home: Path) -> Path:
    source = Path(__file__).resolve().parent
    contents = source.parent.parent
    if (source.name == "Manager" and source.parent.name == "Resources"
            and contents.name == "Contents" and contents.parent.suffix == ".app"):
        return home / "Library/Application Support/Terminal SSH Manager/backups/terminal"
    return source / "backups/terminal"


def apply(setup_plan: SetupPlan, backup_root: Path | str | None = None) -> dict:
    """Apply a reviewed plan, or fail without attempting to bypass permissions.

    Files are staged in their own directories before any target is changed. All
    original content is backed up privately, and a failed replacement triggers
    rollback of replacements already completed. Reusing a stale plan is refused.
    """
    if not setup_plan.can_apply:
        raise TerminalSetupError("Plan contains errors: " + "; ".join(setup_plan.errors))
    allowed = {setup_plan.home / ".zshrc", setup_plan.home / ".config/ghostty/shell.zsh"}
    if any(edit.path not in allowed for edit in setup_plan.edits):
        raise TerminalSetupError("Plan contains an unexpected target path")
    changed = [edit for edit in setup_plan.edits if edit.changed]
    if not changed:
        return {"ok": True, "changed": [], "backup_dir": None, "message": "Already configured"}
    staged: dict[Path, Path] = {}
    committed: list[FileEdit] = []
    backup_dir = None
    try:
        for edit in setup_plan.edits:
            _check_unchanged(edit)
        for edit in changed:
            staged[edit.path] = _stage(edit.path, edit.after, edit.mode)

        root = Path(backup_root) if backup_root else _default_backup_root(setup_plan.home)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup_dir = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-"),
                                           dir=root))
        manifest = []
        for index, edit in enumerate(changed):
            name = f"{index}-{edit.path.name}"
            descriptor = os.open(backup_dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(edit.before)
                stream.flush()
                os.fsync(stream.fileno())
            manifest.append({"path": str(edit.path), "backup": name,
                             "sha256": _digest(edit.before), "mode": edit.mode})
        descriptor = os.open(backup_dir / "manifest.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"files": manifest}, stream, indent=2)
            stream.write("\n")

        for edit in setup_plan.edits:
            _check_unchanged(edit)
        for edit in changed:
            _check_unchanged(edit)
            os.replace(staged[edit.path], edit.path)
            committed.append(edit)
        return {"ok": True, "changed": [str(edit.path) for edit in changed],
                "backup_dir": str(backup_dir), "message": "Configured; open a new terminal tab to use it"}
    except (OSError, TerminalSetupError) as exc:
        rollback_errors = []
        for edit in reversed(committed):
            try:
                rollback = _stage(edit.path, edit.before, edit.mode)
                try:
                    os.replace(rollback, edit.path)
                finally:
                    rollback.unlink(missing_ok=True)
            except OSError as rollback_exc:
                rollback_errors.append(f"{edit.path}: {rollback_exc}")
        detail = f"Apply failed: {exc}. "
        detail += "Previous files restored." if committed and not rollback_errors else "No files changed." if not committed else "Rollback incomplete."
        if backup_dir:
            detail += f" Backups: {backup_dir}."
        if rollback_errors:
            detail += " " + "; ".join(rollback_errors)
        raise TerminalSetupError(detail) from exc
    finally:
        for path in staged.values():
            path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "apply"))
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--json", action="store_true", help="Return a machine-readable result")
    parser.add_argument("--backup-root", type=Path)
    arguments = parser.parse_args(argv)
    setup_plan = plan(arguments.home)
    if arguments.action == "plan":
        if arguments.json:
            print(json.dumps(setup_plan.to_dict(), indent=2, ensure_ascii=False))
        else:
            for edit in setup_plan.edits:
                print(edit.to_dict()["diff"], end="")
            for error in setup_plan.errors:
                print(error, file=sys.stderr)
            if not setup_plan.changed and setup_plan.can_apply:
                print("Already configured")
        return 0 if setup_plan.can_apply else 2
    try:
        result = apply(setup_plan, arguments.backup_root)
    except TerminalSetupError as exc:
        if arguments.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False) if arguments.json else result["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
