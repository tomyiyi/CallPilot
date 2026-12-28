# Scheduled outbound calls on macOS

`scheduled_caller.py` uses Python 3.10+, SQLite and the system timezone database.
Each poll handles due calls first and then checks the next five minutes. The host
app supplies the Bluetooth, proxy, quota, calling and notification integrations.
The scheduler runs on demand and does not change macOS power settings.

## Try a call without dialing

Run these commands from the directory containing the script. The example uses a
temporary SQLite database and a simulated clock. The call is due at 08:00 in Shanghai.

```sh
demo_dir="$(mktemp -d)"
db="$demo_dir/calls.sqlite"
python3 scheduled_caller.py --db "$db" create --target demo-contact \
  --at 2027-01-01T08:00:00 --timezone Asia/Shanghai
python3 scheduled_caller.py --db "$db" list
python3 scheduled_caller.py --db "$db" due --now 2027-01-01T00:01:00Z
python3 scheduled_caller.py --db "$db" tick --now 2027-01-01T00:01:00Z
python3 scheduled_caller.py --db "$db" tick --now 2027-01-01T00:01:00Z
```

The first tick emits one request with `late_seconds` equal to 60. The second
returns an empty `calls` array. **A tick consumes the slot even without a dialer.**
Use `due` for a read-only preview.

For a recurring schedule, use the returned `schedule.id` for lifecycle changes.

```sh
created="$(python3 scheduled_caller.py --db "$db" create --target demo-contact \
  --cron '15 9 * * 1-5' --timezone Asia/Shanghai \
  --policy fire_within_grace_window --grace-seconds 120)"
id="$(printf '%s' "$created" | python3 -c 'import json, sys; print(json.load(sys.stdin)["schedule"]["id"])')"
python3 scheduled_caller.py --db "$db" pause "$id"
python3 scheduled_caller.py --db "$db" resume "$id"
python3 scheduled_caller.py --db "$db" cancel "$id"
```

## Time and wake-up behavior

- Supply exactly one of `--at` or `--cron`. A timestamp with an offset or `Z`
  identifies an instant. An unqualified timestamp uses `--timezone`, which
  defaults to `Asia/Shanghai`. Use `UTC` for a UTC schedule. Stored timestamps
  include six fractional digits and a trailing `Z`.
- `create`, `due` and `tick` accept `--now` for testing. Include a UTC offset
  or `Z`. Omit it for the real clock. A past one-shot goes through the normal
  missed-call policy. Cron begins strictly after creation.
- Numeric cron fields are minute, hour, day of month, month and day of week.
  Use `*`, lists, inclusive ranges and steps such as `*/15` or `22-2/2`.
  Descending ranges wrap. Sunday is 0 or 7. Two restricted day fields match
  if either matches. If either starts with `*`, both must match. Cron skips
  nonexistent local minutes and uses the first occurrence of a repeated minute.
- The default `fire_within_grace_window` accepts delays up to and including
  `--grace-seconds` (default 300). `skip_stale` requires the exact scheduled
  instant. Even small polling delays count as late under that policy. For
  ordinary polling, choose a grace window that covers the polling interval.
- After sleep, only the newest due slot of each recurring schedule is considered.
  `coalesced_from` records the earliest outstanding time when older slots were
  dropped. The next run moves into the future even when the call was skipped.
  A one-shot becomes `completed` after dialing or skipping.
- Pausing stops both checks and calls. Resuming keeps the pending time, so
  the next tick applies the same catch-up policy. Cancellation and completion
  are terminal. Repeating a transition to the current state is harmless.

## Python callbacks

Pass a separate `ScheduleStore` connection to each polling thread or process.
The following functions simulate the integrations. Replace them with the
app's readiness probes, outbound call request and notification delivery.

```python
from scheduled_caller import ScheduleStore

calls, alerts = [], []

def check(slot):
    return {"bluetooth": True, "proxy": False, "quota": True}

with ScheduleStore(":memory:") as store:
    store.create("demo-contact", at="2027-01-01T08:00:00+08:00")
    store.tick("2026-12-31T23:55:00Z", check=check, notify=alerts.append)
    store.tick("2027-01-01T00:00:00Z", dial=calls.append)
    assert alerts[0]["userInfo"]["slot_id"] == calls[0]["slot_id"]
```

The checker runs once per slot on the first tick in **[T−5 minutes, T)**.
If the Mac wakes inside that window the check runs immediately. Waking at or
after T skips that slot's check. Frequent cron schedules may have multiple
upcoming checks in one poll. Without a checker, pre-flights stay unclaimed.

Each check receives `schedule_id`, `slot_id`, `scheduled_for`, `timezone` and
`target`. Return all three Boolean fields shown above. False values produce
one advisory alert listing the failed checks. A malformed result or exception
produces a `check_error` alert. Readiness alerts leave the call scheduled.
Dial and notify callbacks signal failure by raising an exception.

## SwiftUI and JSON

Run the CLI with separate argument strings and an absolute database path in
a private, writable directory. Use the same database for all pollers. Prefer
an opaque contact ID as the target. Database rows and JSON call requests
contain that ID, so avoid logging the output.

The scheduling commands emit a single JSON object on stdout. Decode the `ok`
Boolean and the following fields. The separate `launchd-plist` export writes
XML on success.

| Command | Result |
| --- | --- |
| `create`, `pause ID`, `resume ID`, `cancel ID` | `schedule` with `id`, `state`, `status_zh`, `next_run`, `next_run_local` and configuration |
| `list` | `schedules` including paused and terminal records |
| `due` | `due` decisions with `action` equal to `dial` or `skip` |
| `tick` | `calls`, `skipped`, `preflights`, `notifications` and `errors` arrays |

