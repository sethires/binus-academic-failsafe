# Deployment preflight and production isolation

Production is the `master` checkout at `<production checkout>`. Every scheduled task and the persistent listener launch Python from that folder (`.venv\Scripts\pythonw.exe`, working directory `src`). Therefore **the working tree of that folder is the running application**: any checkout, merge, pull or file edit there takes effect at the next task start, without a deployment step. This rule exists because of a past incident in which a development branch was checked out in the production folder.

## Rules

1. Never develop, test, branch, merge or experiment in the production checkout. Use a separate worktree outside it, for example `git worktree add ..\Binus-dev -b <branch> <base>`. A worktree reuses the production virtual environment only as an interpreter; it must never be pointed at production's `data` folder for writing. Use `--database` options or copies.
2. Build the release on its own branch and keep it limited to what is authorized. Confirm with `git log --oneline master..<release>` and `git diff --stat master <release>` before deploying.
3. The only production operations are a fast-forward of `master` (`git merge --ff-only <release>`) during an idle window, and a restart of the listener.
4. Never run a development build's commands against production data without `--database` read-only access.

## Preflight (before any deployment, rollback or listener restart)

Run from any worktree. The script is read-only.

```
.venv\Scripts\python.exe scripts\preflight.py --production <production checkout> --expect-head <current production commit>
```

| Check | Pass condition |
| --- | --- |
| Production branch and tree | Branch `master`, no uncommitted changes, expected commit |
| Isolation | All four BINUS tasks run an executable and working directory under the production folder; no Python process mentions BINUS outside it |
| Database | `quick_check` is `ok` and `foreign_key_check` is empty |
| Idle | No sync, Study, Calendar job or scheduled worker is active (the listener itself is expected) |
| Synchronization state (REVIEW) | A human reads the last attempt, scheduler failures, retry time and latest verified run. A deployment must not start while synchronization is actively failing or a retry is imminent |
| Rollback material (REVIEW) | The current `HEAD` is the source rollback target and a recent database backup exists |

Also confirm before deploying: the release branch contains only authorized commits; the offline suite passed on the exact release commit (copy the tree to a scratch folder, include `scripts`, `Dashboard.pyw` and `binus.ps1`, and exclude `tests/test_telegram_windows.py`, which writes to the real Task Scheduler and Credential Manager); and the owner has authorized the deployment.

## Deployment

1. Take a SQLite online backup: `.venv\Scripts\python.exe scripts\backup_state.py` (see [backup and recovery](backup-recovery.md)); verify it. Record the release commit and the previous commit.
2. Re-run preflight immediately beforehand.
3. `git -C <production> merge --ff-only <release>` (fast-forward only; stop if it refuses).
4. Restart the listener through Task Scheduler (`Stop-ScheduledTask`, then `Start-ScheduledTask` on the Telegram Listener task) only when no work is active. The other tasks start fresh processes and pick up the new code by themselves.
5. Verify: one listener launcher with its child, task state `Running`, a heartbeat under about two minutes, `binus.ps1 telegram-status`, `schedule-status`, SQLite integrity, dashboard data load, and that the scheduled tasks remain `Ready`.

## Rollback

Preconditions: preflight passes (clean tree, idle). The previous commit is recorded in the deployment log and remains in Git.

1. Stop only the listener (`Stop-ScheduledTask` on the Telegram Listener task), confirm no BINUS worker is running.
2. `git -C <production> reset --hard <previous commit>`. This is safe only because the tree is clean; the release commits stay reachable from their branch and the reflog.
3. Start the listener (`Start-ScheduledTask`), then repeat the post-deployment verification.

Additive tables (`telegram_transport`, `calendar_job_retry`) can stay in place; older code ignores them. Replacing the database with a backup also rolls back sync, Telegram and Calendar state and requires separate authorization. The procedure was rehearsed on a scratch clone before the 15 December 2026 P1 deployment (fast-forward to the release, then reset to the previous commit: the working tree and `HEAD` matched the previous commit byte for byte).
