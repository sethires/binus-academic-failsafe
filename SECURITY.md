# Security policy

## Reporting a vulnerability
Use GitHub's **private vulnerability reporting**: open the repository's **Security** tab and choose **Report a vulnerability**
(https://github.com/sethires/binus-academic-failsafe/security/advisories/new). The report is visible only to the maintainer (`Sethires`).

- **Never post vulnerability details in an Issue, pull request or comment.** Those are public.
- Use synthetic data. Never include real credentials, tokens, cookies, databases, logs or academic records.
- If you cannot use private reporting, open an Issue titled `Security contact request` with **no technical detail**; the maintainer will reply there to agree a private channel before you send anything.
- The maintainer acknowledges reports on a best-effort basis (this is a maintenance-only personal project) and will credit you in the fix if you wish.
- Do not look for or publish the maintainer's real name, personal email or other personal details, and do not ask for them.

## What this application protects
Microsoft credentials and MFA are never stored; sign-in happens in the official browser. The Telegram token and Google
refresh token are held in Windows Credential Manager. The SQLite database, Edge profile and logs stay on your machine
under `data\`, `logs\` and `%LOCALAPPDATA%\BinusAcademicFailSafe`.

## If you committed a secret by mistake
Treat it as compromised: revoke or rotate it first (BotFather `/revoke`, Google Cloud console, Microsoft sign-out), then remove it from the repository history with the maintainer's help. Deleting a file in a later commit does not remove it.
