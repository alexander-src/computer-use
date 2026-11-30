"""App and command allow/deny policy guard for Computer Use MCP.

Configured via comma-separated case-insensitive glob or substring patterns in:
- COMPUTER_USE_ALLOW_APPS: when non-empty, only matching targets are permitted.
- COMPUTER_USE_DENY_APPS: when non-empty, matching targets are always denied.

Deny rules always take precedence over allow rules. When both environment
variables are unset or empty, the policy is permissive with zero behavior change.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import unquote, urlparse

ALLOW_APPS_ENV = "COMPUTER_USE_ALLOW_APPS"
DENY_APPS_ENV = "COMPUTER_USE_DENY_APPS"
VALID_POLICY_KINDS = ("app", "command", "url")

_GLOB_CHARS = ("*", "?", "[")
_EXECUTABLE_SUFFIXES = (".exe", ".app", ".bat", ".cmd", ".com", ".sh")
_SHELL_EXECUTABLES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_LAUNCHER_EXECUTABLES = _SHELL_EXECUTABLES | frozenset({"env", "sudo", "nohup", "setsid", "time", "nice", "ionice", "stdbuf", "flatpak", "open", "start"})
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+://")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\n])")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:\\")
_WIN_UNQUOTED_EXE_RE = re.compile(
    r'^([A-Za-z]:\\[^\n"]+?\.(?:exe|bat|cmd|com|msi))(?=\s|$)(?:\s+(.*))?$',
    re.IGNORECASE,
)


class PolicyViolationError(PermissionError):
    """Raised when an app/window/command action is blocked by AppPolicy."""

    def __init__(
        self,
        message: str,
        *,
        mode: str,
        rule: str | None = None,
        reason: str = "",
        target: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.mode = mode
        self.rule = rule
        self.reason = reason or message
        self.target = dict(target) if target else {}
        self._audited = False


@dataclass(frozen=True)
class PolicyDecision:
    """Result of evaluating a target against an AppPolicy."""

    allowed: bool
    mode: str
    rule: str | None
    reason: str
    candidates: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "rule": self.rule,
            "reason": self.reason,
            "candidates": list(self.candidates),
        }


def parse_policy_patterns(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse comma-separated or sequence policy patterns into deduplicated lowercase tuples."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, Sequence):
        items = []
        for entry in raw:
            if isinstance(entry, str):
                items.extend(entry.split(","))
    else:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        pat = item.strip().lower()
        if pat and pat not in seen:
            seen.add(pat)
            out.append(pat)
    return tuple(out)


def _pattern_matches(candidate: str, pattern: str) -> bool:
    """Match a normalized lowercase candidate against a lowercase glob or substring pattern."""
    if not candidate or not pattern:
        return False
    if any(ch in pattern for ch in _GLOB_CHARS):
        return fnmatch.fnmatchcase(candidate, pattern)
    return pattern in candidate


def _split_command_tokens(command: str | Sequence[str] | None) -> list[str]:
    """Tokenize a shell command string or argv sequence cleanly across POSIX and Windows paths."""
    if command is None:
        return []
    if isinstance(command, (list, tuple)):
        return [str(tok).strip() for tok in command if tok is not None and str(tok).strip()]
    if not isinstance(command, str):
        return []
    text = command.strip()
    if not text:
        return []
    # Handle unquoted Windows paths with spaces like `C:\Program Files\1Password\1Password.exe --silent`.
    m_win = _WIN_UNQUOTED_EXE_RE.match(text)
    if m_win:
        exe_part = m_win.group(1).strip()
        rest_part = (m_win.group(2) or "").strip()
        out_tokens = [exe_part]
        if rest_part:
            out_tokens.extend(_split_command_tokens(rest_part))
        return out_tokens
    # Preserve Windows backslashes (e.g. C:\Program Files\App\App.exe) by using posix=False when NT paths appear.
    use_non_posix = bool(
        _WIN_DRIVE_RE.match(text.lstrip("\"'"))
        or ("\\" in text and any(ext in text.lower() for ext in (".exe", ".bat", ".cmd", ".com", "\\program files", "\\windows")))
    )
    try:
        tokens = shlex.split(text, posix=not use_non_posix)
    except ValueError:
        tokens = text.split()
    cleaned: list[str] = []
    for tok in tokens:
        t = tok.strip()
        if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
            t = t[1:-1].strip()
        if t:
            cleaned.append(t)
    return cleaned


def _path_basename_lower(token: str) -> str:
    """Extract normalized lowercase basename across both POSIX '/' and Windows '\\' separators."""
    s = token.strip().strip("\"'").rstrip("/\\")
    if not s:
        return ""
    parts = re.split(r"[/\\]", s)
    return parts[-1].lower() if parts else ""


def _strip_exe_suffix(name: str) -> str:
    low = name.lower()
    for suffix in _EXECUTABLE_SUFFIXES:
        if low.endswith(suffix) and len(low) > len(suffix):
            return low[: -len(suffix)]
    return low


def _extract_app_bundle_names(token: str) -> list[str]:
    """For macOS .app paths like /Applications/1Password.app/Contents/MacOS/1Password, extract bundle name too."""
    out: list[str] = []
    for part in re.split(r"[/\\]", token.strip().strip("\"'")):
        low = part.lower()
        if low.endswith(".app") and len(low) > 4:
            out.append(low)
            out.append(low[:-4])
    return out


def _unwrap_tokens(tokens: list[str]) -> tuple[str, list[str]]:
    """Return (primary_executable_token, remaining_args) after stripping env vars and transparent launchers."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = _path_basename_lower(tok)
        stem = _strip_exe_suffix(base)
        if stem == "env":
            idx += 1
            while idx < n:
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if sub in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                    idx += 2
                    continue
                if sub.startswith("-") or _ENV_ASSIGN_RE.match(sub):
                    idx += 1
                    continue
                break
            continue
        if stem in ("nohup", "setsid", "time"):
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                idx += 1
            continue
        if stem == "sudo":
            idx += 1
            while idx < n:
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if sub in ("-u", "-g", "-h", "-p", "-C", "-T"):
                    idx += 2
                    continue
                if sub.startswith("-") or _ENV_ASSIGN_RE.match(sub):
                    idx += 1
                    continue
                break
            continue
        if stem in ("nice", "ionice", "stdbuf"):
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                sub = tokens[idx]
                if sub in ("-n", "-c", "-i", "-o", "-e") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            continue
        if stem == "flatpak" and idx + 1 < n and tokens[idx + 1].lower() == "run":
            idx += 2
            while idx < n and tokens[idx].startswith("-"):
                idx += 1
            continue
        if stem == "open":
            # macOS `open -a "1Password"` or `open -na /Applications/Bitwarden.app`
            j = idx + 1
            found_app: str | None = None
            rest: list[str] = []
            while j < n:
                arg = tokens[j]
                if arg in ("-a", "-na", "-ga", "-b") and j + 1 < n:
                    found_app = tokens[j + 1]
                    rest = tokens[j + 2 :]
                    break
                if arg.startswith("-") and "a" in arg[1:] and not arg.startswith("--") and j + 1 < n:
                    found_app = tokens[j + 1]
                    rest = tokens[j + 2 :]
                    break
                j += 1
            if found_app:
                return found_app, rest
            if idx + 1 < n:
                # `open /Applications/Foo.app`
                k = idx + 1
                while k < n and tokens[k].startswith("-"):
                    k += 1
                if k < n:
                    return tokens[k], tokens[k + 1 :]
        if stem == "start":
            idx += 1
            while idx < n and (tokens[idx].startswith("/") or tokens[idx] == ""):
                idx += 1
            continue
        return tok, tokens[idx + 1 :]
    return "", []


