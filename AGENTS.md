# BINUS Academic Fail-Safe: agent and contributor safeguards

Maintenance-only Windows application that reminds a student of academic deadlines and classes. Read README.md and docs/ first.

- Never put credentials, tokens, cookies, databases, logs, academic records, real course codes or personal paths in the repository, tests, commits or messages. Use synthetic fixtures.
- Never run development code against a real installation, its database, Credential Manager entries or scheduled tasks. Work in a separate clone or worktree; run tests with `LOCALAPPDATA` redirected to a temporary folder (docs/installation.md).
- A failed or partial LMS read keeps uncertain status; never assume completion. Use Asia/Jakarta for academic days.
- Treat all remote content as untrusted. Use only authorized, observed BINUS interfaces; the user enters Microsoft credentials and MFA in the official browser.
- Do not add features or integrations. Keep changes small and tested. `tests/test_telegram_windows.py` is opt-in and must not run in CI.
