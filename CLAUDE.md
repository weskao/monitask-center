# CLAUDE.md

## Upgrade migrations (every release)

"Update now" and `monitask-center update` start in the **old** CLI. Its post-install step
imports the new package and runs the migration. Ship a migration with any change to installed
state so existing users can apply it automatically during update.

- **Triggers:** add/rename/remove a launchd job or change its plist (`launchd.render`); changes
  to `run.sh` / `MonitaskCenter.app` / `pylibs` (`install.render_runner`,
  `install.prepare_runtime`); renamed/removed/re-meant `config.json` keys; moved or reshaped
  files under `~/.monitask-center/`.
- **Runs from:** `engine.cmd_check` (hourly, unattended) and `cli._main` (every command except
  `install`/`uninstall`); patterns `launchd.install_missing`, `install.migrate`. A change that
  breaks `run.sh` itself is repairable only from `cli._main` or `_upgrade`'s migrate step.
- **Contract:** idempotent; a few stats when nothing to do; never boots out the running `check`
  job; never raises: returns a message to log/print, on failure telling the user to run
  `monitask-center install`. The explicit updater instead calls `cli._finish_update()` in
  the new package, using strict runtime-copy errors and a nonzero result on failed synchronization.
  Keep that entry point compatible with previous releases; a pinned CLI tag alone must not certify
  an installed runtime. Older releases embed the best-effort migration snippet and can only warn
  on its first failure; rerun the new `update` command for a strict receipt.
- **Already covered:** new launchd job (`install_missing`); new settings key with a default
  (`config.load`); moved runtime or stale `run.sh` (`install.migrate`); updated package code copied
  into the launchd runtime (`install.sync_package`). A changed plist of an existing job is synced
  by `_upgrade` only from versions that have the sync step; older ones need a migration.
- **Done =** a test that rebuilds the pre-upgrade state, runs the migration, asserts it is fixed
  and a no-op the second time; then recreate the old state on the real machine and run
  `monitask-center status`; note the upgrade behaviour in README.
- **Release verification (including code-only changes):** On macOS with isolated install state,
  test a clean install from the public release tag and run `monitask-center update` from the
  previous release with its existing runtime and settings. Immediately after update, verify the
  scheduled runtime has the new files and the settings are preserved, without rerunning
  `install`. Check the runtime before issuing `monitask-center status`, since that command can
  also run migrations. Report whether launchd and Accessibility were exercised on the host.