def _extract_shell_inner_candidates(primary_base: str, args: list[str]) -> list[str]:
    """For shell commands (bash -c ..., cmd /c ..., pwsh -Command ...), extract inner executable basenames for DENY checks."""
    if primary_base not in _SHELL_EXECUTABLES:
        return []
    payload: str | None = None
    i = 0
    while i < len(args):
        flag = args[i].lower()
        if flag in ("-c", "/c", "/k", "-command", "-lc"):
            if i + 1 < len(args):
                payload = " ".join(args[i + 1 :]) if flag in ("/c", "/k") else args[i + 1]
            break
        if flag.startswith("-") and "c" in flag[1:] and not flag.startswith("--") and i + 1 < len(args):
            payload = args[i + 1]
            break
        i += 1
    if not payload:
        return []
    out: list[str] = []
    for segment in _SHELL_SPLIT_RE.split(payload):
        seg_tokens = _split_command_tokens(segment)
        if not seg_tokens:
            continue
        exe_tok, _ = _unwrap_tokens(seg_tokens)
        if not exe_tok:
            continue
        base = _path_basename_lower(exe_tok)
        if base:
            out.append(base)
            stem = _strip_exe_suffix(base)
            if stem != base:
                out.append(stem)
        out.extend(_extract_app_bundle_names(exe_tok))
    return out


