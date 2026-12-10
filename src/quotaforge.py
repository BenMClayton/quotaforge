#!/usr/bin/env python3
"""QuotaForge: spend expiring Codex capacity on allowlisted GitHub repositories."""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import math
import os
import pathlib
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable


APP_NAME = "QuotaForge"
VERSION = "0.1.0"
DEFAULT_DATA = pathlib.Path.home() / ".quotaforge"
DEFAULT_CONFIG = DEFAULT_DATA / "config.json"
GITHUB_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SESSION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
SENSITIVE_NAMES = re.compile(
    r"(^|/)(\.env(rc)?($|[./_-])|[^/]+\.env($|[._-])|\.(aws|ssh)($|/)|\.(npmrc|netrc|pypirc|git-credentials)$|credentials?($|[./_-])|secrets?($|[./_-])|auth\.json$|id_(rsa|dsa|ecdsa|ed25519)$)|\.(pem|pfx|p12|p8|key)$",
    re.IGNORECASE,
)


class QuotaForgeError(RuntimeError):
    pass


class CycleAlreadyRunning(QuotaForgeError):
    pass


class CyclePaused(QuotaForgeError):
    def __init__(self, reason: str, session_id: str | None):
        super().__init__(reason)
        self.reason = reason
        self.session_id = session_id


@dataclass(frozen=True)
class RepoSpec:
    url: str
    owner: str
    repo: str
    branch: str | None

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True)
class Window:
    name: str
    used_percent: float
    resets_at: int
    duration_minutes: int

    def minutes_remaining(self, now: float | None = None) -> float:
        return (self.resets_at - (time.time() if now is None else now)) / 60


