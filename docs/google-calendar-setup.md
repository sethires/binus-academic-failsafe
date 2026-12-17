# Google Calendar API setup (owner steps, Personal mode)

The application creates and manages one calendar, **BINUS Academic Schedule**, in your Google account. It uses only the scope `https://www.googleapis.com/auth/calendar.app.created`: it can create secondary calendars and manage events on calendars it created, and cannot read or change your other calendars or events. Until you finish these steps the Telegram **Add to Calendar** and **Set reminder** links keep working.

Nothing here is committed to Git; the OAuth client and refresh token are stored in Windows Credential Manager under your user.

## Before you start

- Use the Google account that is signed in to Google Calendar on your phone, preferably a personal Gmail account (Workspace administrators can block scopes).
- If you already made a calendar called "BINUS Academic Schedule" by hand, **delete or rename it first**. The application cannot see calendars it did not create, so two calendars with the same name would confuse the phone automation.

## 1. Create a Personal mode project and OAuth client

Personal mode (https://support.google.com/cloud/answer/15544987) limits authorization to the one Google Account that created the project. Per that page: no OAuth app verification, no unverified-app warning for your own account, and the app is "not subject to the OAuth user cap or 7-day test user token expiration". The page does not mention a homepage or privacy-policy URL. The mode cannot be switched to External or Internal later (create a new project to share). Other accounts, even project Owners, get `client_user_mismatch`.

1. Signed in with the phone's Google account, open https://console.cloud.google.com/auth/overview/personal
2. Choose **Create a new project** (or the auto-created `personal-mode-app`) and continue.
3. Application type **Desktop app**. Leave "Use this client for an AI-powered agent" unticked. Accept the Terms of Service > **Continue**.
4. In the "OAuth client created" dialog click **Download JSON** now: the full secret is not shown again. Save it outside the repository, for example `<path to the downloaded client JSON, outside the repository>`.
5. Enable the API in the same project: https://console.cloud.google.com/apis/library > "Google Calendar API" > **Enable**. (Onboarding may report "Some requested APIs could not be auto-enabled"; this step covers it.)
6. If a Scopes / Data access page appears, add only `https://www.googleapis.com/auth/calendar.app.created`. The application requests nothing else and refuses a token granted with a different scope.

## 2. Store the client and authorize (on the laptop)

```powershell
cd <path to your clone>
.\binus.ps1 calendar-setup --client-file <path to the downloaded client JSON, outside the repository> --consent personal
.\binus.ps1 calendar-authorize
.\binus.ps1 calendar-run
.\binus.ps1 calendar-status
```

- `calendar-setup` puts the client id and secret into Windows Credential Manager. **Delete the downloaded JSON afterwards.**
- `calendar-authorize` opens a browser: sign in with the same account and allow the single Calendar permission. The terminal prints "Authorized".
- `calendar-run` creates **BINUS Academic Schedule** (Asia/Jakarta) if it does not exist.
- `--consent` only controls the expiry warning: `personal` and `production` never warn; `testing` warns from day 5 of a 7-day token.
- `client_user_mismatch` during consent means you signed in with a different account than the one that created the project.

Fallback only if Personal mode is unavailable: an External app must be published to Production before consent, and Google now requires a homepage and privacy-policy URL for that. Staying in Testing needs `--consent testing` and a re-run of `calendar-authorize` every 7 days.

## 3. Check the phone

1. Google Calendar > Settings > **BINUS Academic Schedule**: shown and synced.
2. Telegram: open **/classes**.

## Day-to-day

- Classes list: indicator beside every class (⚪ not scheduled, 📆 Calendar reminder, ⏰ alarm trigger set with phone check pending, ❌ failed, 🔄 needs update). **Schedule all** shows a preview first. **Preferences** sets the reminder (default 30 minutes), the proposed alarm time (default 10) and automatic scheduling of newly discovered classes (off by default).
- If authorization expires or is revoked you get one Telegram message, and the Classes screen and the dashboard Calendar card show the reason. Links keep working. Fix: `.\binus.ps1 calendar-authorize`.
- Revoking access yourself: https://myaccount.google.com/permissions, then run `calendar-authorize` again.

## What is stored where

| Item | Location |
| --- | --- |
| OAuth client id and secret | Windows Credential Manager `BinusAcademicFailSafe/GoogleClient` |
| Refresh token | Windows Credential Manager `BinusAcademicFailSafe/GoogleRefresh` |
| Access token | process memory only |
| Calendar id, per-class event records, preferences, job queue | local SQLite tables `calendar_*` (ignored by Git) |
