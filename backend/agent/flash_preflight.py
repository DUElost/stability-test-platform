"""Read-only runtime probe for ``flash`` host capability (ADR-0071 §5.1 / B17-U2).

Strictly read-only: inspects installed dpkg packages (with Debian 13 ``t64``
fallback), ``/etc/udev/rules.d`` rules (0660+group or 0666 legacy), and
current process supplementary groups (``dialout`` / ``plugdev``).
Never modifies packages, groups, or udev rules and never invokes ``sudo``.
"""

from __future__ import annotations

import grp
import os
import subprocess
from typing import Any, Callable, Optional

from .contracts.flash_prereqs import (
    FLASH_ALL_PACKAGES,
    FLASH_PREREQS_CONTRACT_DIGEST,
)

_DEFAULT_UDEV_RULES_DIR = "/etc/udev/rules.d"


def _process_in_group(group_name: str) -> bool:
    """Return True if the current Agent process group set includes ``group_name``."""
    try:
        gid = grp.getgrnam(group_name).gr_gid
    except (KeyError, OSError, ValueError):
        return False
    try:
        return gid in os.getgroups() or os.getgid() == gid
    except OSError:
        return False


def _read_udev_rule_contents(rules_dir: str) -> list[str]:
    try:
        names = sorted(n for n in os.listdir(rules_dir) if n.endswith(".rules"))
    except OSError:
        return []
    contents: list[str] = []
    for name in names:
        path = os.path.join(rules_dir, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                contents.append(handle.read())
        except OSError:
            continue
    return contents


def _mtk_ttyacm_rule_form(rule_contents: list[str]) -> Optional[str]:
    """Return ``'0660'``, ``'0666'``, or ``None`` for MTK ttyACM udev rule."""
    for content in rule_contents:
        for line in content.splitlines():
            low = line.strip().lower().replace(" ", "")
            if not low or low.startswith("#"):
                continue
            if 'idvendor}=="0e8d"' not in low and 'idvendor=="0e8d"' not in low:
                continue
            if "ttyacm" not in low:
                continue
            if "0660" in low and "dialout" in low:
                return "0660"
            if "0666" in low:
                return "0666"
    return None


def _mm_ignore_rule_present(rule_contents: list[str]) -> bool:
    for content in rule_contents:
        for line in content.splitlines():
            low = line.strip().lower().replace(" ", "")
            if not low or low.startswith("#"):
                continue
            if ('idvendor}=="0e8d"' in low or 'idvendor=="0e8d"' in low) and (
                "id_mm_device_ignore" in low
            ):
                return True
    return False


def _android_usb_rule_form(rule_contents: list[str]) -> Optional[str]:
    """Return ``'0660'``, ``'0666'``, or ``None`` for Android usbfs udev rule."""
    for content in rule_contents:
        for line in content.splitlines():
            low = line.strip().lower().replace(" ", "")
            if not low or low.startswith("#"):
                continue
            if 'subsystem=="usb"' not in low or 'devtype}=="usb_device"' not in low:
                continue
            if "0660" in low and "plugdev" in low:
                return "0660"
            if "0666" in low:
                return "0666"
    return None


def _query_installed_packages(
    packages: tuple[str, ...],
    *,
    runner: Optional[Callable[..., Any]] = None,
) -> tuple[Optional[set[str]], Optional[str]]:
    """Query dpkg statuses for ``packages`` and ``*-0t64`` aliases in one call."""
    candidates: list[str] = []
    for pkg in packages:
        candidates.append(pkg)
        if pkg.endswith("-0"):
            candidates.append(f"{pkg}t64")

    exec_fn = runner or subprocess.run
    try:
        proc = exec_fn(
            ["dpkg-query", "-W", "-f=${Package}\\t${Status}\\n", *candidates],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError as exc:
        return None, f"dpkg_unavailable:{type(exc).__name__}"
    except subprocess.TimeoutExpired:
        return None, "dpkg_timeout"

    installed: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        if "\t" not in line:
            continue
        name, status = line.split("\t", 1)
        if status.strip() == "install ok installed":
            installed.add(name.strip())
    return installed, None


def probe_flash_host_status(
    *,
    rules_dir: str = _DEFAULT_UDEV_RULES_DIR,
    runner: Optional[Callable[..., Any]] = None,
    group_checker: Optional[Callable[[str], bool]] = None,
) -> dict[str, Any]:
    """Probe read-only host readiness for ``flash`` capability (ADR-0071 §5.1)."""
    missing_items: list[str] = []
    warnings: list[str] = []
    in_group = group_checker or _process_in_group

    installed, dpkg_err = _query_installed_packages(FLASH_ALL_PACKAGES, runner=runner)
    if dpkg_err is not None or installed is None:
        missing_items.append(dpkg_err or "dpkg_unavailable")
    else:
        for pkg in FLASH_ALL_PACKAGES:
            has_pkg = pkg in installed or (pkg.endswith("-0") and f"{pkg}t64" in installed)
            if not has_pkg:
                missing_items.append(f"pkg:{pkg}")

    rule_contents = _read_udev_rule_contents(rules_dir)
    mtk_form = _mtk_ttyacm_rule_form(rule_contents)
    if mtk_form is None:
        missing_items.append("udev:98-ttyacm-mtk.rules")
    elif mtk_form == "0660" and not in_group("dialout"):
        missing_items.append("group:dialout")
    elif mtk_form == "0666":
        warnings.append("udev_legacy_0666:98-ttyacm-mtk.rules")

    if not _mm_ignore_rule_present(rule_contents):
        missing_items.append("udev:99-ttyacms.rules")

    adb_form = _android_usb_rule_form(rule_contents)
    if adb_form is None:
        missing_items.append("udev:90-android.rules")
    elif adb_form == "0660" and not in_group("plugdev"):
        missing_items.append("group:plugdev")
    elif adb_form == "0666":
        warnings.append("udev_legacy_0666:90-android.rules")

    ready = len(missing_items) == 0
    return {
        "ready": ready,
        "capability": ready,
        "missing_items": missing_items,
        "warnings": warnings,
        "contract_digest": FLASH_PREREQS_CONTRACT_DIGEST,
    }