@dataclass(frozen=True)
class PacingPlan:
    weekly: Window
    short: Window | None
    weekly_progress_percent: float
    weekly_cap_percent: float
    final_drain: bool
    budget_available: bool
    eligible: bool
    reason: str


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def load_config(path: pathlib.Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise QuotaForgeError(f"Config not found: {path}. Run install.ps1 first.") from exc
    except UnicodeDecodeError as exc:
        raise QuotaForgeError(f"Config is not valid UTF-8: {path}") from exc
    except json.JSONDecodeError as exc:
        raise QuotaForgeError(f"Invalid JSON in {path}: {exc}") from exc
    except OSError as exc:
        raise QuotaForgeError(f"Cannot read config: {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise QuotaForgeError("Config root must be an object.")
    return config


def trigger_config(config: dict[str, Any]) -> dict[str, Any]:
    trigger = config.get("trigger", {})
    if not isinstance(trigger, dict):
        raise QuotaForgeError("Config trigger must be an object.")
    return trigger


def push_enabled(config: dict[str, Any]) -> bool:
    behavior = config.get("behavior", {})
    if not isinstance(behavior, dict) or not isinstance(behavior.get("push", True), bool):
        raise QuotaForgeError("Config behavior.push must be a boolean.")
    return behavior.get("push", True)


def notifications_config(config: dict[str, Any]) -> dict[str, Any]:
    notifications = config.get("notifications", {})
    if not isinstance(notifications, dict):
        raise QuotaForgeError("Config notifications must be an object.")
    return notifications


def minimum_idle_minutes(trigger: dict[str, Any]) -> float:
    value = trigger.get("minimumIdleMinutes", 20)
    if isinstance(value, bool):
        raise QuotaForgeError("minimumIdleMinutes must be a finite, non-negative number.")
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("minimumIdleMinutes must be a finite, non-negative number.") from exc
    if not math.isfinite(value) or value < 0:
        raise QuotaForgeError("minimumIdleMinutes must be a finite, non-negative number.")
    return value


def minutes_before_reset(trigger: dict[str, Any]) -> float:
    if isinstance(trigger.get("minutesBeforeReset", 30), bool):
        raise QuotaForgeError("minutesBeforeReset must be a finite, non-negative number.")
    try:
        value = float(trigger.get("minutesBeforeReset", 30))
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("minutesBeforeReset must be a finite, non-negative number.") from exc
    if not math.isfinite(value) or value < 0:
        raise QuotaForgeError("minutesBeforeReset must be a finite, non-negative number.")
    return value


def safety_buffer_minutes(trigger: dict[str, Any]) -> float:
    value = trigger.get("safetyBufferMinutes", 3)
    if isinstance(value, bool):
        raise QuotaForgeError("safetyBufferMinutes must be a finite, non-negative number.")
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("safetyBufferMinutes must be a finite, non-negative number.") from exc
    if not math.isfinite(value) or value < 0:
        raise QuotaForgeError("safetyBufferMinutes must be a finite, non-negative number.")
    return value


def pacing_headroom_percent(trigger: dict[str, Any]) -> float:
    value = trigger.get("pacingHeadroomPercent", 5)
    if isinstance(value, bool):
        raise QuotaForgeError("pacingHeadroomPercent must be a finite, non-negative number.")
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("pacingHeadroomPercent must be a finite, non-negative number.") from exc
    if not math.isfinite(value) or value < 0:
        raise QuotaForgeError("pacingHeadroomPercent must be a finite, non-negative number.")
    return value


def bootstrap_allowance_percent(trigger: dict[str, Any]) -> float:
    if isinstance(trigger.get("bootstrapAllowancePercent", 3), bool):
        raise QuotaForgeError("bootstrapAllowancePercent must be between 0 and 100.")
    try:
        value = float(trigger.get("bootstrapAllowancePercent", 3))
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("bootstrapAllowancePercent must be between 0 and 100.") from exc
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise QuotaForgeError("bootstrapAllowancePercent must be between 0 and 100.")
    return value


def minimum_remaining_percent(trigger: dict[str, Any]) -> float:
    value = trigger.get("minimumRemainingPercent", 1)
    if isinstance(value, bool):
        raise QuotaForgeError("minimumRemainingPercent must be between 0 and 100.")
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("minimumRemainingPercent must be between 0 and 100.") from exc
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise QuotaForgeError("minimumRemainingPercent must be between 0 and 100.")
    return value


def target_used_percent(trigger: dict[str, Any]) -> float:
    if isinstance(trigger.get("targetUsedPercent", 99), bool):
        raise QuotaForgeError("targetUsedPercent must be between 0 and 100.")
    try:
        value = float(trigger.get("targetUsedPercent", 99))
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("targetUsedPercent must be between 0 and 100.") from exc
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise QuotaForgeError("targetUsedPercent must be between 0 and 100.")
    return value


def max_cycle_minutes(trigger: dict[str, Any]) -> float:
    if isinstance(trigger.get("maxCycleMinutes", 25), bool):
        raise QuotaForgeError("maxCycleMinutes must be a finite, positive number.")
    try:
        value = float(trigger.get("maxCycleMinutes", 25))
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("maxCycleMinutes must be a finite, positive number.") from exc
    if not math.isfinite(value) or value <= 0:
        raise QuotaForgeError("maxCycleMinutes must be a finite, positive number.")
    return value


def max_turns_per_cycle(trigger: dict[str, Any]) -> int:
    value = trigger.get("maxTurnsPerCycle", 1)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise QuotaForgeError("maxTurnsPerCycle must be a positive integer.")
    return value


def final_weekly_drain_minutes(trigger: dict[str, Any]) -> float:
    if isinstance(trigger.get("finalWeeklyDrainMinutes", 180), bool):
        raise QuotaForgeError("finalWeeklyDrainMinutes must be a finite, non-negative number.")
    try:
        value = float(trigger.get("finalWeeklyDrainMinutes", 180))
    except (TypeError, ValueError) as exc:
        raise QuotaForgeError("finalWeeklyDrainMinutes must be a finite, non-negative number.") from exc
    if not math.isfinite(value) or value < 0:
        raise QuotaForgeError("finalWeeklyDrainMinutes must be a finite, non-negative number.")
    return value


def weekly_window_minimum_minutes(trigger: dict[str, Any]) -> int:
    value = trigger.get("weeklyWindowMinimumMinutes", 8640)
    if isinstance(value, bool) or not isinstance(value, int) or value < 8640:
        raise QuotaForgeError("weeklyWindowMinimumMinutes must be an integer of at least 8640.")
    return value


def normalize_github_url(raw: str) -> RepoSpec:
    # urlsplit silently removes some control characters; trimming whitespace
    # would also make malformed entries appear to be exact GitHub URLs.
    if raw != raw.strip() or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise QuotaForgeError("Invalid GitHub URL.")
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise QuotaForgeError("Invalid GitHub URL.") from None
    if parsed.scheme != "https" or parsed.hostname != "github.com":
        raise QuotaForgeError("Only exact https://github.com URLs are allowed.")
    if (
        parsed.netloc.lower() != "github.com"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or port is not None
    ):
        raise QuotaForgeError("Credentials, ports, queries, and fragments are forbidden.")
    path = parsed.path.removeprefix("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not GITHUB_RE.fullmatch(path):
        raise QuotaForgeError("Expected https://github.com/OWNER/REPO[.git].")
    owner, repo = path.split("/", 1)
    if owner in {".", ".."} or repo in {".", ".."}:
        raise QuotaForgeError("Expected https://github.com/OWNER/REPO[.git].")
    canonical = f"https://github.com/{owner}/{repo}.git"
    return RepoSpec(canonical, owner, repo, None)


def enabled_repos(config: dict[str, Any]) -> list[RepoSpec]:
    results: list[RepoSpec] = []
    seen_urls: set[str] = set()
    entries = config.get("whitelist", [])
    if not isinstance(entries, list):
        raise QuotaForgeError("Config whitelist must be a list.")
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            continue
        spec = normalize_github_url(str(entry.get("url", "")))
        if spec.url.lower() in seen_urls:
            raise QuotaForgeError(f"Duplicate enabled repository in allowlist: {spec.slug}")
        seen_urls.add(spec.url.lower())
        branch = entry.get("branch")
        if branch is not None and (
            not isinstance(branch, str)
            or not branch
            or branch.startswith("-")
            or not re.fullmatch(r"[A-Za-z0-9._/-]+", branch)
            or run(
                [command_path("git"), "check-ref-format", "--branch", branch],
                check=False,
            ).returncode != 0
        ):
            raise QuotaForgeError(f"Unsafe branch name for {spec.slug}: {branch}")
        results.append(RepoSpec(spec.url, spec.owner, spec.repo, branch))
    return results


def bundled_codex_path(local_app_data: pathlib.Path | None = None) -> str | None:
    root = local_app_data or pathlib.Path(os.environ.get("LOCALAPPDATA", ""))
    native_root = root / "OpenAI" / "Codex" / "bin"
    native_candidates = []
    for path in native_root.glob("*/codex.exe"):
        try:
            native_candidates.append((path.stat().st_mtime, path))
        except OSError:
            # An app update can remove a runtime after glob discovers it.
            continue
    return str(max(native_candidates, key=lambda item: item[0])[1]) if native_candidates else None


def command_path(name: str) -> str:
    # Scheduled Tasks inherit a different PATH from the desktop app. Prefer the
    # app-bundled Codex so automation does not silently select an older npm CLI.
    if os.name == "nt" and name == "codex":
        bundled = bundled_codex_path()
        if bundled:
            return bundled
    candidates = [f"{name}.exe", f"{name}.cmd", name] if os.name == "nt" else [name]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    if os.name == "nt" and name == "codex":
        app_data = pathlib.Path(os.environ.get("APPDATA", ""))
        npm_launcher = app_data / "npm" / "codex.cmd"
        if npm_launcher.is_file():
            return str(npm_launcher)
    raise QuotaForgeError(f"Required command not found: {name}")


def write_fatal_log(config_path: pathlib.Path, exc: BaseException) -> None:
    """Best-effort diagnostics for background launches that have no console."""
    try:
        log_path = config_path.parent / "logs" / "fatal.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "time": utc_now(),
            "event": "fatal",
            "error": str(exc),
            "type": type(exc).__name__,
            "python": sys.executable,
            "traceback": traceback.format_exc(limit=8),
        }
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def hidden_process_flags() -> int:
    """Prevent every child process from allocating a visible Windows console."""
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def run(
    args: list[str], cwd: pathlib.Path | None = None, check: bool = True, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        shell=False,
        creationflags=hidden_process_flags(),
    )
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise QuotaForgeError(f"Command failed ({result.returncode}): {args[0]}\n{detail}")
    return result


def codex_auth_mode() -> str:
    result = run([command_path("codex"), "login", "status"], check=False, timeout=30)
    combined = f"{result.stdout}\n{result.stderr}".strip()
    if result.returncode != 0:
        raise QuotaForgeError("Codex is not authenticated. Run 'codex login'.")
    if "ChatGPT" not in combined:
        raise QuotaForgeError(
            "QuotaForge requires a ChatGPT Codex login and refuses API-key billing. "
            f"Current status: {combined}"
        )
    return combined


def codex_runtime_info() -> tuple[str, str]:
    executable = command_path("codex")
    result = run([executable, "--version"], timeout=30)
    version = (result.stdout or result.stderr).strip()
    if not version:
        raise QuotaForgeError("Codex returned no version information.")
    return executable, version


def app_server_request(
    method: str, params: dict[str, Any] | None = None, timeout: float = 20
) -> dict[str, Any]:
    codex = command_path("codex")
    proc = subprocess.Popen(
        [codex, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        creationflags=hidden_process_flags(),
    )
    assert proc.stdin and proc.stdout
    stderr_tail = [""]

    def drain_stderr() -> None:
        if proc.stderr:
            for chunk in iter(lambda: proc.stderr.read(4096), ""):
                stderr_tail[0] = (stderr_tail[0] + chunk)[-2000:]

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()
    messages = [
        {
            "method": "initialize",
            "id": 1,
            "params": {
                "clientInfo": {"name": "quotaforge", "title": APP_NAME, "version": VERSION}
            },
        },
        {"method": "initialized", "params": {}},
        {"method": method, "id": 2, "params": params or {}},
    ]
    try:
        try:
            for message in messages:
                proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
                proc.stdin.flush()
        except BrokenPipeError as exc:
            raise QuotaForgeError("Codex app-server closed its input before responding.") from exc
        responses: queue.Queue[str | None] = queue.Queue()

        def read_responses() -> None:
            for line in proc.stdout:
                responses.put(line)
            responses.put(None)

        threading.Thread(target=read_responses, daemon=True).start()
        deadline = time.monotonic() + timeout
        stream_closed = False
        while True:
            if time.monotonic() >= deadline:
                break
            try:
                line = responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                stream_closed = True
                break
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                raise QuotaForgeError("Codex app-server returned a non-object response.")
            if payload.get("id") == 1 and "error" in payload:
                raise QuotaForgeError(f"Codex app-server initialization failed: {payload['error']}")
            if payload.get("id") == 2:
                if "error" in payload:
                    raise QuotaForgeError(f"Codex app-server error: {payload['error']}")
                result = payload.get("result")
                if not isinstance(result, dict):
                    raise QuotaForgeError("Codex app-server returned an invalid result.")
                return result
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        stderr_thread.join(timeout=1)
    stderr = stderr_tail[0]
    if stream_closed:
        raise QuotaForgeError(f"Codex app-server exited without a response. {stderr}")
    raise QuotaForgeError(f"Timed out reading Codex app-server. {stderr}")


def read_windows() -> tuple[dict[str, Any], list[Window]]:
    payload = app_server_request("account/rateLimits/read")
    raw_limits = payload.get("rateLimitsByLimitId")
    if (raw_limits is None or raw_limits == {}) and payload.get("rateLimits"):
        raw_limits = {"codex": payload["rateLimits"]}
    if not isinstance(raw_limits, dict):
        raise QuotaForgeError("Codex returned invalid quota limits; failing closed.")
    windows: list[Window] = []
    for limit_id, limit in raw_limits.items():
        if not isinstance(limit, dict):
            raise QuotaForgeError("Codex returned invalid quota limits; failing closed.")
        for bucket in ("primary", "secondary"):
            value = limit.get(bucket)
            if value is None:
                continue
            if not isinstance(value, dict):
                raise QuotaForgeError("Codex returned an invalid quota window; failing closed.")
            if value.get("usedPercent") is None or value.get("resetsAt") is None:
                raise QuotaForgeError("Codex returned an incomplete quota window; failing closed.")
            if isinstance(value["usedPercent"], bool):
                raise QuotaForgeError("Codex returned an invalid quota usage percentage.")
            try:
                used_percent = float(value["usedPercent"])
            except (TypeError, ValueError) as exc:
                raise QuotaForgeError("Codex returned an invalid quota usage percentage.") from exc
            if not math.isfinite(used_percent) or not 0 <= used_percent <= 100:
                raise QuotaForgeError("Codex returned an invalid quota usage percentage.")
            reset = value["resetsAt"]
            duration = value.get("windowDurationMins")
            if any(
                isinstance(item, bool)
                or (isinstance(item, float) and not item.is_integer())
                for item in (reset, duration)
            ):
                raise QuotaForgeError("Codex returned invalid quota window timing.")
            try:
                resets_at = int(reset)
                duration_minutes = int(duration or 0)
            except (TypeError, ValueError, OverflowError) as exc:
                raise QuotaForgeError("Codex returned invalid quota window timing.") from exc
            if resets_at <= 0 or duration_minutes <= 0:
                raise QuotaForgeError("Codex returned invalid quota window timing.")
            try:
                dt.datetime.fromtimestamp(resets_at, dt.timezone.utc)
            except (OverflowError, OSError, ValueError) as exc:
                raise QuotaForgeError("Codex returned invalid quota window timing.") from exc
            windows.append(
                Window(
                    f"{limit_id}:{bucket}",
                    used_percent,
                    resets_at,
                    duration_minutes,
                )
            )
    if not windows:
        raise QuotaForgeError("Codex returned no readable ChatGPT quota windows; failing closed.")
    return payload, windows


def idle_minutes() -> float:
    if os.name != "nt":
        return 0.0

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    elapsed_ms = (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 60000


def build_pacing_plan(
    windows: list[Window],
    *,
    minutes_before_short_reset: float,
    target_used: float,
    minimum_remaining: float,
    pacing_headroom: float,
    bootstrap_allowance: float,
    final_drain_minutes: float,
    minimum_weekly_duration: int,
    now: float | None = None,
) -> PacingPlan:
    """Limit autonomous use to a gradually increasing weekly budget."""
    current_time = time.time() if now is None else now
    weekly_candidates = [
        window for window in windows if window.duration_minutes >= minimum_weekly_duration
    ]
    if not weekly_candidates:
        raise QuotaForgeError("No weekly Codex quota window was found; failing closed.")
    weekly = max(weekly_candidates, key=lambda item: item.duration_minutes)
    weekly_remaining = weekly.minutes_remaining(current_time)
    if weekly_remaining <= 0:
        raise QuotaForgeError("The weekly quota window is stale; waiting for refreshed usage data.")

    elapsed_minutes = max(0.0, weekly.duration_minutes - weekly_remaining)
    progress = min(1.0, elapsed_minutes / weekly.duration_minutes)
    progress_percent = progress * 100
    final_drain = weekly_remaining <= final_drain_minutes
    if final_drain:
        cap = target_used
    else:
        # A completely unused rolling window may report a reset time that keeps
        # moving forward until its first token is spent. Give the first expiring
        # short window a small, fixed budget so weekly pacing can get anchored.
        linear_cap = target_used * progress - pacing_headroom
        cap = max(0.0, min(target_used, max(bootstrap_allowance, linear_cap)))

    limit_id = weekly.name.split(":", 1)[0]
    short_candidates = [
        window
        for window in windows
        if window.name.split(":", 1)[0] == limit_id
        and window.duration_minutes < weekly.duration_minutes
        and 0 < window.minutes_remaining(current_time) <= minutes_before_short_reset
        and window.used_percent < target_used
        and 100 - window.used_percent >= minimum_remaining
    ]
    short = min(short_candidates, key=lambda item: item.resets_at) if short_candidates else None
    budget_available = (
        weekly.used_percent < cap and (100 - weekly.used_percent) >= minimum_remaining
    )
    if not budget_available:
        reason = (
            f"Weekly usage {weekly.used_percent:.1f}% is at or ahead of the "
            f"current {cap:.1f}% pacing cap."
        )
    elif not final_drain and short is None:
        reason = "Weekly budget is available, but no short window is close to reset."
    elif final_drain:
        reason = "Final weekly drain window is active and paced budget remains."
    else:
        reason = "Short window is close to reset and paced weekly budget remains."
    return PacingPlan(
        weekly=weekly,
        short=short,
        weekly_progress_percent=progress_percent,
        weekly_cap_percent=cap,
        final_drain=final_drain,
        budget_available=budget_available,
        eligible=budget_available and (final_drain or short is not None),
        reason=reason,
    )


class JsonLogger:
    def __init__(self, path: pathlib.Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path

    def write(self, event: str, **fields: Any) -> None:
        record = {"time": utc_now(), "event": event, **fields}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(json.dumps(record, ensure_ascii=False))


def notify(config: dict[str, Any], title: str, message: str, logger: JsonLogger) -> None:
    notifications = notifications_config(config)
    if notifications.get("windowsBalloon", True) and os.name == "nt":
        try:
            safe_title = title[:63].replace("'", "''")
            safe_message = message[:255].replace("'", "''")
            script = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "Add-Type -AssemblyName System.Drawing;"
                "$n=New-Object System.Windows.Forms.NotifyIcon;"
                "$n.Icon=[System.Drawing.SystemIcons]::Information;"
                f"$n.BalloonTipTitle='{safe_title}';$n.BalloonTipText='{safe_message}';"
                "$n.Visible=$true;$n.ShowBalloonTip(8000);Start-Sleep -Seconds 9;$n.Dispose()"
            )
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=hidden_process_flags(),
            )
        except OSError as exc:
            logger.write("notification_failed", error=str(exc))
    webhook = os.environ.get("QUOTAFORGE_WEBHOOK_URL") or notifications.get("webhookUrl")
    if webhook:
        try:
            data = json.dumps({"title": title, "message": message, "source": APP_NAME}).encode()
            request = urllib.request.Request(
                webhook, data=data, headers={"Content-Type": "application/json"}, method="POST"
            )
            with urllib.request.urlopen(request, timeout=10):
                pass
        except Exception as exc:  # Notification failure must not corrupt a completed run.
            logger.write("notification_failed", error=str(exc))


def git(
    repo: pathlib.Path, *args: str, check: bool = True, timeout: int = 120, raw: bool = False
) -> str:
    output = run([command_path("git"), *args], cwd=repo, check=check, timeout=timeout).stdout
    return output if raw else output.strip()


def verify_push_remote(repo: pathlib.Path, spec: RepoSpec) -> None:
    urls = git(repo, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1:
        raise QuotaForgeError(
            f"Push remote changed for {spec.slug}; expected one destination: {spec.url}"
        )
    push_remote = normalize_github_url(urls[0])
    if push_remote.url.lower() != spec.url.lower():
        raise QuotaForgeError(
            f"Push remote changed for {spec.slug}; expected {spec.url}, found {push_remote.url}"
        )


def continuation_file(data_dir: pathlib.Path, spec: RepoSpec) -> pathlib.Path:
    return data_dir / "continuations" / spec.owner / f"{spec.repo}.json"


def load_continuation(data_dir: pathlib.Path, spec: RepoSpec) -> dict[str, Any] | None:
    path = continuation_file(data_dir, spec)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise QuotaForgeError(f"Continuation state is not valid UTF-8 for {spec.slug}.") from exc
    except json.JSONDecodeError as exc:
        raise QuotaForgeError(f"Invalid continuation state for {spec.slug}: {exc}") from exc
    except OSError as exc:
        raise QuotaForgeError(f"Cannot read continuation state for {spec.slug}: {exc}") from exc
    if not isinstance(value, dict) or value.get("repo") != spec.slug:
        raise QuotaForgeError(f"Invalid continuation state for {spec.slug}.")
    required = ("runId", "targetBranch", "workBranch", "baseCommit", "preflightCommit")
    if any(not isinstance(value.get(key), str) or not value[key] for key in required):
        raise QuotaForgeError(f"Incomplete continuation state for {spec.slug}.")
    if not value["workBranch"].startswith("quotaforge/wip/"):
        raise QuotaForgeError(f"Unsafe continuation branch for {spec.slug}.")
    session_id = value.get("sessionId")
    if session_id is not None and (
        not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id)
    ):
        raise QuotaForgeError(f"Invalid Codex session ID for {spec.slug}.")
    if value.get("phase", "working") not in {"working", "ready_to_push"}:
        raise QuotaForgeError(f"Invalid continuation phase for {spec.slug}.")
    return value


def save_continuation(data_dir: pathlib.Path, spec: RepoSpec, value: dict[str, Any]) -> None:
    save_state(continuation_file(data_dir, spec), value)


def clear_continuation(data_dir: pathlib.Path, spec: RepoSpec) -> None:
    path = continuation_file(data_dir, spec)
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def managed_checkout(
    data_dir: pathlib.Path,
    spec: RepoSpec,
    logger: JsonLogger,
    continuation: dict[str, Any] | None = None,
) -> pathlib.Path:
    root = (data_dir / "repos").resolve()
    repo = (root / spec.owner / spec.repo).resolve()
    if root not in repo.parents:
        raise QuotaForgeError(f"Unsafe checkout path: {repo}")
    if not repo.exists():
        repo.parent.mkdir(parents=True, exist_ok=True)
        run([command_path("git"), "clone", "--", spec.url, str(repo)], timeout=300)
        logger.write("cloned", repo=spec.slug, path=str(repo))
    git_dir = repo / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        raise QuotaForgeError(f"Managed path is not an independent Git checkout: {repo}")

    remote = normalize_github_url(git(repo, "remote", "get-url", "origin"))
    if remote.url.lower() != spec.url.lower():
        raise QuotaForgeError(f"Remote changed for {spec.slug}; expected {spec.url}, found {remote.url}")
    verify_push_remote(repo, spec)
    if continuation:
        current_branch = git(repo, "branch", "--show-current")
        if current_branch != continuation["workBranch"]:
            raise QuotaForgeError(
                f"Continuation branch changed for {spec.slug}; expected "
                f"{continuation['workBranch']}, found {current_branch or 'detached HEAD'}."
            )
        head = git(repo, "rev-parse", "HEAD")
        if head != continuation["preflightCommit"] and continuation.get("phase") != "ready_to_push":
            raise QuotaForgeError(f"Continuation history changed unexpectedly for {spec.slug}.")
        return repo
    if git(repo, "status", "--porcelain"):
        raise QuotaForgeError(f"Managed checkout is dirty; refusing to proceed: {repo}")
    git(repo, "fetch", "--prune", "origin", timeout=300)
    if spec.branch:
        git(repo, "switch", spec.branch)
    current_branch = git(repo, "branch", "--show-current")
    if not current_branch:
        raise QuotaForgeError(f"Detached HEAD is not supported for {spec.slug}.")
    git(repo, "merge", "--ff-only", f"refs/remotes/origin/{current_branch}", timeout=300)
    if git(repo, "rev-parse", "HEAD") != git(
        repo, "rev-parse", f"refs/remotes/origin/{current_branch}"
    ):
        raise QuotaForgeError(
            f"Managed branch has local commits absent from origin/{current_branch}; "
            f"refusing to proceed for {spec.slug}."
        )
    return repo


def write_schema(path: pathlib.Path) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "summary": {"type": "string"},
            "tests": {"type": "string"},
            "noChange": {"type": "boolean"},
        },
        "required": ["title", "summary", "tests", "noChange"],
        "additionalProperties": False,
    }
    path.write_text(json.dumps(schema), encoding="utf-8")


def improvement_prompt(run_id: str) -> str:
    return f"""You are running as QuotaForge autonomous maintenance cycle {run_id}.
Inspect this repository and implement exactly one small, high-value improvement that is safe to
ship without product-owner input. Prefer a concrete bug fix, missing regression test, reliability
improvement, developer-experience improvement, or precise documentation correction supported by
the repository. Read and obey repository instructions. Keep the change tightly scoped. Run the
most relevant available checks. Do not commit, push, create branches, modify Git configuration,
read files outside this repository, add secrets, or change credential/key files. Do not make a
change merely to consume capacity; if no justified safe improvement exists, leave the tree clean.
Return the required JSON with a short title, useful summary, tests run/results, and noChange."""


def continuation_prompt(run_id: str) -> str:
    return f"""Continue QuotaForge autonomous maintenance cycle {run_id} from where it paused.
Inspect the existing working-tree changes, finish exactly the same small improvement, and run the
most relevant checks. Do not commit, push, create branches, modify Git configuration, read files
outside this repository, add secrets, or change credential/key files. If the original improvement
is no longer safe or justified, revert only its working-tree changes and report noChange. Return
the required JSON with a short title, useful summary, tests run/results, and noChange."""


def session_id_from_events(path: pathlib.Path) -> str | None:
    try:
        with path.open(encoding="utf-8", errors="replace") as events:
            for line in events:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "thread.started":
                    session_id = event.get("thread_id") or event.get("threadId")
                    if isinstance(session_id, str) and SESSION_ID_RE.fullmatch(session_id):
                        return session_id
    except FileNotFoundError:
        return None
    return None


def codex_exec_args(
    repo: pathlib.Path,
    config: dict[str, Any],
    run_id: str,
    schema: pathlib.Path,
    output: pathlib.Path,
    session_id: str | None,
) -> list[str]:
    behavior = config.get("behavior", {})
    common = [
        "--json",
        "--output-schema",
        str(schema),
        "--output-last-message",
        str(output),
        "-c",
        'approval_policy="never"',
        "-c",
        f'model_reasoning_effort="{behavior.get("reasoningEffort", "medium")}"',
    ]
    if session_id:
        args = [
            command_path("codex"),
            "exec",
            "resume",
            *common,
            "-c",
            'sandbox_mode="workspace-write"',
        ]
        if behavior.get("model"):
            args += ["--model", str(behavior["model"])]
        return [*args, session_id, continuation_prompt(run_id)]

    args = [
        command_path("codex"),
        "exec",
        *common,
        "--sandbox",
        "workspace-write",
        "-C",
        str(repo),
    ]
    if behavior.get("model"):
        args += ["--model", str(behavior["model"])]
    return [*args, improvement_prompt(run_id)]


def terminate_process(proc: subprocess.Popen[str]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_codex_improvement(
    repo: pathlib.Path,
    config: dict[str, Any],
    run_id: str,
    minimum_idle: float,
    hard_deadline: float,
    session_id: str | None = None,
    on_session_started: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], str | None]:
    # Checkout preparation may have consumed the remaining cycle window.
    if time.monotonic() >= hard_deadline:
        raise CyclePaused("Cycle deadline reached.", session_id)
    if idle_minutes() < minimum_idle:
        raise CyclePaused("User activity detected.", session_id)
    with tempfile.TemporaryDirectory(prefix="quotaforge-") as temp:
        temp_path = pathlib.Path(temp)
        schema = temp_path / "result.schema.json"
        output = temp_path / "result.json"
        events = temp_path / "events.jsonl"
        diagnostics = temp_path / "stderr.log"
        write_schema(schema)
        args = codex_exec_args(repo, config, run_id, schema, output, session_id)
        paused_reason: str | None = None
        discovered_session = session_id
        with events.open("w", encoding="utf-8") as stdout_handle, diagnostics.open(
            "w", encoding="utf-8"
        ) as stderr_handle:
            proc = subprocess.Popen(
                args,
                cwd=str(repo),
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=stdout_handle,
                stderr=stderr_handle,
                shell=False,
                creationflags=hidden_process_flags(),
            )
            try:
                while proc.poll() is None:
                    if discovered_session is None:
                        discovered_session = session_id_from_events(events)
                        if discovered_session and on_session_started:
                            on_session_started(discovered_session)
                    if time.monotonic() >= hard_deadline:
                        paused_reason = "Cycle deadline reached."
                        terminate_process(proc)
                        break
                    if idle_minutes() < minimum_idle:
                        paused_reason = "User activity detected."
                        terminate_process(proc)
                        break
                    time.sleep(2)
            finally:
                if proc.poll() is None:
                    terminate_process(proc)

        final_session = session_id_from_events(events) or discovered_session
        if final_session != discovered_session and final_session and on_session_started:
            on_session_started(final_session)
        discovered_session = final_session
        if paused_reason:
            raise CyclePaused(paused_reason, discovered_session)
        if proc.returncode:
            detail = diagnostics.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise QuotaForgeError(f"Codex run failed ({proc.returncode}): {detail}")
        try:
            result = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QuotaForgeError(f"Codex returned no valid structured result: {exc}") from exc
        if not isinstance(result, dict):
            raise QuotaForgeError("Codex structured result must be a JSON object.")
        if (
            any(not isinstance(result.get(key), str) for key in ("title", "summary", "tests"))
            or not isinstance(result.get("noChange"), bool)
        ):
            raise QuotaForgeError("Codex structured result is missing required fields or types.")
        return result, discovered_session


def changed_paths(repo: pathlib.Path, *, require_staged: bool = False) -> list[str]:
    # List files inside untracked directories so the sensitive-path check sees
    # files such as new-folder/.env before `git add --all` stages them.
    # In -z output, renames and copies have a second, unprefixed source path.
    output = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", raw=True)
    if not output:
        return []
    paths: list[str] = []
    records = output.split("\0")
    index = 0
    while index < len(records) and records[index]:
        record = records[index]
        if require_staged and (record[1] != " " or record[:2] == "??"):
            raise QuotaForgeError("Managed checkout changed while staging; refusing to commit.")
        paths.append(record[3:].replace("\\", "/"))
        if "R" in record[:2] or "C" in record[:2]:
            index += 1
            paths.append(records[index].replace("\\", "/"))
        index += 1
    return paths


def rollback_managed_changes(repo: pathlib.Path, target: str = "HEAD") -> None:
    git(repo, "reset", "--hard", target)
    git(repo, "clean", "-fd")


def abandon_attempt(
    repo: pathlib.Path,
    data_dir: pathlib.Path,
    spec: RepoSpec,
    continuation: dict[str, Any],
) -> None:
    rollback_managed_changes(repo, continuation["baseCommit"])
    git(repo, "switch", continuation["targetBranch"])
    git(repo, "branch", "-D", continuation["workBranch"])
    clear_continuation(data_dir, spec)


def publish_attempt(
    repo: pathlib.Path,
    data_dir: pathlib.Path,
    spec: RepoSpec,
    config: dict[str, Any],
    continuation: dict[str, Any],
) -> dict[str, Any]:
    result = continuation.get("result")
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("commit"), str)
        or not result["commit"]
    ):
        raise QuotaForgeError(f"Completed continuation state is invalid for {spec.slug}.")
    if git(repo, "rev-parse", "HEAD") != git(repo, "rev-parse", "--verify", result["commit"]):
        raise QuotaForgeError(f"Completed continuation history changed for {spec.slug}.")
    if git(repo, "status", "--porcelain"):
        raise QuotaForgeError(f"Completed continuation checkout is dirty for {spec.slug}.")
    if push_enabled(config):
        verify_push_remote(repo, spec)
        git(
            repo,
            "push",
            "origin",
            f"HEAD:{continuation['targetBranch']}",
            timeout=300,
        )
    git(repo, "switch", continuation["targetBranch"])
    git(repo, "merge", "--ff-only", continuation["workBranch"])
    git(repo, "branch", "-D", continuation["workBranch"])
    clear_continuation(data_dir, spec)
    return result


