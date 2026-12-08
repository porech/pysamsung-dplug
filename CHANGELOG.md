# Changelog

All notable changes to `pysamsung-dplug` are documented here.
This project adheres to [Semantic Versioning](https://semver.org/).

## 1.1.0 — 2026-12-08

### Added
- Recognize the legacy `DRC-1.00` greeting during probing, client connections,
  and live streams. Expose the greeting so integrations can identify legacy units.
  The existing TLS configuration continues to apply.

## 1.0.0 — 2026-06-15

First stable release. 🎉

### Added
- Structured **DPLUG/AC14K protocol documentation** under `docs/`.

## 0.9.1 — 2026-06-15

### Added
- Full **type annotations**; the package passes `mypy --strict`, now enforced in CI.

## 0.9.0 — 2026-06-15

### Added
- `SamsungAcStream` **availability callback** to react to the live connection
  going up or down.

## 0.8.0 — 2026-06-15

### Added
- Commands for **power usage / logging** (`GetPowerUsage`, `Get`/`Set`/`Reset`
  power logging), **nickname** (`ChangeNickname`), and **region code**
  (`Get`/`Set` region code).

## 0.7.0 — 2026-06-15

### Added
- **On-device scheduling**: `Get`/`Set`/`DeleteSchedule` with local↔UTC
  conversion, plus unit tests and CI.

## 0.6.0 — 2026-06-15

### Added
- Capture the unit's internal **clock** (`StartFrom`) on both the client and the
  stream; `parse_start_from()` helper.

## 0.5.1 — 2026-06-15

### Added
- Public `set_on_update()` callback and an `auth_failed` flag for re-auth flows.

## 0.5.0 — 2026-06-15

### Changed
- Commands are now **confirmed via push** (event-driven waiter) instead of
  re-polling, removing state flicker.

## 0.4.0 — 2026-06-15

### Added
- `SamsungAcStream`: a **persistent connection** with live push updates and
  automatic reconnection.

## 0.3.0 — 2026-06-15

### Added
- **OptionCode** capability decoder for `AC_ADD2_OPTIONCODE`.

## 0.2.0 — 2026-06-15

### Added
- `async_provision()` (`APConnectionConfig`) for Wi-Fi setup and
  `async_get_sw_info()`.

## 0.1.0 — 2026-06-15

Initial release.

### Added
- Async **DPLUG/2878 client** for old Samsung air conditioners: TLS transport,
  authentication, and `DeviceState` read/control.