Each schedule includes `next_run_local` in its own timezone with an explicit
offset, e.g. `2027-01-01T08:00:00+08:00`. Paused schedules retain both run
times. Completed and cancelled schedules return JSON null for both.
Use `state` for logic and `status_zh` for display. The labels for `active`,
`paused`, `completed` and `cancelled` are 已启用, 已暂停, 已完成 and 已取消.
The display fields are computed on read, so existing databases need no migration.
The `due` and `tick` arrays describe individual slots using `scheduled_for`.
Refresh `list` after a tick to get the updated schedule.

With `.convertFromSnakeCase`, use `statusZh`, `nextRunLocal`, `slotId` and
`scheduleId` in Swift. Keep timestamps as strings to preserve their exact
offsets and microseconds. This model decodes a list response directly.

```swift
import Foundation

struct Schedule: Decodable, Identifiable {
    let id, target, timezone, state, statusZh: String
    let nextRun, nextRunLocal: String?
}
struct Listing: Decodable {
    let ok: Bool
    let schedules: [Schedule]
}
func decodeList(_ data: Data) throws -> [Schedule] {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(Listing.self, from: data).schedules
}
```

For Swift `Date` properties, the integration test in `test_scheduled_caller.py`
shows a custom decoding strategy that accepts timestamps with and without
fractional seconds. It also includes models for previews, ticks and alerts.

For SwiftUI polling, dispatch only calls with `status` equal to `requested`.
Use `slot_id` for downstream deduplication. To show an alert, use `identifier`
as the `UNNotificationRequest` identifier and map `title`, `body`,
`categoryIdentifier` and `userInfo` to `UNMutableNotificationContent`.
Request notification permission in the app. The alert omits the target.

## Background polling with launchd

`launchd-plist` emits a per-user LaunchAgent with `RunAtLoad` enabled and
`StartInterval` set to 60 seconds. It captures the running interpreter and
script paths, converts database, log and helper paths to absolute paths, and
passes each argument separately. Exporting leaves the database and launchd
untouched. Use a stable installation of Python and the script.

For a CallPilot install button, run the export with the selected paths,
check for exit code 0, validate the XML, then atomically write it under
`~/Library/LaunchAgents/<label>.plist` and bootstrap the agent in the user's
GUI session. **Supply a dial helper for unattended calling.** Without it,
each tick consumes due slots and writes call requests to the stdout log.
A check helper enables pre-flights. A notification helper delivers alerts
when the app is closed.

This first-install example uses the default label. Set `CALLPILOT_HELPERS`
to the directory containing the three executable helpers. Set `db` to the
same persistent SQLite path used by the app. Create any custom parent
directories before installing. Keep logs private because they contain
JSON with contact IDs. Arrange log rotation for long-running installations.

```sh
(
  set -eu
  umask 077
  : "${CALLPILOT_HELPERS:?Set the helper directory}" "${db:?Set the database path}"
  label=com.callpilot.scheduled-caller
  agent="$HOME/Library/LaunchAgents/$label.plist"
  logs="$HOME/Library/Logs/CallPilot"
  mkdir -p "$HOME/Library/LaunchAgents" "$logs"
  test ! -e "$agent"
  for helper in check-ready start-call show-alert; do
    test -x "$CALLPILOT_HELPERS/$helper"
  done
  candidate="$(mktemp "$agent.XXXXXX")"
  trap 'rm -f "$candidate"' EXIT
  python3 scheduled_caller.py --db "$db" launchd-plist \
    --label "$label" --stdout-path "$logs/calls.log" --stderr-path "$logs/calls.err.log" \
    --check-command "$CALLPILOT_HELPERS/check-ready" \
    --dial-command "$CALLPILOT_HELPERS/start-call" \
    --notify-command "$CALLPILOT_HELPERS/show-alert" > "$candidate"
  plutil -lint "$candidate"
  mv "$candidate" "$agent"
  launchctl bootstrap "gui/$(id -u)" "$agent"
)
```

If log flags are omitted, the agent uses `~/Library/Logs/<label>.log` and
`~/Library/Logs/<label>.err.log`. To stop the default agent, run
`launchctl bootout "gui/$(id -u)/com.callpilot.scheduled-caller"` and remove
its plist to prevent loading on the next login. For cron, invoke `tick`
with the same helpers once per minute. A running app can also trigger
`tick` on `NSWorkspace.didWakeNotification` for immediate catch-up.

Each helper is an executable invoked directly, with a single JSON object
on stdin and a 15-second timeout. The checker prints its three Boolean
fields as a JSON object on stdout. The dialer receives a slot with the
decision fields and should return promptly after submitting the call.
The notification helper receives the alert object. An exit status of zero
signals success. Calls handled by a helper have status `dispatched` or
`failed`. If using a notification helper, avoid also posting the returned
alerts from SwiftUI.

The CLI exits 0 on success, 1 for hook failures with per-slot `errors` and
2 for input or database errors with an `error` string. A negative readiness
result is a valid check. Callback diagnostics are excluded from JSON.

### Delivery guarantees

SQLite commits the unique schedule, UTC slot and phase claim before invoking
any hook. For execution, advancing the schedule happens in the same transaction.
Overlapping polls and restarts cannot dial the same slot twice. A crash between
the commit and the dialer, a failed hook or lost stdout can lose a request.
There is no automatic retry because the dialer may have accepted it already.
Pause and cancel cannot retract work that has already been claimed.

## Tests

The Python runtime uses only the standard library. The tests require pytest
and use temporary databases and local stub helpers. They place no real calls
and install no agents. On macOS they lint the XML with `plutil`. Install
the Swift toolchain for the Foundation decoding test, which skips if the
`swift` executable is unavailable.

```sh
python3 -B -m pytest -q -p no:cacheprovider test_scheduled_caller.py
```
