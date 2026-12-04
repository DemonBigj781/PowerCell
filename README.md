# PowerCell

PowerCell is a Decky plugin for Steam Deck power tuning with a bias toward stable frametimes instead of aggressive mode switching.

## What It Does

- Applies per-game or default TDP profiles.
- Applies CPU min/max clock ceilings without overriding the system governor.
- Applies GPU min/max clock ceilings directly, without GPU mode presets.
- Auto-detects Steam Deck hardware caps and uses those detected limits for lock ceilings.
- Shows live CPU clock, GPU clock, package power, FPS, and frame time in the plugin UI.

## Behavior Changes

PowerCell intentionally avoids the older behavior that tended to cause oscillation on heavy games.

- CPU governor, EPP, SMT, and CPU boost are no longer forced by profile application.
- GPU presets such as battery, balance, performance, and fixed mode are no longer used.
- CPU and GPU clock profiles now persist as direct min/max ranges.
- Hardware lock ceilings use the detected cap automatically instead of requiring a second manually-entered cap.

## Profiles

PowerCell stores settings in the normal Decky settings area and supports both:

- `default` profile values
- per-game profile values when per-game profiles are enabled

CPU clock changes are applied and persisted for the active profile immediately.

## Hardware Locks

On Steam Deck, **Advanced Options > Hardware Locks** exposes lock toggles for:

- TDP ceiling
- CPU ceiling
- GPU ceiling

Extended ranges are only available when the BIOS/kernel report a higher safe ceiling.
When a hardware lock is enabled, PowerCell uses that detected cap automatically.

## Telemetry

The live telemetry panel currently reports:

- CPU clock in `MHz`
- GPU clock in `MHz`
- package power in `W`
- FPS
- frame time in `ms`
- current gamescope focus target

Frame telemetry is sourced from the local gamescope stats pipe when available.

## Installation

Decky loads the plugin from your plugin directory as usual. If you are managing it locally on this system, keep the plugin contents under:

`~/homebrew/plugins/PowerTDPMerge`

The displayed plugin name in Decky is `PowerCell`.

## Development

Useful local commands:

`python -m unittest discover -s tests`

If you need to rebuild the frontend bundle, use the existing package scripts in `package.json`.

## Notes

- MangoHud is installed on this system and can be used alongside gamescope for external overlay validation.
- PowerCell is tuned for Steam Deck behavior first.
- The repository path has not been renamed yet, but the project and plugin name are now `PowerCell`.

## Signed PowerCell updates

This private repo preserves the Python backend and the current prebuilt Decky UI bundle. It is an update for an existing PowerCell installation; it does not ship the existing binary runtime or user settings. Install the bootstrap locally once, then use **Advanced → Update and Reload PowerCell**. The update checks this repository only when clicked, accepts only signed stable releases, keeps the old files as a rollback, and reloads PowerCell rather than rebooting.

A local Deck-user GitHub CLI session is required to access the private repository. This plugin does not save GitHub credentials. Do not add settings, logs, pickled archives, signing keys, or local rollback folders to the repo.
