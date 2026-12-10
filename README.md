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
- Moving either maximum scales its own minimum in both directions, rounded to the nearest MHz and limited by the hardware floor. Editing a minimum sets a new ratio without moving its maximum. Both sliders for a component show the same hardware scale; moving the minimum cannot set it above the selected maximum.
- Hardware lock ceilings use the detected cap automatically instead of requiring a second manually-entered cap.

## Profiles

PowerCell stores settings in the normal Decky settings area and supports both:

- `default` profile values
- per-game profile values when per-game profiles are enabled

CPU and GPU slider changes appear immediately and apply to the active profile after you stop adjusting them.

## Hardware Limits

On Steam Deck, **System Info** shows the TDP, CPU and
GPU ceilings reported by Linux. If Linux does not report a ceiling, PowerCell
disables the matching controls without removing saved profile settings.

When per-game profiles are enabled, PowerCell automatically switches between
the saved plugged-in and battery profiles. There is no separate AC toggle.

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


## External power alert

In Gaming Mode, PowerCell shows an **External power lost** toast when the Deck switches from stable external power to battery drain for about eight seconds. It works at any battery percentage, ignores momentary drops, and alerts once until external power is restored. It does not change TDP, charging limits, or send phone notifications.

## Decky Plugin Store

Until PowerCell is in the **Decky Plugin Store**, its temporary **Advanced → Update and Reload PowerCell** button fetches the latest main-branch commit from this repo and reloads only PowerCell. One local administrator installation is needed to add the button. It fetches public source directly from GitHub. No GitHub login, package, signing step, or settings upload is involved. The updater keeps the previous plugin source files on the Deck.

Once listed, use the Decky Plugin Store's normal updates and remove the temporary button. This repo tracks the Python backend and current prebuilt UI, not user settings, logs, or the existing bundled binaries.
