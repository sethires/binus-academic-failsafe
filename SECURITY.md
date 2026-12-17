# Security policy

## Reporting a vulnerability
Do not open a public issue for a security problem. Use GitHub's **Report a vulnerability** (private security advisory)
on this repository if it is enabled; otherwise contact the maintainer privately through the contact listed on their GitHub profile.
Include what you found and how to reproduce it, using synthetic data. Never include real credentials, tokens, cookies,
databases, logs or academic records in a report.

## What this application protects
Microsoft credentials and MFA are never stored; sign-in happens in the official browser. The Telegram token and Google
refresh token are held in Windows Credential Manager. The SQLite database, Edge profile and logs stay on your machine
under `data\`, `logs\` and `%LOCALAPPDATA%\BinusAcademicFailSafe`.

## If you committed a secret by mistake
Treat it as compromised: revoke or rotate it first (BotFather `/revoke`, Google Cloud console, Microsoft sign-out), then remove it from the repository history with the maintainer's help. Deleting a file in a later commit does not remove it.
