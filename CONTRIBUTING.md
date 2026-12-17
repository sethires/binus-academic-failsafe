# Contributing

The project is maintenance-only: bug fixes, reliability, portability, documentation and tests. New features and new
integrations need a maintainer's prior agreement in an issue.

## Ground rules
1. **Never use real data.** No credentials, tokens, cookies, databases, logs, screenshots, real course codes, names or student identifiers in code, tests, issues or pull requests. Tests use synthetic fixtures only.
2. **Never run development code against your real installation.** Develop in a separate clone or `git worktree`, not in the checkout your scheduled tasks use. Run tests in the sandbox described in [docs/installation.md](docs/installation.md#run-the-offline-tests).
3. A failed or partial LMS read must keep uncertain status; never assume completion.
4. Keep changes small and focused. Do not change behaviour in a refactor.

## Keeping development away from a real installation
The application keeps its state in `%LOCALAPPDATA%\BinusAcademicFailSafe` (browser profile, backups, locks) and registers
Windows tasks with fixed names. A development clone shares both with any real installation on the same account. Therefore:
- **Never run `scripts\register-tasks.ps1`, `binus.ps1 schedule-install`, `auth`, `sync`, `telegram-*` or `calendar-*` from a development clone** on a machine that has a real installation. They would overwrite its scheduled tasks or use its sign-in and database.
- To run development code at all, first point the state folder at a scratch location in that PowerShell window: `$env:LOCALAPPDATA = "$env:TEMP\binus-dev"; New-Item -ItemType Directory -Force $env:LOCALAPPDATA | Out-Null`.
- Credentials (Telegram token, Google tokens) live in Windows Credential Manager under the current Windows account and are not isolated by that variable. Do not run code that reads or writes them unless you are the owner of those credentials; the offline tests mock them.
- Prefer a separate Windows user, a virtual machine, or no live runs at all. Pull requests need only the offline tests.

## Licensing of contributions
This project is licensed under the [MIT License](LICENSE). By submitting a contribution you confirm that you wrote it or
have the right to submit it, and you agree that it is licensed under the same MIT License. Do not submit code, text or
assets taken from sources whose license is incompatible with MIT (for example copyleft code such as GPL/AGPL, or material with
no license), and do not copy third-party code into the repository without a compatible license and a note in
[docs/dependencies.md](docs/dependencies.md). Contributors keep the copyright in their own contributions.

## Workflow
1. Fork or branch from `main`: `git switch -c fix/short-name`.
2. Install: `.\scripts\install.ps1`. Run the offline tests (sandboxed) before pushing.
3. Open a pull request using the template. CI (Windows, Python 3.14) must pass: offline tests and the repository hygiene scan (`python scripts/check_repo_hygiene.py`).
4. At least one maintainer review before merge. Squash or rebase; no force-pushes to `main`.

## Tests
`python -m unittest discover -s tests -p "test_*.py"`. `tests/test_telegram_windows.py` touches the real Credential
Manager and Task Scheduler and is opt-in (`BINUS_SYSTEM_TESTS=1`); never enable it in CI. Add or update a test with every behaviour fix.

## Repository settings (maintainers)
On GitHub Free, private repositories do **not** enforce branch protection or rulesets, required reviews or required status
checks, and push protection for secret scanning needs a paid plan. Without paying: (a) treat the rules above as team
convention and merge only through pull requests with a passing CI run; (b) CI runs the free hygiene scan on every push and PR;
(c) public repositories get branch protection, secret scanning and push protection at no cost. Enable them as soon as the repository is public or the plan allows.