def improve_once(
    data_dir: pathlib.Path,
    spec: RepoSpec,
    config: dict[str, Any],
    logger: JsonLogger,
    minimum_idle: float,
    hard_deadline: float,
    dry_run: bool,
) -> dict[str, Any]:
    continuation = load_continuation(data_dir, spec)
    repo = managed_checkout(data_dir, spec, logger, continuation)
    if dry_run:
        return {
            "repo": spec.slug,
            "dryRun": True,
            "branch": continuation["targetBranch"] if continuation else git(repo, "branch", "--show-current"),
            "wouldResume": bool(continuation),
        }

    if continuation:
        if spec.branch and continuation["targetBranch"] != spec.branch:
            raise QuotaForgeError(
                f"Configured branch changed while {spec.slug} has paused work."
            )
        if continuation.get("phase") == "ready_to_push":
            result = publish_attempt(repo, data_dir, spec, config, continuation)
            logger.write(
                "continuation_published",
                repo=spec.slug,
                runId=continuation["runId"],
                commit=result["commit"],
            )
            return result
        logger.write(
            "continuation_resumed",
            repo=spec.slug,
            runId=continuation["runId"],
            sessionId=continuation.get("sessionId"),
        )
    else:
        target_branch = git(repo, "branch", "--show-current")
        if not target_branch:
            raise QuotaForgeError(f"Detached HEAD is not supported for {spec.slug}.")
        base_commit = git(repo, "rev-parse", "HEAD")
        run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        work_branch = f"quotaforge/wip/{spec.owner}-{spec.repo}-{run_id}"
        git(repo, "switch", "-c", work_branch)
        git(repo, "commit", "--allow-empty", "-m", f"chore(quotaforge): preflight {run_id}")
        preflight_commit = git(repo, "rev-parse", "HEAD")
        continuation = {
            "version": 1,
            "phase": "working",
            "repo": spec.slug,
            "runId": run_id,
            "targetBranch": target_branch,
            "workBranch": work_branch,
            "baseCommit": base_commit,
            "preflightCommit": preflight_commit,
            "sessionId": None,
            "startedAt": utc_now(),
        }
        save_continuation(data_dir, spec, continuation)
        logger.write(
            "preflight_committed",
            repo=spec.slug,
            runId=run_id,
            workBranch=work_branch,
        )

    try:
        def remember_session(session_id: str) -> None:
            if continuation.get("sessionId") != session_id:
                continuation["sessionId"] = session_id
                save_continuation(data_dir, spec, continuation)

        result, session_id = run_codex_improvement(
            repo,
            config,
            continuation["runId"],
            minimum_idle,
            hard_deadline,
            continuation.get("sessionId"),
            remember_session,
        )
    except CyclePaused as exc:
        continuation["sessionId"] = exc.session_id or continuation.get("sessionId")
        continuation["pausedAt"] = utc_now()
        continuation["pauseReason"] = exc.reason
        save_continuation(data_dir, spec, continuation)
        raise
    except Exception:
        abandon_attempt(repo, data_dir, spec, continuation)
        raise

    paths = changed_paths(repo)
    if result.get("noChange") or not paths:
        abandon_attempt(repo, data_dir, spec, continuation)
        logger.write(
            "no_change",
            repo=spec.slug,
            runId=continuation["runId"],
            summary=result.get("summary", ""),
        )
        return {**result, "repo": spec.slug, "runId": continuation["runId"], "noChange": True}
    unsafe = [path for path in paths if SENSITIVE_NAMES.search(path)]
    if unsafe:
        abandon_attempt(repo, data_dir, spec, continuation)
        raise QuotaForgeError(f"Blocked suspicious sensitive paths: {', '.join(unsafe)}")

    git(repo, "add", "--all")
    # Recheck after staging in case files appeared between the first scan and
    # `git add --all`. The commit must use the paths we actually staged.
    staged_paths = changed_paths(repo, require_staged=True)
    unsafe = [path for path in staged_paths if SENSITIVE_NAMES.search(path)]
    if unsafe:
        abandon_attempt(repo, data_dir, spec, continuation)
        raise QuotaForgeError(f"Blocked suspicious sensitive paths: {', '.join(unsafe)}")
    if not staged_paths:
        abandon_attempt(repo, data_dir, spec, continuation)
        logger.write(
            "no_change",
            repo=spec.slug,
            runId=continuation["runId"],
            summary=result.get("summary", ""),
        )
        return {**result, "repo": spec.slug, "runId": continuation["runId"], "noChange": True}
    paths = staged_paths
    title = str(result.get("title") or "autonomous improvement").strip().splitlines()[0][:72]
    git(repo, "commit", "-m", f"fix(quotaforge): {title}")
    commit = git(repo, "rev-parse", "--short", "HEAD")
    completed = {
        **result,
        "repo": spec.slug,
        "runId": continuation["runId"],
        "commit": commit,
        "paths": paths,
    }
    continuation["phase"] = "ready_to_push"
    continuation["sessionId"] = session_id or continuation.get("sessionId")
    continuation["completedAt"] = utc_now()
    continuation["result"] = completed
    save_continuation(data_dir, spec, continuation)
    published = publish_attempt(repo, data_dir, spec, config, continuation)
    logger.write(
        "improvement_committed",
        repo=spec.slug,
        runId=continuation["runId"],
        commit=commit,
        title=title,
        paths=paths,
        tests=result.get("tests", ""),
    )
    return published


