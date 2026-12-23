# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Ask Kodi about two other add-ons: the old one that this one replaces, and the provider.

Nothing here raises. Kodi may not answer, and then the state is unknown.
"""

import json
import re

import xbmc

# Up to 0.5.0 this add-on had this ID and the name Audio Subtitle Sync. Both correct
# the same subtitles, so they must never work together.
OLD_ADDON = "service.audio.subsync"
PROVIDER = "service.subtitles.opensubtitles-com"
# The first version that tells other add-ons about a download. Its betas do so too.
PROVIDER_MAJOR = 2
VERSION = re.compile(r"([0-9]{1,9})(?:[.~+-][0-9A-Za-z.~+-]{0,40})?")
# Kodi's error for an ID that it does not know (InvalidParams in AddonsOperations.cpp).
NOT_INSTALLED = -32602


def addon_property(addon, name):
    """Return (installed, value). None instead of the pair: no readable answer."""
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "Addons.GetAddonDetails",
        "params": {"addonid": addon, "properties": [name]},
    }
    try:
        reply = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
        if "error" in reply:
            return (False, None) if reply["error"]["code"] == NOT_INSTALLED else None
        return True, reply["result"]["addon"][name]
    except Exception:  # noqa: BLE001 - whatever is wrong, the state is unknown
        return None


def old_addon():
    """Return "off" (also when it is not installed), "enabled" or "unknown"."""
    found = addon_property(OLD_ADDON, "enabled")
    if found and (not found[0] or found[1] is False):
        return "off"
    return "enabled" if found and found[1] is True else "unknown"


def unfit_provider():
    """Return "missing" or the version when it is too old. None: it fits, or unknown."""
    found = addon_property(PROVIDER, "version")
    if not found:
        return None
    installed, version = found
    if not installed:
        return "missing"
    known = VERSION.fullmatch(version) if isinstance(version, str) else None
    return version if known and int(known[1]) < PROVIDER_MAJOR else None
