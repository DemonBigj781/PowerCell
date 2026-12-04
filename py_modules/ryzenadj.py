import subprocess
import os
import shutil
import decky_plugin
from time import sleep
import device_utils
from plugin_settings import get_nested_setting

LOCAL_RYZENADJ = f'{decky_plugin.DECKY_USER_HOME}/.local/bin/ryzenadj'
NIX_RYZENADJ = f'{decky_plugin.DECKY_USER_HOME}/.nix-profile/bin/ryzenadj'
FALLBACK_RYZENADJ = os.path.join(os.environ.get('DECKY_PLUGIN_DIR', f'{decky_plugin.DECKY_USER_HOME}/homebrew/plugins/PowerTDPMerge'), 'bin', 'ryzenadj')

RYZENADJ_PATH = None

def get_ryzenadj_path():
  global RYZENADJ_PATH

  if RYZENADJ_PATH:
    return RYZENADJ_PATH

  if not device_utils.is_intel():
    # allow for custom override of ryzenadj for SteamOS
    if os.path.exists(LOCAL_RYZENADJ):
        RYZENADJ_PATH = LOCAL_RYZENADJ
    elif os.path.exists(NIX_RYZENADJ):
      RYZENADJ_PATH = NIX_RYZENADJ
    else:
      RYZENADJ_PATH = shutil.which('ryzenadj')

    if RYZENADJ_PATH == None and os.path.exists(FALLBACK_RYZENADJ):
      # last resort fallback
      RYZENADJ_PATH = FALLBACK_RYZENADJ

  return RYZENADJ_PATH

def set_tdp(tdp: int):
  tdp = tdp * 1000

  path = get_ryzenadj_path()

  if path:
    commands = [
      path,
      '--stapm-limit', f"{tdp}",
      '--fast-limit', f"{tdp}",
      '--slow-limit', f"{tdp}",
      '--tctl-temp', f"95",
      '--apu-skin-temp', f"95",
      '--dgpu-skin-temp', f"95"
    ]

    decky_plugin.logger.info(f'setting TDP via ryzenadj with args {commands}')

    results = subprocess.call(commands)
    return results
