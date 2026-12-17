# Phone alarm feasibility (Phase G4, 8 December 2026)

**Status.** Alarm triggers are disabled by default and stay disabled until an owner's own phone test passes (`calendar-status` shows `phone_test`). Calendar trigger support exists. The options below are research notes, including unverified prices and handset behaviour; verify them on your own device.

## What an alarm needs
A Google Calendar notification is a banner on the Calendar app's channel and obeys silent mode and Do Not Disturb. An alarm rings from the Clock stream, over the lock screen, until dismissed. The goal is the second.

## Options, in the requested order
| # | Option | Arbitrary future date | Auto-created | Verdict |
|---|---|---|---|---|
| 1 | Samsung Clock / Google Calendar alone | Calendar yes, but notification only | link or API | Not an alarm. Samsung Calendar may offer an alarm-style reminder; not verified, check on the phone. |
| 2 | `AlarmClock.ACTION_SET_ALARM` | **No.** Time of day plus optional repeat weekdays; no date field ([Android reference](https://developer.android.com/reference/android/provider/AlarmClock)). A one-off alarm fires at the next occurrence of that time. | needs an app on the phone to send the intent | Usable only as the last step (alarm for a time within the next 24 h). |
| 3 | Samsung Modes and Routines | Time triggers only; **no calendar-event trigger** on current One UI (calendar actions arrived as outputs in One UI 8) ([forum reports](https://us.community.samsung.com/t5/Galaxy-S24/Will-modes-and-routines-be-able-to-monitor-calendar-events/td-p/2860872), [SamMobile](https://www.sammobile.com/news/one-ui-8-modes-routines-powerful-calendar-clock-samsung-notes/)). Notification-based workaround is reported unreliable. | no | Rejected. |
| 4 | MacroDroid | Yes, via its **Calendar Event trigger** ([wiki](https://macrodroidforum.com/wiki/index.php/Trigger:_Calendar_Event)): fires at an event's start or end, filtered by title, so the date lives in the calendar event. Fires on 5-minute boundaries (up to a few minutes late). Free tier is limited to 5 macros (secondary source); Pro is a one-time purchase, about 3 USD (unverified). | with the calendar event | **Recommended candidate.** |
| 5 | Tasker | Has a calendar-entry event and a set-alarm action; paid one-time app (price unverified); steeper setup. | with the calendar event | Fallback if MacroDroid fails the test. |
| 6 | Others (IFTTT etc.) | Need accounts or hosting; not pursued. | | Rejected: more infrastructure. |

## Proposed workflow (uses G3, adds no custom Android code)
1. In Telegram: pick an assignment or class, tap **Set phone alarm**, choose an offset or date and time, confirm.
2. The application makes a calendar event titled `ALARM: <item>` at the alarm time on the phone's Google account. Step A (works today with G3 links): the application sends the link, you tap Save. Step B (after the optional Google API setup): the application creates or updates it itself in the dedicated calendar, key per item, so reschedule and cancel are an update or delete and duplicates cannot happen.
3. MacroDroid on the phone: trigger *Calendar Event*, calendar *BINUS Academic Schedule*, title contains `ALARM:`, at event start. Action: set a Clock alarm for the next minute (`ACTION_SET_ALARM`) or play a loud alarm-stream sound with a full-screen notification. The macro needs no Telegram token, university credentials or network access beyond the Calendar sync Google already does.

Properties to confirm on the phone (cannot be settled from documents):
- Rings with the screen locked and the phone in silent/Do Not Disturb (alarm stream, DND alarm exception).
- Works with airplane mode on (calendar already synced) and the laptop off.
- Survives reboot (MacroDroid starts at boot; Calendar data is local).
- Samsung battery limits: set MacroDroid, Google Calendar and Clock to **Unrestricted** battery, remove them from "Sleeping apps"/"Deep sleeping apps", and keep "Auto optimize" off for them.
- Lateness: 1 to 6 minutes from the 5-minute boundary. Create the event 5 minutes before the wanted time if that matters.
- Scheduling confirmation: none device-to-application in this design. The only evidence is the event existing in Calendar (API step can read it back) and the phone test. Say so in the Telegram confirmation message rather than claim the alarm is armed.

Cost: MacroDroid Pro about 3 USD if the 5-macro free limit is exceeded (one macro is enough, so free may suffice). No hosting, no root, no ADB, no accessibility service.

## Owner test checklist (stop here until done)
1. Install MacroDroid from Google Play; grant calendar permission; set battery to Unrestricted.
2. In Google Calendar create a calendar named `BINUS Academic Schedule` (or use any calendar for the test).
3. Create macro: trigger Calendar Event (title contains `ALARM:`) at start; action *Set Alarm Clock* (or *Alarm*/sound) for the next minute with sound on.
4. Save a test event `ALARM: test` 10 minutes ahead (Telegram `/remind` link works). Lock the phone, silent mode on. Report: did it ring, how many minutes late, did it ring after you shut the laptop down, after airplane mode, after a reboot.
5. Report whether Samsung Calendar's own reminder offers an Alarm type (would make option 1 sufficient).

## G5 (custom Android app)

Outside the Phase 4 roadmap. The recorded failed test alone does not identify a need for a custom app.
