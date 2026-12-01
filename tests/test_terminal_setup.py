from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "terminal_setup.py"
SPEC = importlib.util.spec_from_file_location("terminal_setup", MODULE_PATH)
setup = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = setup
SPEC.loader.exec_module(setup)


ZSHRC = '''# User settings before managed blocks must survive.
export MY_TERMINAL_CHOICE='keep me'
# >>> Ghostty-only terminal setup >>>
if [[ -o interactive && "${TERM_PROGRAM:-}" == ghostty ]]; then
  [[ -r "$HOME/.config/ghostty/shell.zsh" ]] && source "$HOME/.config/ghostty/shell.zsh"
fi
# <<< Ghostty-only terminal setup <<<

# >>> Agent command tools >>>
export PATH="$HOME/.local/bin:$PATH"
# <<< Agent command tools <<<

# This reference must survive without reading its contents.
[ -f "$HOME/.config/example/environment.zsh" ] && . "$HOME/.config/example/environment.zsh"

# >>> Interactive shell quality of life >>>
if [[ -o interactive ]]; then
  export HISTFILE="$HOME/.zsh_history"
  export HISTSIZE=100000
  export SAVEHIST=100000
  setopt append_history inc_append_history share_history hist_ignore_all_dups auto_cd

  if [[ -r /opt/homebrew/opt/fzf/shell/key-bindings.zsh ]]; then
    source /opt/homebrew/opt/fzf/shell/key-bindings.zsh
  fi
  if [[ -r /opt/homebrew/opt/fzf/shell/completion.zsh ]]; then
    source /opt/homebrew/opt/fzf/shell/completion.zsh
  fi

  if command -v starship >/dev/null 2>&1; then
    eval "$(starship init zsh)"
  fi
  if command -v zoxide >/dev/null 2>&1; then
    eval "$(zoxide init zsh)"
  fi

  if command -v eza >/dev/null 2>&1; then
    alias ls='eza --group-directories-first'
    alias ll='eza -lah --group-directories-first'
    alias la='eza -a --group-directories-first'
    alias lt='eza --tree --level=2 --group-directories-first'
  fi
  if command -v bat >/dev/null 2>&1; then
    alias cat='bat --paging=never'
  fi
  if command -v yazi >/dev/null 2>&1; then
    function yy() {
      local tmp cwd
      tmp="$(mktemp -t yazi-cwd.XXXXXX)"
      yazi "$@" --cwd-file="$tmp"
      if [[ -r "$tmp" ]]; then
        cwd="$(cat "$tmp")"
        [[ -n "$cwd" && -d "$cwd" && "$cwd" != "$PWD" ]] && builtin cd -- "$cwd"
      fi
      rm -f -- "$tmp"
    }
  fi
  export USER_SETTING_INSIDE_BLOCK='also keep me'
fi
# <<< Interactive shell quality of life <<<

# iTerm2 shell integration (only in iTerm2)
if [[ -n "${ITERM_SESSION_ID:-}" || "${TERM_PROGRAM:-}" == iTerm.app ]]; then
  [[ -r /Applications/iTerm.app/Contents/Resources/iterm2_shell_integration.zsh ]] && source /Applications/iTerm.app/Contents/Resources/iterm2_shell_integration.zsh
fi
# >>> Robot shell plugins >>>
if [[ -r /opt/homebrew/share/zsh-autosuggestions/zsh-autosuggestions.zsh ]]; then
  source /opt/homebrew/share/zsh-autosuggestions/zsh-autosuggestions.zsh
fi
if [[ -r /opt/homebrew/share/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh ]]; then
  source /opt/homebrew/share/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh
fi
# <<< Robot shell plugins <<<
# User setting after managed blocks must also survive.
export AFTER_MANAGED=retained
'''

GHOSTTY = '''# Loaded only by interactive Ghostty shells.
[[ -o interactive && "${TERM_PROGRAM:-}" == ghostty ]] || return
export STARSHIP_CONFIG="$HOME/.config/ghostty/starship.toml"
export YAZI_CONFIG_HOME="$HOME/.config/ghostty/yazi"
export LG_CONFIG_FILE="$HOME/.config/ghostty/lazygit/config.yml"
export EZA_COLORS='di=1;34:ln=36:ex=32'
if (( $+commands[eza] )); then
  alias ls='eza --icons=auto --color=auto --group-directories-first'
  alias ll='eza --long --header --git --icons=auto --color=auto --group-directories-first --time-style=long-iso'
fi
alias lg='lazygit'
function ghostty-help() { command cat "$HOME/.config/ghostty/help.txt"; }

# Enable installed command completions without changing other terminals.
if (( ! $+functions[compdef] )); then
  autoload -Uz compinit
  compinit -d "$HOME/.config/ghostty/.zcompdump"
fi

if (( $+commands[starship] )); then
  eval "$(starship init zsh)"
fi
'''


class TerminalSetupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="terminal-setup-tests-")
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.ghostty_path = self.home / ".config/ghostty/shell.zsh"
        self.ghostty_path.parent.mkdir(parents=True)
        self.zshrc_path = self.home / ".zshrc"
        self.zshrc_path.write_text(ZSHRC, encoding="utf-8")
        self.ghostty_path.write_text(GHOSTTY, encoding="utf-8")
        self.backups = self.root / "backups"

    def tearDown(self):
        self.temporary.cleanup()

    def test_plan_does_not_write_and_preserves_unrelated_settings(self):
        review = setup.plan(self.home)
        self.assertTrue(review.can_apply, review.errors)
        self.assertTrue(review.changed)
        self.assertEqual(self.zshrc_path.read_text(), ZSHRC)
        after = review.edits[0].after.decode()
        for retained in ("export MY_TERMINAL_CHOICE='keep me'", "export PATH=\"$HOME/.local/bin:$PATH\"",
                         '. "$HOME/.config/example/environment.zsh"', "export USER_SETTING_INSIDE_BLOCK='also keep me'",
                         "export AFTER_MANAGED=retained", "# iTerm2 shell integration (only in iTerm2)"):
            self.assertIn(retained, after)
        self.assertLess(after.index("compinit\n"), after.index("source /opt/homebrew/opt/fzf"))
        self.assertLess(after.index("alias ll='eza -lah"), after.index("source \"$HOME/.config/ghostty/shell.zsh\""))
        self.assertEqual(after.count("starship init zsh"), 1)

    def test_apply_backups_are_exact_and_second_plan_is_idempotent(self):
        self.zshrc_path.chmod(0o640)
        result = setup.apply(setup.plan(self.home), self.backups)
        self.assertEqual(len(result["changed"]), 2)
        backup_dir = Path(result["backup_dir"])
        manifest = json.loads((backup_dir / "manifest.json").read_text())
        originals = {str(self.zshrc_path): ZSHRC.encode(), str(self.ghostty_path): GHOSTTY.encode()}
        for file in manifest["files"]:
            self.assertEqual((backup_dir / file["backup"]).read_bytes(), originals[file["path"]])
            self.assertEqual((backup_dir / file["backup"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.zshrc_path.stat().st_mode & 0o777, 0o640)
        second = setup.plan(self.home)
        self.assertTrue(second.can_apply, second.errors)
        self.assertFalse(second.changed)
        self.assertEqual(setup.apply(second, self.backups)["changed"], [])

    def test_stale_preview_is_rejected_without_backups_or_changes(self):
        review = setup.plan(self.home)
        self.zshrc_path.write_text(ZSHRC + "\n# User edited after preview\n")
        with self.assertRaisesRegex(setup.TerminalSetupError, "changed since preview"):
            setup.apply(review, self.backups)
        self.assertEqual(self.ghostty_path.read_text(), GHOSTTY)
        self.assertFalse(self.backups.exists())

    def test_edited_managed_plugin_guard_requires_review(self):
        setup.apply(setup.plan(self.home), self.backups)
        edited = self.zshrc_path.read_text().replace(
            "# Terminal SSH Manager: interactive plugins\nif [[ -o interactive ]]; then",
            "# Terminal SSH Manager: interactive plugins\nif true; then")
        self.zshrc_path.write_text(edited)
        review = setup.plan(self.home)
        self.assertFalse(review.can_apply)
        self.assertEqual(self.zshrc_path.read_text(), edited)

    def test_unfamiliar_or_symlinked_config_cannot_be_applied(self):
        self.zshrc_path.write_text(ZSHRC.replace("# <<< Robot shell plugins <<<", "# removed marker"))
        review = setup.plan(self.home)
        self.assertFalse(review.can_apply)
        with self.assertRaises(setup.TerminalSetupError):
            setup.apply(review, self.backups)
        self.zshrc_path.unlink()
        source = self.root / "real-zshrc"
        source.write_text(ZSHRC)
        self.zshrc_path.symlink_to(source)
        self.assertFalse(setup.plan(self.home).can_apply)
        self.assertEqual(source.read_text(), ZSHRC)

    def test_mid_commit_failure_restores_already_replaced_file(self):
        real_replace = os.replace
        failed = False

        def fail_second(source, target):
            nonlocal failed
            if Path(target) == self.ghostty_path and not failed:
                failed = True
                raise PermissionError("simulated second target failure")
            return real_replace(source, target)

        with mock.patch.object(setup.os, "replace", side_effect=fail_second):
            with self.assertRaisesRegex(setup.TerminalSetupError, "Previous files restored"):
                setup.apply(setup.plan(self.home), self.backups)
        self.assertEqual(self.zshrc_path.read_text(), ZSHRC)
        self.assertEqual(self.ghostty_path.read_text(), GHOSTTY)
        self.assertFalse(list(self.home.glob(".*.terminal-setup-*")))

    def test_staging_permission_denial_never_changes_targets(self):
        with mock.patch.object(setup, "_stage", side_effect=PermissionError("sandbox denied write")):
            with self.assertRaisesRegex(setup.TerminalSetupError, "No files changed"):
                setup.apply(setup.plan(self.home), self.backups)
        self.assertEqual(self.zshrc_path.read_text(), ZSHRC)
        self.assertEqual(self.ghostty_path.read_text(), GHOSTTY)
        self.assertFalse(self.backups.exists())

    def test_crlf_files_retain_their_newline_style(self):
        self.zshrc_path.write_bytes(ZSHRC.replace("\n", "\r\n").encode())
        review = setup.plan(self.home)
        self.assertTrue(review.can_apply, review.errors)
        result = review.edits[0].after
        self.assertNotIn(b"\n", result.replace(b"\r\n", b""))

    def _shell_fixture(self):
        if not shutil.which("zsh"):
            self.skipTest("zsh is unavailable")
        setup.apply(setup.plan(self.home), self.backups)
        brew = self.root / "brew"
        iterm = self.root / "iterm-integration.zsh"
        iterm.write_text("typeset -g ITERM_INTEGRATION_LOADED=1\n")
        content = self.zshrc_path.read_text().replace("/opt/homebrew", str(brew)).replace(
            "/Applications/iTerm.app/Contents/Resources/iterm2_shell_integration.zsh", str(iterm))
        self.zshrc_path.write_text(content)
        for relative, script in {
            "opt/fzf/shell/key-bindings.zsh": "typeset -g FZF_BINDINGS_LOADED=1\n",
            "opt/fzf/shell/completion.zsh": "(( $+functions[compdef] )) || return 98\ntypeset -g FZF_COMPLETION_LOADED=1\n",
            "share/zsh-autosuggestions/zsh-autosuggestions.zsh": "typeset -g AUTOSUGGESTIONS_LOADED=1\n",
            "share/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh": "typeset -g HIGHLIGHTING_LOADED=1\n",
        }.items():
            target = brew / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(script)
        binary = self.root / "bin"
        binary.mkdir()
        scripts = {
            "starship": "#!/bin/sh\nprintf '%s\\n' 'typeset -gi STARSHIP_INIT_COUNT=$(( ${STARSHIP_INIT_COUNT:-0} + 1 ))'\n",
            "zoxide": "#!/bin/sh\nprintf '%s\\n' 'typeset -gi ZOXIDE_INIT_COUNT=$(( ${ZOXIDE_INIT_COUNT:-0} + 1 ))'\n",
            "eza": "#!/bin/sh\nexit 0\n",
            "bat": "#!/bin/sh\nprintf 'BAD_CAT_ALIAS_OUTPUT'\n",
            "yazi": "#!/bin/sh\nfor arg in \"$@\"; do case \"$arg\" in --cwd-file=*) printf '%s\\n' \"$TEST_YAZI_TARGET\" > \"${arg#--cwd-file=}\";; esac; done\nexit 7\n",
        }
        for name, script in scripts.items():
            target = binary / name
            target.write_text(script)
            target.chmod(0o755)
        return binary

    def _run_shell(self, binary, term, script, interactive=True, inherited=None):
        env = {key: value for key, value in os.environ.items()
               if key not in ("STARSHIP_CONFIG", "YAZI_CONFIG_HOME", "LG_CONFIG_FILE", "ITERM_SESSION_ID")}
        env.update({"HOME": str(self.home), "TERM_PROGRAM": term,
                    "PATH": str(binary) + ":/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "xterm-256color"})
        env.update(inherited or {})
        command = [shutil.which("zsh"), "-f"]
        if interactive:
            command.append("-i")
        command.extend(["-c", 'source "$HOME/.zshrc"\n' + script])
        return subprocess.run(command, env=env, text=True, capture_output=True, timeout=20)

    def test_ghostty_and_iterm_have_one_prompt_and_distinct_aliases(self):
        binary = self._shell_fixture()
        script = '''printf 'PROMPT=%s ZOXIDE=%s FZF=%s AUTO=%s HIGH=%s ITERM=%s CONFIG=%s\\n' "${STARSHIP_INIT_COUNT:-0}" "${ZOXIDE_INIT_COUNT:-0}" "${FZF_COMPLETION_LOADED:-0}" "${AUTOSUGGESTIONS_LOADED:-0}" "${HIGHLIGHTING_LOADED:-0}" "${ITERM_INTEGRATION_LOADED:-0}" "${STARSHIP_CONFIG:-default}"
alias ls ll
'''
        ghostty = self._run_shell(binary, "ghostty", script)
        self.assertEqual(ghostty.returncode, 0, ghostty.stderr)
        self.assertIn("PROMPT=1 ZOXIDE=1 FZF=1 AUTO=1 HIGH=1 ITERM=0", ghostty.stdout)
        self.assertIn("--icons=auto", ghostty.stdout)
        self.assertIn(str(self.home / ".config/ghostty/starship.toml"), ghostty.stdout)
        iterm = self._run_shell(binary, "iTerm.app", script)
        self.assertEqual(iterm.returncode, 0, iterm.stderr)
        self.assertIn("PROMPT=1 ZOXIDE=1 FZF=1 AUTO=1 HIGH=1 ITERM=1 CONFIG=" + str(self.home / ".config/starship.toml"), iterm.stdout)
        self.assertIn("ll='eza -lah --group-directories-first'", iterm.stdout)
        self.assertNotIn("--icons=auto", iterm.stdout)

    def test_iterm_clears_only_inherited_managed_ghostty_paths(self):
        binary = self._shell_fixture()
        inherited = {"STARSHIP_CONFIG": str(self.home / ".config/ghostty/starship.toml"),
                     "YAZI_CONFIG_HOME": str(self.home / ".config/ghostty/yazi"),
                     "LG_CONFIG_FILE": str(self.home / ".config/ghostty/lazygit/config.yml"),
                     "EZA_COLORS": "di=custom-user-color"}
        script = '''printf 'S=%s\\nY=%s\\nL=%s\\nE=%s\\n' "$STARSHIP_CONFIG" "${YAZI_CONFIG_HOME:-unset}" "${LG_CONFIG_FILE:-unset}" "$EZA_COLORS"'''
        result = self._run_shell(binary, "iTerm.app", script, inherited=inherited)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("S=" + str(self.home / ".config/starship.toml"), result.stdout)
        self.assertIn("Y=unset\nL=unset\nE=di=custom-user-color", result.stdout)
        custom = {"STARSHIP_CONFIG": str(self.home / "custom-prompt.toml"),
                  "YAZI_CONFIG_HOME": str(self.home / "custom-yazi"),
                  "LG_CONFIG_FILE": str(self.home / "custom-lazygit.yml")}
        result = self._run_shell(binary, "iTerm.app", script, inherited={**inherited, **custom})
        self.assertEqual(result.returncode, 0, result.stderr)
        for value in custom.values():
            self.assertIn(value, result.stdout)

    def test_noninteractive_shell_does_not_initialize_plugins_or_prompt(self):
        binary = self._shell_fixture()
        result = self._run_shell(binary, "ghostty", '''printf '%s %s %s %s\\n' "${STARSHIP_INIT_COUNT:-0}" "${AUTOSUGGESTIONS_LOADED:-0}" "${HIGHLIGHTING_LOADED:-0}" "${FZF_COMPLETION_LOADED:-0}"''', interactive=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0 0 0 0")

    def test_yazi_directory_change_ignores_cat_alias_and_keeps_exit_status(self):
        binary = self._shell_fixture()
        target = self.home / "directory with spaces"
        target.mkdir()
        script = '''export TEST_YAZI_TARGET="$HOME/directory with spaces"
yy
result=$?
printf 'STATUS=%s DIR=%s\\n' "$result" "$PWD"
'''
        result = self._run_shell(binary, "iTerm.app", script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"STATUS=7 DIR={target}", result.stdout)
        self.assertNotIn("BAD_CAT_ALIAS_OUTPUT", result.stdout)


if __name__ == "__main__":
    unittest.main()