def load_state(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    index = value.get("nextRepoIndex", 0)
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        value.pop("nextRepoIndex", None)
    return value


def save_state(path: pathlib.Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(path)


def acquire_lock(path: pathlib.Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            handle.close()
            raise CycleAlreadyRunning("Another QuotaForge cycle is already running.") from exc
    return handle


def status(config_path: pathlib.Path, config: dict[str, Any]) -> int:
    push_enabled(config)
    notifications_config(config)
    auth = codex_auth_mode()
    codex_path, codex_version = codex_runtime_info()
    _, windows = read_windows()
    print(f"Config: {config_path}")
    print(f"Auth: {auth}")
    print(f"Codex: {codex_version} ({codex_path})")
    print(f"Idle: {idle_minutes():.1f} minutes")
    repos = enabled_repos(config)
    print(f"Enabled repositories: {len(repos)}")
    pending: list[tuple[RepoSpec, dict[str, Any]]] = []
    for spec in repos:
        continuation = load_continuation(config_path.parent, spec)
        if continuation:
            pending.append((spec, continuation))
    if pending:
        for spec, continuation in pending:
            print(
                f"Pending continuation: {spec.slug}, phase={continuation.get('phase', 'working')}, "
                f"paused={continuation.get('pauseReason', 'not recorded')}"
            )
    else:
        print("Pending continuations: none")
    for window in sorted(windows, key=lambda item: item.resets_at):
        reset = dt.datetime.fromtimestamp(window.resets_at, dt.timezone.utc).astimezone()
        print(
            f"{window.name}: {window.used_percent:.0f}% used, "
            f"resets {reset.isoformat(timespec='seconds')} ({window.minutes_remaining():.1f} min)"
        )
    trigger = trigger_config(config)
    minimum_idle_minutes(trigger)
    safety_buffer_minutes(trigger)
    max_cycle_minutes(trigger)
    max_turns_per_cycle(trigger)
    plan = build_pacing_plan(
        windows,
        minutes_before_short_reset=minutes_before_reset(trigger),
        target_used=target_used_percent(trigger),
        minimum_remaining=minimum_remaining_percent(trigger),
        pacing_headroom=pacing_headroom_percent(trigger),
        bootstrap_allowance=bootstrap_allowance_percent(trigger),
        final_drain_minutes=final_weekly_drain_minutes(trigger),
        minimum_weekly_duration=weekly_window_minimum_minutes(trigger),
    )
    print(
        f"Weekly pacing: {plan.weekly_progress_percent:.1f}% through week, "
        f"autonomous cap {plan.weekly_cap_percent:.1f}%, eligible={plan.eligible}"
    )
    print(f"Pacing decision: {plan.reason}")
    return 0


def cycle(config_path: pathlib.Path, force: bool, dry_run: bool) -> int:
    config = load_config(config_path)
    push_enabled(config)
    notifications_config(config)
    data_dir = config_path.parent
    logger = JsonLogger(data_dir / "logs" / "quotaforge.jsonl")
    try:
        lock = acquire_lock(data_dir / "quotaforge.lock")
    except CycleAlreadyRunning as exc:
        logger.write("skipped", reason=str(exc))
        return 0
    try:
        repos = enabled_repos(config)
        if not repos:
            logger.write("skipped", reason="No enabled repositories in the allowlist.")
            return 0
        auth = codex_auth_mode()
        logger.write("auth_checked", status=auth)
        codex_path, codex_version = codex_runtime_info()
        logger.write("runtime_checked", path=codex_path, version=codex_version)

        trigger = trigger_config(config)
        minutes_before = minutes_before_reset(trigger)
        minimum_idle = minimum_idle_minutes(trigger)
        target_used = target_used_percent(trigger)
        minimum_remaining = minimum_remaining_percent(trigger)
        pacing_headroom = pacing_headroom_percent(trigger)
        bootstrap_allowance = bootstrap_allowance_percent(trigger)
        final_drain_minutes = final_weekly_drain_minutes(trigger)
        minimum_weekly_duration = weekly_window_minimum_minutes(trigger)
        max_minutes = max_cycle_minutes(trigger)
        max_turns = max_turns_per_cycle(trigger)
        safety_buffer = safety_buffer_minutes(trigger)

        _, windows = read_windows()
        plan = build_pacing_plan(
            windows,
            minutes_before_short_reset=minutes_before,
            target_used=target_used,
            minimum_remaining=minimum_remaining,
            pacing_headroom=pacing_headroom,
            bootstrap_allowance=bootstrap_allowance,
            final_drain_minutes=final_drain_minutes,
            minimum_weekly_duration=minimum_weekly_duration,
        )
        if not plan.budget_available and not (force and dry_run):
            logger.write(
                "skipped",
                reason=plan.reason,
                weeklyUsedPercent=plan.weekly.used_percent,
                weeklyCapPercent=plan.weekly_cap_percent,
            )
            return 0
        if not force and not plan.eligible:
            logger.write("skipped", reason=plan.reason)
            return 0
        if not force and idle_minutes() < minimum_idle:
            logger.write("skipped", reason="Computer is not idle enough.", idleMinutes=idle_minutes())
            return 0

        anchor_reset = (
            plan.weekly.resets_at
            if plan.final_drain
            else plan.short.resets_at
            if plan.short
            else int(time.time() + max_minutes * 60)
        )
        available_seconds = max(0, anchor_reset - time.time() - safety_buffer * 60)
        if available_seconds <= 0 and not dry_run:
            logger.write("skipped", reason="Too close to reset to finish safely.")
            return 0
        hard_deadline = time.monotonic() + min(
            max_minutes * 60, available_seconds if available_seconds > 0 else max_minutes * 60
        )
        state_path = data_dir / "state.json"
        state = load_state(state_path)
        pending_index = next(
            (index for index, repo_spec in enumerate(repos) if continuation_file(data_dir, repo_spec).is_file()),
            None,
        )
        start_index = (
            pending_index
            if pending_index is not None
            else int(state.get("nextRepoIndex", 0)) % len(repos)
        )
        completed: list[dict[str, Any]] = []

        for turn in range(max_turns):
            if time.monotonic() >= hard_deadline:
                break
            if not force and idle_minutes() < minimum_idle:
                logger.write("stopped", reason="User activity detected between turns.")
                break
            _, current_windows = read_windows()
            current_plan = build_pacing_plan(
                current_windows,
                minutes_before_short_reset=minutes_before,
                target_used=target_used,
                minimum_remaining=minimum_remaining,
                pacing_headroom=pacing_headroom,
                bootstrap_allowance=bootstrap_allowance,
                final_drain_minutes=final_drain_minutes,
                minimum_weekly_duration=minimum_weekly_duration,
            )
            if (
                current_plan.weekly.resets_at != plan.weekly.resets_at
                or (not current_plan.budget_available and not (force and dry_run))
            ):
                logger.write(
                    "pacing_cap_reached",
                    weeklyUsedPercent=current_plan.weekly.used_percent,
                    weeklyCapPercent=current_plan.weekly_cap_percent,
                )
                break
            if not force and not current_plan.eligible:
                logger.write("stopped", reason=current_plan.reason)
                break
            selected_index = (start_index + turn) % len(repos)
            spec = repos[selected_index]
            try:
                effective_minimum_idle = 0 if force else minimum_idle
                result = improve_once(
                    data_dir,
                    spec,
                    config,
                    logger,
                    effective_minimum_idle,
                    hard_deadline,
                    dry_run,
                )
                completed.append(result)
            except CyclePaused as exc:
                logger.write(
                    "continuation_paused",
                    repo=spec.slug,
                    reason=exc.reason,
                    sessionId=exc.session_id,
                )
                if not dry_run:
                    state["nextRepoIndex"] = selected_index
                    state["lastRunAt"] = utc_now()
                    save_state(state_path, state)
                break
            except QuotaForgeError as exc:
                logger.write("repo_failed", repo=spec.slug, error=str(exc))
                notify(config, "QuotaForge needs attention", f"{spec.slug}: {exc}", logger)
                state["nextRepoIndex"] = (
                    selected_index
                    if continuation_file(data_dir, spec).is_file()
                    else (selected_index + 1) % len(repos)
                )
            else:
                state["nextRepoIndex"] = (selected_index + 1) % len(repos)
            if not dry_run:
                state["lastRunAt"] = utc_now()
                save_state(state_path, state)
            if dry_run:
                break

        if completed:
            changed = [item for item in completed if item.get("commit")]
            if changed:
                latest = changed[-1]
                notify(
                    config,
                    f"QuotaForge improved {latest['repo']}",
                    f"{latest.get('summary', latest.get('title', 'Improvement complete'))} "
                    f"({latest['commit']})",
                    logger,
                )
            elif not dry_run:
                notify(config, "QuotaForge checked repositories", "No safe change was needed.", logger)
        logger.write("cycle_completed", attempts=len(completed), dryRun=dry_run)
        return 0
    finally:
        lock.close()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=pathlib.Path, default=DEFAULT_CONFIG)
    parser.add_argument("--once", action="store_true", help="Run one scheduler cycle.")
    parser.add_argument("--status", action="store_true", help="Show current usage and safety state.")
    parser.add_argument("--force", action="store_true", help="Bypass only reset-time and idle gates.")
    parser.add_argument("--dry-run", action="store_true", help="Do not invoke Codex, commit, or push.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        config = load_config(args.config)
        if args.status:
            return status(args.config, config)
        if args.once:
            return cycle(args.config, args.force, args.dry_run)
        raise QuotaForgeError("Choose --status or --once.")
    except (QuotaForgeError, subprocess.TimeoutExpired) as exc:
        write_fatal_log(args.config, exc)
        print(f"QuotaForge: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
