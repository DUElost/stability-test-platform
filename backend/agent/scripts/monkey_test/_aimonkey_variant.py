"""Select the aimonkey APK variant matching a device's Android SDK.

AIMonkey bundle layout (``aimonkey@20261230`` onward)::

    <bundle_root>/
      variants.json
      variants/android-16/aimonkey.apk   # e.g. 20260317 APK, SDK <= 36
      variants/android-17/aimonkey.apk   # e.g. 20261225 APK, SDK == 37
      ...common files (aim, aim.jar, MonkeyTestAi.sh, blacklist.txt, ...)

``variants.json``::

    {
      "schema_version": 1,
      "variants": [
        {"id": "android-16", "match": {"android_sdk": {"max": 36}},
         "apk": "variants/android-16/aimonkey.apk"},
        {"id": "android-17", "match": {"android_sdk": {"min": 37, "max": 37}},
         "apk": "variants/android-17/aimonkey.apk"}
      ]
    }

Legacy bundles without ``variants.json`` keep using the historical root
``aimonkey.apk`` (explicit ``aimonkey_dir`` overrides / old fixtures).
Selection is fail-closed: missing SDK, unknown SDK, ambiguous matches, broken
manifests and missing/traversal APK paths all raise ``AimonkeyVariantError``.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

LEGACY_VARIANT_ID = "legacy-root"
_VARIANT_MATCH_KEYS = {"android_sdk"}
_SDK_BOUND_KEYS = {"min", "max"}


class AimonkeyVariantError(ValueError):
    """Invalid bundle manifest or no unique variant for the device."""


def parse_android_sdk(raw: str | None) -> int | None:
    """Parse ``getprop ro.build.version.sdk`` output to a positive int, else None."""
    if raw is None:
        return None
    lines = str(raw).strip().splitlines()
    text = lines[0].strip() if lines else ""
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _sdk_matches(match: Any, sdk: int) -> bool:
    if not isinstance(match, dict) or not match:
        raise AimonkeyVariantError("variants.json 条目的 match 必须是非空对象")
    unknown = set(match) - _VARIANT_MATCH_KEYS
    if unknown:
        raise AimonkeyVariantError(
            f"variants.json match 含未知条件: {sorted(unknown)}"
        )
    spec = match.get("android_sdk")
    if not isinstance(spec, dict) or not spec:
        raise AimonkeyVariantError("variants.json match 必须声明 android_sdk 范围")
    bad = set(spec) - _SDK_BOUND_KEYS
    if bad:
        raise AimonkeyVariantError(
            f"variants.json android_sdk 含未知键: {sorted(bad)}"
        )
    lo, hi = spec.get("min"), spec.get("max")
    if lo is None and hi is None:
        raise AimonkeyVariantError("variants.json android_sdk 至少需要 min 或 max")
    if lo is not None and not _is_int(lo):
        raise AimonkeyVariantError(f"variants.json android_sdk.min 非法: {lo!r}")
    if hi is not None and not _is_int(hi):
        raise AimonkeyVariantError(f"variants.json android_sdk.max 非法: {hi!r}")
    if lo is not None and hi is not None and lo > hi:
        raise AimonkeyVariantError(
            f"variants.json android_sdk 范围非法: min={lo} > max={hi}"
        )
    if lo is not None and sdk < lo:
        return False
    if hi is not None and sdk > hi:
        return False
    return True


def _safe_apk_path(bundle_dir: Path, rel: Any) -> Path:
    if not isinstance(rel, str) or not rel.strip():
        raise AimonkeyVariantError("variants.json 条目缺少 apk 相对路径")
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise AimonkeyVariantError(f"variants.json apk 路径非法: {rel!r}")
    root = bundle_dir.resolve()
    candidate = (bundle_dir / rel_path).resolve()
    if candidate != root and root not in candidate.parents:
        raise AimonkeyVariantError(f"variants.json apk 越出 bundle: {rel!r}")
    if not candidate.is_file() or candidate.stat().st_size <= 0:
        raise AimonkeyVariantError(f"aimonkey APK 缺失或为空: {candidate}")
    return candidate


def select_apk(bundle_dir: str | Path, device_sdk: int | None) -> tuple[str, Path]:
    """Return ``(variant_id, apk_path)`` for the given device SDK.

    Fail-closed when ``variants.json`` exists: SDK must be known and match
    exactly one variant. Legacy bundles (no ``variants.json``) fall back to
    the root ``aimonkey.apk`` for explicit overrides/old fixtures.
    """
    bundle = Path(bundle_dir)
    variants_file = bundle / "variants.json"
    if not variants_file.is_file():
        legacy = bundle / "aimonkey.apk"
        if legacy.is_file() and legacy.stat().st_size > 0:
            return LEGACY_VARIANT_ID, legacy
        raise AimonkeyVariantError(
            "aimonkey bundle 缺少 variants.json 且不存在根 aimonkey.apk"
        )
    try:
        doc = json.loads(variants_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AimonkeyVariantError(f"variants.json 不可读/非法: {exc}") from exc
    if not isinstance(doc, dict):
        raise AimonkeyVariantError("variants.json 顶层必须是对象")
    variants = doc.get("variants")
    if not isinstance(variants, list) or not variants:
        raise AimonkeyVariantError("variants.json 缺少非空 variants 列表")
    if not _is_int(device_sdk) or device_sdk <= 0:
        raise AimonkeyVariantError(
            "variants.json 存在但设备 Android SDK 不可用"
            "（getprop ro.build.version.sdk 为空或非整数）"
        )
    matches: list[tuple[str, Any]] = []
    seen_ids: set[str] = set()
    for item in variants:
        if not isinstance(item, dict):
            raise AimonkeyVariantError("variants.json 条目必须是对象")
        variant_id = item.get("id")
        if not isinstance(variant_id, str) or not variant_id.strip():
            raise AimonkeyVariantError("variants.json 条目缺少 id")
        if variant_id in seen_ids:
            raise AimonkeyVariantError(f"variants.json 存在重复 id: {variant_id}")
        seen_ids.add(variant_id)
        if _sdk_matches(item.get("match"), device_sdk):
            matches.append((variant_id, item.get("apk")))
    if not matches:
        known = ", ".join(sorted(seen_ids))
        raise AimonkeyVariantError(
            f"无匹配 Android SDK {device_sdk} 的 aimonkey 变体（已声明: {known}）"
        )
    if len(matches) > 1:
        ids = ", ".join(m[0] for m in matches)
        raise AimonkeyVariantError(
            f"Android SDK {device_sdk} 命中多个 aimonkey 变体: {ids}"
        )
    variant_id, rel = matches[0]
    return variant_id, _safe_apk_path(bundle, rel)


def sha256_file(path: str | Path) -> str:
    """Return hex sha256 of ``path`` (used in step metrics for audit)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