def extract_command_basename(command: str | Sequence[str] | None) -> str:
    """Return the normalized lowercase executable basename for a launch command string or argv list."""
    tokens = _split_command_tokens(command)
    if not tokens:
        return ""
    exe_tok, _ = _unwrap_tokens(tokens)
    if not exe_tok:
        return ""
    return _path_basename_lower(exe_tok)


def _dedupe_lower(values: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for val in values:
        s = val.strip().lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


class AppPolicy:
    """Evaluates app, window title, and launch command targets against allow/deny patterns."""

    def __init__(
        self,
        allow_patterns: str | Sequence[str] | None = None,
        deny_patterns: str | Sequence[str] | None = None,
    ) -> None:
        self.allow: tuple[str, ...] = parse_policy_patterns(allow_patterns)
        self.deny: tuple[str, ...] = parse_policy_patterns(deny_patterns)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AppPolicy":
        src = os.environ if env is None else env
        return cls(
            allow_patterns=src.get(ALLOW_APPS_ENV, ""),
            deny_patterns=src.get(DENY_APPS_ENV, ""),
        )

    @property
    def active(self) -> bool:
        return bool(self.allow or self.deny)

    @property
    def mode(self) -> str:
        if self.allow and self.deny:
            return "allow+deny"
        if self.deny:
            return "deny"
        if self.allow:
            return "allow"
        return "permissive"

    def summary(self, *, include_patterns: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "active": self.active,
            "mode": self.mode,
            "allow_count": len(self.allow),
            "deny_count": len(self.deny),
        }
        if include_patterns:
            out["allow_patterns"] = list(self.allow)
            out["deny_patterns"] = list(self.deny)
        return out

    def _collect_candidates(
        self,
        *,
        app: str | None = None,
        title: str | None = None,
        command: str | Sequence[str] | None = None,
        wait_app: str | None = None,
        window: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        """Return (allow_candidates, deny_candidates, primary_basename)."""
        allow_vals: list[str] = []
        deny_vals: list[str] = []
        primary_base = ""

        if command is not None:
            tokens = _split_command_tokens(command)
            if tokens:
                exe_tok, rest_args = _unwrap_tokens(tokens)
                if exe_tok:
                    primary_base = _path_basename_lower(exe_tok)
                    if primary_base:
                        allow_vals.append(primary_base)
                        deny_vals.append(primary_base)
                        stem = _strip_exe_suffix(primary_base)
                        if stem != primary_base:
                            allow_vals.append(stem)
                            deny_vals.append(stem)
                    for bname in _extract_app_bundle_names(exe_tok):
                        allow_vals.append(bname)
                        deny_vals.append(bname)
                    # Shell inner commands are checked against DENY rules only so `bash -c "firefox; evil"`
                    # can never satisfy an ALLOW="firefox" rule while `bash -c "1password"` is still blocked.
                    deny_vals.extend(_extract_shell_inner_candidates(primary_base, rest_args))

        for field_idx, raw_field in enumerate((app, title)):
            if isinstance(raw_field, str) and raw_field.strip():
                s = raw_field.strip().lower()
                allow_vals.append(s)
                deny_vals.append(s)
                stem = _strip_exe_suffix(s)
                if stem != s:
                    allow_vals.append(stem)
                    deny_vals.append(stem)
                if field_idx == 0 and ("/" in raw_field or "\\" in raw_field or ".app" in s):
                    base = _path_basename_lower(raw_field)
                    if base:
                        allow_vals.append(base)
                        deny_vals.append(base)
                        if not primary_base:
                            primary_base = base
                        bstem = _strip_exe_suffix(base)
                        if bstem != base:
                            allow_vals.append(bstem)
                            deny_vals.append(bstem)
                    for bname in _extract_app_bundle_names(raw_field):
                        allow_vals.append(bname)
                        deny_vals.append(bname)

        # wait_app is checked against DENY rules, but never lets an unallowed launch command bypass ALLOW.
        if isinstance(wait_app, str) and wait_app.strip():
            ws = wait_app.strip().lower()
            deny_vals.append(ws)
            wstem = _strip_exe_suffix(ws)
            if wstem != ws:
                deny_vals.append(wstem)
            if command is None:
                allow_vals.append(ws)
                if wstem != ws:
                    allow_vals.append(wstem)

        if isinstance(window, Mapping):
            for key in ("app", "title"):
                val = window.get(key)
                if isinstance(val, str) and val.strip():
                    s = val.strip().lower()
                    allow_vals.append(s)
                    deny_vals.append(s)
                    stem = _strip_exe_suffix(s)
                    if stem != s:
                        allow_vals.append(stem)
                        deny_vals.append(stem)

        return _dedupe_lower(allow_vals), _dedupe_lower(deny_vals), primary_base

    def check(
        self,
        *,
        app: str | None = None,
        title: str | None = None,
        command: str | Sequence[str] | None = None,
        wait_app: str | None = None,
        window: Mapping[str, Any] | None = None,
        action: str | None = None,
    ) -> PolicyDecision:
        """Evaluate target fields against deny-then-allow rules without raising."""
        if not self.active:
            return PolicyDecision(allowed=True, mode="permissive", rule=None, reason="permissive", candidates=())

        allow_cands, deny_cands, primary_base = self._collect_candidates(
            app=app, title=title, command=command, wait_app=wait_app, window=window,
        )
        act_label = action or "action"

        # 1. Deny rules always take precedence over allow rules.
        for pat in self.deny:
            for cand in deny_cands:
                if _pattern_matches(cand, pat):
                    return PolicyDecision(
                        allowed=False,
                        mode="deny",
                        rule=pat,
                        reason=f"App policy denied {act_label}: target {cand!r} matched deny rule {pat!r}",
                        candidates=deny_cands,
                    )

        # 2. If allow rules are configured, at least one candidate must match.
        if self.allow:
            for pat in self.allow:
                for cand in allow_cands:
                    if _pattern_matches(cand, pat):
                        return PolicyDecision(
                            allowed=True,
                            mode="allow",
                            rule=pat,
                            reason=f"Allowed by rule {pat!r} (matched {cand!r})",
                            candidates=allow_cands,
                        )
            target_desc = primary_base or (allow_cands[0] if allow_cands else "<unspecified>")
            return PolicyDecision(
                allowed=False,
                mode="allow",
                rule=None,
                reason=f"App policy denied {act_label}: target {target_desc!r} did not match any allow rule",
                candidates=allow_cands,
            )

        return PolicyDecision(allowed=True, mode="deny", rule=None, reason="allowed", candidates=deny_cands)

    def enforce(
        self,
        *,
        app: str | None = None,
        title: str | None = None,
        command: str | Sequence[str] | None = None,
        wait_app: str | None = None,
        window: Mapping[str, Any] | None = None,
        action: str | None = None,
    ) -> PolicyDecision:
        """Check target against policy and raise PolicyViolationError if denied."""
        decision = self.check(
            app=app, title=title, command=command, wait_app=wait_app, window=window, action=action,
        )
        if not decision.allowed:
            target_info: dict[str, Any] = {}
            if action:
                target_info["action"] = action
            if command is not None:
                target_info["command_basename"] = extract_command_basename(command)
            if app:
                target_info["app"] = app
            if title:
                target_info["title"] = title
            if isinstance(window, Mapping):
                if window.get("app"):
                    target_info["window_app"] = window.get("app")
                if window.get("title"):
                    target_info["window_title"] = window.get("title")
            raise PolicyViolationError(
                decision.reason,
                mode=decision.mode,
                rule=decision.rule,
                reason=decision.reason,
                target=target_info,
            )
        return decision


def check_app_policy(
    *,
    app: str | None = None,
    title: str | None = None,
    command: str | Sequence[str] | None = None,
    wait_app: str | None = None,
    window: Mapping[str, Any] | None = None,
    action: str | None = None,
    policy: AppPolicy | None = None,
    env: Mapping[str, str] | None = None,
) -> PolicyDecision:
    """Evaluate target against the given AppPolicy or current environment policy."""
    pol = policy if policy is not None else AppPolicy.from_env(env=env)
    return pol.check(app=app, title=title, command=command, wait_app=wait_app, window=window, action=action)


def enforce_app_policy(
    *,
    app: str | None = None,
    title: str | None = None,
    command: str | Sequence[str] | None = None,
    wait_app: str | None = None,
    window: Mapping[str, Any] | None = None,
    action: str | None = None,
    policy: AppPolicy | None = None,
    env: Mapping[str, str] | None = None,
) -> PolicyDecision:
    """Enforce the given AppPolicy or current environment policy, raising PolicyViolationError on denial."""
    pol = policy if policy is not None else AppPolicy.from_env(env=env)
    return pol.enforce(app=app, title=title, command=command, wait_app=wait_app, window=window, action=action)


def detect_policy_target_kind(target: str) -> str:
    """Infer whether a CLI --check-policy target is a 'url', 'command', or 'app'."""
    text = (target or "").strip()
    if not text:
        return "app"
    low = text.lower()
    if _URL_SCHEME_RE.match(text) or low.startswith("mailto:"):
        return "url"
    if (
        "/" in text
        or "\\" in text
        or '"' in text
        or "'" in text
        or any(ch in text for ch in (";", "|", "&"))
        or " -" in text
        or _ENV_ASSIGN_RE.match(text)
        or any(low.endswith(ext) for ext in _EXECUTABLE_SUFFIXES)
    ):
        return "command"
    tokens = _split_command_tokens(text)
    if tokens:
        first_base = _path_basename_lower(tokens[0])
        if first_base in _LAUNCHER_EXECUTABLES or _strip_exe_suffix(first_base) in _LAUNCHER_EXECUTABLES:
            return "command"
    return "app"


def _evaluate_url_policy(pol: AppPolicy, target: str) -> tuple[PolicyDecision, str, str]:
    """Evaluate a URL target against AppPolicy with host-only ALLOW matching and full-URL DENY matching."""
    raw = (target or "").strip()
    if not raw:
        if not pol.active:
            return PolicyDecision(allowed=True, mode="permissive", rule=None, reason="permissive", candidates=()), "", ""
        if pol.allow:
            return PolicyDecision(
                allowed=False,
                mode="allow",
                rule=None,
                reason="App policy denied check-policy:url: target '<unspecified>' did not match any allow rule",
                candidates=(),
            ), "", ""
        return PolicyDecision(allowed=True, mode="deny", rule=None, reason="allowed", candidates=()), "", ""

    parse_input = raw if (_URL_SCHEME_RE.match(raw) or raw.lower().startswith("mailto:")) else f"https://{raw}"
    parsed = urlparse(parse_input)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    netloc_clean = ""
    if parsed.netloc:
        # Strip user:pass@ userinfo so `https://allowed.com@evil.com` can never match ALLOW rules.
        netloc_clean = parsed.netloc.rsplit("@", 1)[-1].strip().lower()

    allow_vals: list[str] = []
    deny_vals: list[str] = []
    basename = host

    if scheme == "file":
        fpath = unquote(parsed.path or "")
        # Normalize Windows file:///C:/... leading slash cleanly.
        if re.match(r"^/[A-Za-z]:[/\\]", fpath):
            fpath = fpath[1:]
        fbase = _path_basename_lower(fpath)
        basename = fbase or host
        if fbase:
            allow_vals.append(fbase)
            deny_vals.append(fbase)
            stem = _strip_exe_suffix(fbase)
            if stem != fbase:
                allow_vals.append(stem)
                deny_vals.append(stem)
        for bname in _extract_app_bundle_names(fpath):
            allow_vals.append(bname)
            deny_vals.append(bname)
    else:
        if host:
            allow_vals.append(host)
            deny_vals.append(host)
        if netloc_clean and netloc_clean != host:
            allow_vals.append(netloc_clean)
            deny_vals.append(netloc_clean)

    # Full URL is evaluated against DENY rules only so query/path tricks cannot spoof ALLOW.
    deny_vals.append(raw.lower())

    allow_cands = _dedupe_lower(allow_vals)
    deny_cands = _dedupe_lower(deny_vals)

    if not pol.active:
        return PolicyDecision(allowed=True, mode="permissive", rule=None, reason="permissive", candidates=deny_cands), basename, host

    for pat in pol.deny:
        for cand in deny_cands:
            if _pattern_matches(cand, pat):
                return PolicyDecision(
                    allowed=False,
                    mode="deny",
                    rule=pat,
                    reason=f"App policy denied check-policy:url: target {cand!r} matched deny rule {pat!r}",
                    candidates=deny_cands,
                ), basename, host

    if pol.allow:
        for pat in pol.allow:
            for cand in allow_cands:
                if _pattern_matches(cand, pat):
                    return PolicyDecision(
                        allowed=True,
                        mode="allow",
                        rule=pat,
                        reason=f"Allowed by rule {pat!r} (matched {cand!r})",
                        candidates=allow_cands,
                    ), basename, host
        target_desc = basename or (allow_cands[0] if allow_cands else "<unspecified>")
        return PolicyDecision(
            allowed=False,
            mode="allow",
            rule=None,
            reason=f"App policy denied check-policy:url: target {target_desc!r} did not match any allow rule",
            candidates=allow_cands,
        ), basename, host

    return PolicyDecision(allowed=True, mode="deny", rule=None, reason="allowed", candidates=deny_cands), basename, host


def evaluate_policy_target(
    target: str,
    *,
    kind: str | None = None,
    policy: AppPolicy | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate a target string against AppPolicy without launching apps or mutating state."""
    if kind is not None:
        resolved_kind = str(kind).strip().lower()
        if resolved_kind not in VALID_POLICY_KINDS:
            raise ValueError(
                f"Unsupported policy check kind: {kind!r} (expected one of: {', '.join(VALID_POLICY_KINDS)})"
            )
    else:
        resolved_kind = detect_policy_target_kind(target)

    pol = policy if policy is not None else AppPolicy.from_env(env=env)
    host = ""

    if resolved_kind == "command":
        basename = extract_command_basename(target)
        decision = pol.check(command=target, action="check-policy:command")
        if not decision.candidates:
            _, deny_cands, _ = pol._collect_candidates(command=target)
            cands = list(deny_cands)
        else:
            cands = list(decision.candidates)
    elif resolved_kind == "url":
        decision, basename, host = _evaluate_url_policy(pol, target)
        cands = list(decision.candidates)
    else:
        basename = _path_basename_lower(target)
        decision = pol.check(app=target, action="check-policy:app")
        if not decision.candidates:
            _, deny_cands, _ = pol._collect_candidates(app=target)
            cands = list(deny_cands)
        else:
            cands = list(decision.candidates)

    out: dict[str, Any] = {
        "allowed": decision.allowed,
        "verdict": "ALLOWED" if decision.allowed else "DENIED",
        "target": target,
        "kind": resolved_kind,
        "basename": basename,
        "mode": decision.mode,
        "policy_mode": pol.mode,
        "matched_rule": decision.rule,
        "rule": decision.rule,
        "reason": decision.reason,
        "candidates": cands,
        "allow_patterns": list(pol.allow),
        "deny_patterns": list(pol.deny),
    }
    if resolved_kind == "url" and host:
        out["host"] = host
    return out


def format_policy_check_text(report: Mapping[str, Any]) -> str:
    """Format an evaluate_policy_target report into concise human-readable text."""
    verdict = str(report.get("verdict") or ("ALLOWED" if report.get("allowed") else "DENIED"))
    rule = report.get("matched_rule")
    rule_part = f" rule={rule!r}" if rule else ""
    lines = [
        f"Policy check [{verdict}]: kind={report.get('kind')} "
        f"basename={report.get('basename') or '<none>'} "
        f"mode={report.get('mode')}{rule_part}",
        f"  target: {report.get('target')}",
        f"  reason: {report.get('reason')}",
    ]
    cands = report.get("candidates")
    if cands:
        lines.append("  candidates: " + ", ".join(str(c) for c in cands))
    return "\n".join(lines)


def run_check_policy(
    target: str,
    *,
    kind: str | None = None,
    as_json: bool = False,
    policy: AppPolicy | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Evaluate policy for a target, print text or JSON verdict, and return 0 if allowed else 2."""
    report = evaluate_policy_target(target, kind=kind, policy=policy, env=env)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_policy_check_text(report))
    return 0 if report["allowed"] else 2
