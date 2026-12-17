# BINUS Fail-Safe backup and recovery

Use a private, encrypted directory outside every project checkout for each backup set. The owner chooses the destination and controls access and encryption recovery keys. Keep at least one verified copy on separate encrypted media or another owner-approved device. A second directory on the same disk is useful for a restore drill and shares the laptop's disk-loss risk.

## What to preserve

| Asset | Copy or recover |
| --- | --- |
| Source and Git history | Bundle every project branch, tag and remote-tracking branch with its reachable history. Record the deployed commit and keep the bundle outside Git. Review history for private content first. Review any unique work in local stashes or development-tool checkpoints separately before making it an explicit project branch. |
| Academic state | Take a checked SQLite snapshot of `data/database/academic.sqlite3`. The database contains academic history, pending work, the Telegram pairing and outbox, and Calendar IDs and preferences. Treat the complete snapshot as private academic data. |
| Local configuration | Copy only the reviewed `config/local.toml` if present. Defaults, dependency pins, and installation scripts come from the Git bundle. Keep local overrides in encrypted storage. Preserve any existing protected files through the owner's private backup policy. |
| Windows tasks | Export the BINUS task definitions for reference. They contain local paths and account identifiers. Restore by using the repository's registration procedure on the target account after the owner approves service startup. |
| Runtime | Record the installed Windows, Python and Edge versions. Rebuild the venv from `requirements.txt`. For an offline recovery objective, arrange a trusted offline copy of the matching installer and dependency wheels. |
| Credentials | The owner re-enrolls the dedicated Edge profile through Microsoft sign-in and MFA. Recover the existing Telegram bot through the owner account and use the hidden local pairing prompt if needed. Recover the Google desktop client through its owner project and authorize again through the official browser flow. Keep browser profiles, Credential Manager exports, OAuth secrets and tokens out of the backup set and source control. |

## Create a backup set

Run from the checkout whose revision you intend to preserve. Use a fresh timestamped directory under the owner's private encrypted staging location. Replace the example path with that approved location before running.

```powershell
$BackupSet = 'X:\Private\BINUS\2026-12-12-1500'
New-Item -ItemType Directory -Path $BackupSet -ErrorAction Stop | Out-Null
git rev-parse HEAD | Set-Content -LiteralPath (Join-Path $BackupSet 'deployed-revision.txt') -Encoding utf8
git bundle create (Join-Path $BackupSet 'repository.bundle') --branches --tags --remotes
if ($LASTEXITCODE -ne 0) { throw 'Git bundle creation failed.' }
git bundle verify (Join-Path $BackupSet 'repository.bundle')
if ($LASTEXITCODE -ne 0) { throw 'Git bundle verification failed.' }

.\.venv\Scripts\python.exe -B .\scripts\backup_state.py .\data\database\academic.sqlite3 (Join-Path $BackupSet 'academic.sqlite3')
if ($LASTEXITCODE -ne 0) { throw 'SQLite snapshot failed.' }
```

The utility opens the source in SQLite read-only mode and uses the SQLite Online Backup API. It checks database integrity and foreign keys before publishing a new file. It uses a temporary file in the same private directory and refuses to overwrite a backup. A consistent snapshot includes committed state even when the application has a journal. Copy the verified snapshot created by the utility and leave live database and journal files in place.

After reviewing the local overrides and exporting the task definitions, copy them into the same encrypted set. This task export reads the existing definitions.

```powershell
Get-ScheduledTask -TaskName 'BINUS Academic Fail-Safe*' | ForEach-Object {
    $TaskXml = Join-Path $BackupSet ($_.TaskName + '.xml')
    Export-ScheduledTask -TaskName $_.TaskName -TaskPath $_.TaskPath |
        Set-Content -LiteralPath $TaskXml -Encoding Unicode
}
Get-ChildItem -LiteralPath $BackupSet -File | ForEach-Object {
    $Digest = Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256
    '{0}  {1}' -f $Digest.Hash, $_.Name
} | Set-Content -LiteralPath (Join-Path $BackupSet 'SHA256SUMS.txt') -Encoding utf8
```

Verify the manifest after copying to the separate encrypted device, and confirm the bundle and SQLite snapshot can be opened there. Keep an older verified generation through the next successful backup and restore check. The proposed starting targets are a daily backup and service recovery within 60 minutes on a prepared Windows installation, with owner reauthorization time tracked separately. The owner must confirm the destination, cadence, retention and key-recovery arrangements.

## Rehearse an isolated restore

1. Use a disposable Windows test account or VM with outbound network access blocked and no BINUS, Telegram or Google credentials. Keep restored files out of the installed checkout, the production profile and any task working directory. Leave Windows tasks, listeners and Study workers stopped in the restore environment.
2. Verify the backup hashes and recover Git history. Run `git clone --mirror <bundle> <private-mirror>`, then clone the mirror to a separate restored checkout. Check out the commit recorded in the backup. Copy the saved configuration to the isolated checkout after review.
3. Build the venv with [the repository install procedure](../README.md#first-login) using a trusted source for the pinned dependencies. In an offline drill, stage dependencies in advance or use a preprovisioned matching runtime. Copy the checked database to the restored checkout's `data/database/academic.sqlite3`. Retain the original backup file separately. If the recovery machine is prod-capable, keep its outbound block active during this verification.
4. With the restored checkout as the working directory, run this read-only probe in the restore environment. It uses SQLite and the dashboard data loader and prints aggregate counts only.

```powershell
@'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
sys.path.insert(0, str(Path("src").resolve()))
from binus_failsafe.dashboard_data import records

path = Path("data/database/academic.sqlite3").resolve(strict=True)
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
    db.row_factory = sqlite3.Row
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.execute("PRAGMA foreign_key_check").fetchone() is None
    print("Dashboard views:", len(records(db)))
    for table in ("sync_runs", "telegram_outbox", "calendar_items", "calendar_jobs"):
        print(table, db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
'@ | .\.venv\Scripts\python.exe -B -
```

5. Compare aggregate checks against the backup record. A drill ends with the restore instance offline and idle. Keep any pending notifications, job histories and Calendar mappings intact for inspection. If actual service restoration is later approved, review restored work against time already elapsed and against the existing dedicated Calendar and Telegram delivery state before enabling any workers. Stale queued work needs an owner-approved disposition before registration. Configure credentials through official owner flows, verify a fresh read-only sync, and then use the documented task registration procedure for the target account.

**Evidence boundary.** A successful synthetic or local restore demonstrates the procedure and application data path. Off-device disaster recovery is complete only after the owner approves the encrypted destination, transfers a private backup, verifies it from the second device and rehearses restoration from that copy.
