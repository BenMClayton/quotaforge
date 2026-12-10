# QuotaForge

QuotaForge turns Codex capacity that is about to reset into useful, reviewable
improvements for GitHub repositories you explicitly allow.

It is deliberately conservative. A cycle starts only when:

- the 5-hour Codex window resets within the configured threshold (30 minutes
  by default), or the weekly window is in its final drain period;
- weekly usage is below a gradually increasing pacing cap;
- Windows has been idle for the configured period (20 minutes by default);
- Codex is authenticated with ChatGPT, not an API key;
- the repository is on the exact GitHub allowlist; and
- the managed checkout is clean and can fast-forward.

QuotaForge checks idle time throughout a run and pauses the active Codex process
when you return or the safe quota window closes. It preserves the work on a
dedicated local branch and resumes the same Codex session during the next
eligible window, even after a restart. It never redeems reset credits or spends
API credits. Every successful change is surrounded by an empty preflight commit
and a result commit, then pushed with ordinary Git credentials when
`behavior.push` is enabled. Windows
notifications and an optional webhook explain what happened.

## Install on Windows

Requirements: Git, Python 3.11+, Codex CLI, and a ChatGPT login in Codex.

```powershell
git clone https://github.com/YOUR_ACCOUNT/quotaforge.git
cd quotaforge
.\install.ps1
```

The installer creates `%USERPROFILE%\.quotaforge\config.json` and a hidden
per-user Scheduled Task that checks every five minutes and again after logon.
Codex, Git, and notification helpers are also launched with Windows' no-console
flag so those background checks do not flash terminal windows.
QuotaForge prefers the current CLI bundled with the Codex desktop app over an
older npm installation that may appear first in a Scheduled Task's `PATH`.
The task persists across restarts, but runs only after the user signs in. When the current clone
has a GitHub `origin`, it is added as the first disabled allowlist example; edit
the config and set `enabled` to `true` after reviewing it.

Useful commands:

```powershell
python .\src\quotaforge.py --status
python .\src\quotaforge.py --once --dry-run
python .\src\quotaforge.py --once --force --dry-run
.\uninstall.ps1
```

`--force` bypasses only time/idle gates. It never bypasses authentication,
allowlist, clean-tree, or remote-safety checks. Use `--dry-run` to verify the
selection without starting a Codex improvement run, committing, or pushing.
The dry run still prepares the managed checkout: it may clone the repository,
fetch from `origin`, and fast-forward a clean local branch.

## Configuration

The generated configuration lives outside the repository so it cannot be
committed accidentally. See [config.example.json](config.example.json).

- `whitelist`: exact `https://github.com/OWNER/REPO[.git]` URLs only.
- `minutesBeforeReset`: start only shortly before a window resets.
- `minimumIdleMinutes`: protect interactive use.
- `targetUsedPercent`: stop once the expiring bucket reaches this value.
- `pacingHeadroomPercent`: stay this far behind linear weekly consumption to
  preserve room for interactive use (5% by default).
- `bootstrapAllowancePercent`: permit up to this small weekly share near the
  first expiring short window, preventing a zero-usage rolling-window deadlock.
- `finalWeeklyDrainMinutes`: during the final three hours, permit catch-up to
  the final target even when no short window is near reset.
- `weeklyWindowMinimumMinutes`: fail closed unless a genuine long-duration
  weekly bucket is present.
- `maxCycleMinutes` and `maxTurnsPerCycle`: hard runaway limits.
- `push`: set false to keep commits local while evaluating the service.
- `webhookUrl`: optional generic JSON webhook. Prefer the
  `QUOTAFORGE_WEBHOOK_URL` environment variable for a secret URL.

## Commit model

For each attempted improvement QuotaForge:

1. fetches and fast-forwards a clean managed clone;
2. creates a dedicated local `quotaforge/wip/...` branch and an empty
   `preflight` commit;
3. asks a non-interactive, workspace-sandboxed Codex run to implement one small
   improvement and run relevant checks;
4. preserves that branch and Codex session if the user returns or the safe time
   window ends, prioritizing it at the next eligible opportunity;
5. blocks suspicious secret/key file paths;
6. commits the result, optionally pushes both commits to the configured target
   branch when `behavior.push` is enabled, and removes the local work branch; and
7. sends a notification with the repository, summary, and commit ID.

Codex is instructed not to commit or push. QuotaForge owns those boundaries.
Continuation metadata lives under `%USERPROFILE%\.quotaforge\continuations`.
The target branch on GitHub is unchanged while an improvement is unfinished.

## Important limits

Usage is reported as a percentage of a quota window, not as an exact count of
remaining tokens. QuotaForge paces autonomous usage against elapsed weekly
time: roughly 9% after day one, 45% around midweek, and 80% after day six with
the default 5% headroom. During the final three hours it may catch up to 99%.
It stops at the reset boundary or hard time limit and cannot guarantee an exact
zero remainder. Work complexity also changes how quickly usage is consumed.

The Codex app-server surface used for local quota reads is documented, while
the command itself is still marked experimental. QuotaForge fails closed if it
cannot read usage.

## Development

The core scheduler and safety checks use only the Python standard library.

```powershell
python -m unittest discover -s tests -v
python .\src\quotaforge.py --once --force --dry-run
```

The test suite covers URL allowlisting, quota-window selection, pacing,
configuration validation, checkout safety, and command construction without
making network changes.

## License

MIT
