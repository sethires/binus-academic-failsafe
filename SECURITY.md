# Security policy

## Reporting a vulnerability
GitHub's private vulnerability reporting is **not available** for this repository (it needs a public repository or a paid plan).
Until it is, follow this procedure:

1. **Never post vulnerability details in an Issue, pull request, discussion or comment.** Public or shared places are not private, and a private repository is still visible to every collaborator.
2. If you cannot already reach the maintainer (`Sethires`) privately, open an Issue titled `Security contact request` that contains **no technical detail**: only that you have a security concern. Do not include affected components, steps, logs or proof of concept.
3. The maintainer will reply in that Issue to agree a private communication channel with you. Send the details only after that channel is agreed and confirmed.
4. Use synthetic data in the report. Never include real credentials, tokens, cookies, databases, logs or academic records.
5. The maintainer acknowledges reports on a best-effort basis (this is a maintenance-only personal project) and will credit you in the fix if you wish.

Do not look for or publish the maintainer's real name, personal email or other personal details, and do not ask for them. The agreed channel is chosen by the maintainer and is separate from any personal identity.

## What this application protects
Microsoft credentials and MFA are never stored; sign-in happens in the official browser. The Telegram token and Google
refresh token are held in Windows Credential Manager. The SQLite database, Edge profile and logs stay on your machine
under `data\`, `logs\` and `%LOCALAPPDATA%\BinusAcademicFailSafe`.

## If you committed a secret by mistake
Treat it as compromised: revoke or rotate it first (BotFather `/revoke`, Google Cloud console, Microsoft sign-out), then remove it from the repository history with the maintainer's help. Deleting a file in a later commit does not remove it.
