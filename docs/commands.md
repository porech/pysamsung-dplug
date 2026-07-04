# Other commands

Beyond [state & control](state-and-control.md) and [scheduling](scheduling.md),
the protocol has a handful of less-common commands, all decoded from the app.
Older units may not implement every one — treat a `Status="Fail"` as
"unsupported on this unit" rather than an error. Gate on
[`OPTIONCODE`](capabilities.md) where a flag exists (e.g. power usage needs the
`POWER_CONSUMPTION_TYPE` bit).

## Firmware versions — `GetSWInfo`

```
←  <Request Type="GetSWInfo" DUID="F8042E3F89A6"></Request>
→  <Response Type="GetSWInfo" …><SWInfo Version="…"/><PannelInfo Version="…"/><OutDoorInfo Version="…"/></Response>
```

Returns three versions: indoor software (`SWInfo`), the panel (`PannelInfo` —
spelled with two n's on the wire), and the outdoor unit (`OutDoorInfo`).
Library: `async_get_sw_info()` → `{"sw":…, "panel":…, "outdoor":…}`.

## Power-usage history — `GetPowerUsage`

```
←  <Request Type="GetPowerUsage"><PowerUsage from="yy-MM-dd HH:mm" to="yy-MM-dd HH:mm" Unit="Hour|Day"/></Request>
→  <Response Type="GetPowerUsage" …>
     <PowerUsage Date="yy-MM-dd HH:mm" PowerUsage="123" UsageTime="45"/> …
   </Response>
```

- `from`/`to` timestamps are **UTC**, format `yy-MM-dd HH:mm` (two-digit year).
  Convert from the user's timezone.
- `Unit` is `Hour` or `Day` (bucket granularity).
- Each result `<PowerUsage Date=… PowerUsage=… UsageTime=…/>` is one bucket
  (the request-style element with `from`/`to` and no `Date` is echoed — skip it).
- **Both `PowerUsage` and `UsageTime` are scaled ×10** — divide by 10 to get
  kWh and operating hours respectively (the app does this).
- **Each bucket is a running cumulative total, not the consumption within that
  bucket.** The value climbs across buckets while the unit runs and stays flat
  while it is idle, so the **latest bucket by timestamp is the current meter
  reading** (take the latest, not the maximum — that stays correct across a
  `ResetPowerLogging`). `UsageTime`÷10 matches the DeviceState operating-hours
  counter `AC_ADD2_USEDTIME`÷10.
- **A negative value (`-0.1`) is a "no data / logging off" sentinel** — buckets
  before logging was enabled, or on units that don't meter energy, report it.
  Skip any bucket with a negative `PowerUsage`/`UsageTime`.
- Energy metering (a non-zero `PowerUsage`) requires the `usage`
  ([`POWER_CONSUMPTION_TYPE`, bit 16384](capabilities.md)) capability; units
  without it still report cumulative operating hours in `UsageTime` but leave
  `PowerUsage` at 0.

Library: `async_get_power_usage(date_from, date_to, unit="Hour", tz=…)` →
`list[PowerUsageEntry]` (bucket time in local `tz`, `power_kwh`, `hours`).

### Logging controls

The unit only accumulates usage history if logging is enabled.

| Command | Wire |
|---------|------|
| Read mode | `<Request Type="GetPowerLoggingMode"></Request>` → response with `Mode="Enable\|Disable"` |
| Set mode | `<Request Type="SetPowerLoggingMode" Mode="Enable\|Disable"></Request>` |
| Reset counters | `<Request Type="ResetPowerLogging"></Request>` |

Library: `async_get_power_logging_mode()` (→ `bool | None`),
`async_set_power_logging(enable)`, `async_reset_power_logging()`.

## Nickname — `ChangeNickname`

```
←  <Request Type="ChangeNickname"><ChangeNickname DUID="F8042E3F89A6" Nickname="Living room"/></Request>
→  <Response Type="ChangeNickname" Status="Okay"/>
```

Library: `async_set_nickname(nickname)`.

## Region code — `Get` / `SetRegionCode`

```
←  <Request Type="GetRegionCode"></Request>
→  <Response Type="GetRegionCode" …><RegionCode Code="…"/></Response>

←  <Request Type="SetRegionCode"><RegionCode DUID="F8042E3F89A6" Code="…"/></Request>
→  <Response Type="SetRegionCode" Status="Okay"/>
```

The region code affects market-specific behaviour. Library:
`async_get_region_code()` (→ `str | None`), `async_set_region_code(code)`.

---
*Code: [`commands.py`](../src/samsung_dplug/commands.py); wired up in
[`client.py`](../src/samsung_dplug/client.py) and
[`stream.py`](../src/samsung_dplug/stream.py).*
