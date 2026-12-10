"""Shared flash prerequisite contract for Agent runtime probes, Ansible & tests.

ADR-0071 §5.1 / B17-U2:
- Single shared contract between Agent read-only probe (`backend/agent/flash_preflight.py`),
  Ansible `tools/ansible/group_vars/linux_hosts.yml` / playbooks, and symmetry
  tests (`tests/test_flash_provisioning_prereqs_2133.py`).
- Does NOT modify published script trees under `backend/agent/scripts/flash_preflight/`
  (ADR-0051).
"""

from __future__ import annotations

import hashlib
import json

FLASH_PREREQS_CONTRACT_VERSION = "2026.12.09"

# SP Flash Tool V5 Qt/X runtime libraries
FLASH_V5_PACKAGES: tuple[str, ...] = (
    "libice6",
    "libsm6",
    "libxrender1",
    "libfontconfig1",
    "libglib2.0-0",
)

# SP Flash Tool V6 GL + Kerberos runtime libraries
FLASH_V6_PACKAGES: tuple[str, ...] = (
    "libcom-err2",
    "libgl1",
    "libglvnd0",
    "libglx0",
    "libgssapi-krb5-2",
    "libkeyutils1",
    "libkrb5-3",
)

# Unisoc fastboot package
FLASH_UNISOC_PACKAGES: tuple[str, ...] = ("fastboot",)

# VBUS hub power-cycle package
FLASH_VBUS_PACKAGES: tuple[str, ...] = ("uhubctl",)

FLASH_ALL_PACKAGES: tuple[str, ...] = (
    *FLASH_V5_PACKAGES,
    *FLASH_V6_PACKAGES,
    *FLASH_UNISOC_PACKAGES,
    *FLASH_VBUS_PACKAGES,
)

# MTK ttyACM serial port udev rules (#2133 / #2284 / #2353)
MTK_TTYACM_UDEV_RULE_PATH = "/etc/udev/rules.d/98-ttyacm-mtk.rules"
MTK_TTYACM_UDEV_RULE_LINE = (
    'KERNEL=="ttyACM*", ATTRS{idVendor}=="0e8d", GROUP="dialout", MODE="0660"\n'
)
MTK_TTYACM_UDEV_RULE_LINE_LEGACY = (
    'KERNEL=="ttyACM*", ATTRS{idVendor}=="0e8d", MODE="0666"\n'
)

# ModemManager ignore rule for MTK preloader/BROM (#2133 / ADR-0040 D8 R2)
MODEMMANAGER_IGNORE_RULE_PATH = "/etc/udev/rules.d/99-ttyacms.rules"
MODEMMANAGER_IGNORE_RULE_LINE = (
    'ATTRS{idVendor}=="0e8d", ENV{ID_MM_DEVICE_IGNORE}="1"\n'
)

# Android USB (adb/fastboot) usbfs node rule (#3493)
ANDROID_USB_UDEV_RULE_PATH = "/etc/udev/rules.d/90-android.rules"
ANDROID_USB_UDEV_RULE_LINE = (
    'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", MODE="0660", GROUP="plugdev"\n'
)
ANDROID_USB_UDEV_RULE_LINE_LEGACY = (
    'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", MODE="0666"\n'
)


def flash_prereqs_contract_digest() -> str:
    """Return deterministic sha256:<hex> digest of the flash prerequisites contract."""
    payload = {
        "version": FLASH_PREREQS_CONTRACT_VERSION,
        "v5_packages": list(FLASH_V5_PACKAGES),
        "v6_packages": list(FLASH_V6_PACKAGES),
        "unisoc_packages": list(FLASH_UNISOC_PACKAGES),
        "vbus_packages": list(FLASH_VBUS_PACKAGES),
        "udev_rules": {
            MTK_TTYACM_UDEV_RULE_PATH: [
                MTK_TTYACM_UDEV_RULE_LINE.strip(),
                MTK_TTYACM_UDEV_RULE_LINE_LEGACY.strip(),
            ],
            MODEMMANAGER_IGNORE_RULE_PATH: [
                MODEMMANAGER_IGNORE_RULE_LINE.strip(),
            ],
            ANDROID_USB_UDEV_RULE_PATH: [
                ANDROID_USB_UDEV_RULE_LINE.strip(),
                ANDROID_USB_UDEV_RULE_LINE_LEGACY.strip(),
            ],
        },
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


FLASH_PREREQS_CONTRACT_DIGEST = flash_prereqs_contract_digest()
