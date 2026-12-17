# Operations

- **Status:** `.\binus.ps1 schedule-status`, `telegram-status`, `calendar-status`, `calendar-health`, and the dashboard header strip.
- **Pause automation:** `.\scripts\remove-tasks.ps1`. Resume: `.\scripts\register-tasks.ps1`.
- **Deadline Calendar events:** `calendar-preview`, `calendar-enable-deadlines`, `calendar-disable-deadlines`.
- **Sync schedule:** daily at the configured time and at sign-in. Missed runs are caught up at the next sign-in or wake; a sync cannot run while the computer is off.
- **Retries:** after a failed or partial sync the scheduler retries after 10, 30 and 60 minutes, then every 180 minutes. Sign-in or access failures wait for the next daily check. The failure counter resets only after a fully complete sync.
- **Stale data:** an alert is sent when the last verified snapshot is older than 24 hours.
- **Backups and rollback:** [backup-recovery.md](backup-recovery.md). **Deployment rules:** [deployment-preflight.md](deployment-preflight.md).
- **Rules:** never develop in the checkout that the scheduled tasks run from; use a separate worktree. A failed or partial read keeps uncertain status.
