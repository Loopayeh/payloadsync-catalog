#!/usr/bin/env python3
"""Auto-update payloads_extra.json from upstream GitHub releases.

Standard library only (Python 3.12+).

Usage:
    python tools/auto_update.py                       # sync and write payloads_extra.json
    python tools/auto_update.py --dry-run             # report what would change, no writes/downloads
    python tools/auto_update.py --only ps5-control-hub
    python tools/auto_update.py --today 2026-12-31

Configuration lives in auto_update.json at the repository root. For every
configured payload id the script:

  1. fetches the repository's releases (GitHub REST API),
  2. selects the latest published release (drafts are skipped; prereleases are
     skipped unless ``allow_prerelease`` is true; a fixed release can be pinned
     with ``tag``),
  3. selects the release asset matching ``asset`` / ``asset_regex`` / ``exclude``,
  4. compares the upstream version with the catalog entry using the PS5 Payload
     Manager version rules (ported below: v prefix optional, numeric/alpha
     tokens, pre-release suffixes) -- nothing is downloaded unless upstream is
     actually newer,
  5. downloads the asset, computes its SHA-256, and updates only ``filename``,
     ``url``, ``version``, ``last_update`` and ``checksum`` for that entry.

Every other field, the entry order and the field order are left untouched,
entries are never deleted and firmware_support.json is never touched.
Individual payload failures are logged and skipped; the exit code is non-zero
only for fatal configuration / catalog / write errors.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "auto_update.json"
DEFAULT_CATALOG_PATH = ROOT / "payloads_extra.json"

CONFIG_VERSION = 1
USER_AGENT = "payloadsync-catalog-auto-update/1.0 (+https://github.com/Loopayeh/payloadsync-catalog)"
GITHUB_API_ROOT = "https://api.github.com"
RELEASES_PER_PAGE = 100
DEFAULT_TIMEOUT = 60.0
DOWNLOAD_CHUNK_SIZE = 64 * 1024
MIN_ASSET_BYTES = 1024  # a valid download must be strictly larger than 1 KB

# The only catalog fields the script is allowed to change, in catalog order.
UPDATABLE_FIELDS = ("filename", "url", "version", "last_update", "checksum")

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

RULE_KEYS = {
    "repo",
    "asset",
    "asset_regex",
    "exclude",
    "tag",
    "version_from",
    "allow_prerelease",
    "enabled",
    "note",
}


class ConfigError(ValueError):
    """Fatal problem in auto_update.json."""


class CatalogError(ValueError):
    """Fatal problem in payloads_extra.json."""


def default_log(message: str) -> None:
    print(message, flush=True)


# ---------------------------------------------------------------------------
# Version rules (ported from PS5 Payload Manager's update_rules.c, the same
# algorithm PayloadSync uses; pure Python, no PayloadSync import).
# ---------------------------------------------------------------------------

def _is_digit(c: str) -> bool:
    return "0" <= c <= "9"


def _is_letter(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z")


def tokenize_version(value: str) -> list[str]:
    """Trim, drop one leading v/V, then split into ASCII digit/letter runs."""
    s = str(value or "").strip()
    if s[:1] in ("v", "V"):
        s = s[1:].strip()
    tokens: list[str] = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if _is_digit(c):
            j = i
            while j < n and _is_digit(s[j]):
                j += 1
            tokens.append(s[i:j])
            i = j
        elif _is_letter(c):
            j = i
            while j < n and _is_letter(s[j]):
                j += 1
            tokens.append(s[i:j])
            i = j
        else:
            i += 1
    return tokens


def _parse_catalog_date(value: str) -> float | None:
    """Parse YYYY-MM-DD[THH:MM[:SS][Z]] the way the catalog stores dates."""
    m = re.fullmatch(
        r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::(\d{2}))?(Z)?)?",
        str(value or ""),
    )
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    h, mi, sec = int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0)
    if not (1 <= mo <= 12 and d <= 31 and h <= 23 and mi <= 59 and sec <= 59):
        return None
    try:
        if m.group(4) is None or m.group(7):
            return datetime(y, mo, d, h, mi, sec, tzinfo=timezone.utc).timestamp()
        return time.mktime((y, mo, d, h, mi, sec, 0, 0, -1))
    except (ValueError, OverflowError, OSError):
        return None


def _tie_break(last_a: str, last_b: str) -> int:
    a, b = str(last_a or ""), str(last_b or "")
    if not a or not b or a == b:
        return 0
    ta, tb = _parse_catalog_date(a), _parse_catalog_date(b)
    if ta is not None and tb is not None:
        if ta != tb:
            return 1 if ta > tb else -1
    if a == b:
        return 0
    return 1 if a > b else -1


def compare_versions(a: str, b: str, last_a: str = "", last_b: str = "") -> int:
    """Compare two version strings. Returns 1 if a > b, -1 if a < b, 0 equal."""
    a, b = str(a or ""), str(b or "")
    if not a and not b:
        return _tie_break(last_a, last_b)
    if not a:
        return -1
    if not b:
        return 1

    ta, tb = tokenize_version(a), tokenize_version(b)
    if not ta and not tb:
        return _tie_break(last_a, last_b)
    if not ta:
        return -1
    if not tb:
        return 1

    for i in range(max(len(ta), len(tb))):
        if i >= len(ta):
            # b continues: a numeric token is a sub-version (higher), a letter
            # token is a pre-release suffix (lower).
            return -1 if _is_digit(tb[i][0]) else 1
        if i >= len(tb):
            return 1 if _is_digit(ta[i][0]) else -1
        x, y = ta[i], tb[i]
        xd, yd = _is_digit(x[0]), _is_digit(y[0])
        if xd != yd:
            return 1 if xd else -1
        if xd:
            xs, ys = x.lstrip("0") or "0", y.lstrip("0") or "0"
            if len(xs) != len(ys):
                return 1 if len(xs) > len(ys) else -1
            if xs != ys:
                return 1 if xs > ys else -1
        else:
            xl, yl = x.lower(), y.lower()
            if xl != yl:
                return 1 if xl > yl else -1
    return _tie_break(last_a, last_b)


def version_from_filename(name: str) -> str:
    """Pull a version-looking token out of an asset file name ('' if none)."""
    stem = Path(str(name or "")).stem
    m = re.search(
        r"(?:^|[-_ ])(v?\d+(?:\.\d+)*[0-9A-Za-z]*(?:-(?:pre|beta|alpha|rc|ng|stable|test)[0-9A-Za-z]*)*)",
        stem,
    )
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# Config / catalog validation
# ---------------------------------------------------------------------------

def validate_config(config: Any) -> list[str]:
    """Validate auto_update.json. Raises ConfigError; returns non-fatal warnings."""
    warnings: list[str] = []
    if not isinstance(config, dict):
        raise ConfigError("auto_update.json must be a JSON object")
    version = config.get("version")
    if isinstance(version, bool) or version != CONFIG_VERSION:
        raise ConfigError(f"auto_update.json: 'version' must be {CONFIG_VERSION}")
    for key in config:
        if key not in ("version", "payloads"):
            warnings.append(f"WARNING auto_update.json: unknown top-level key {key!r} ignored")

    rules = config.get("payloads")
    if not isinstance(rules, dict):
        raise ConfigError("auto_update.json: 'payloads' must be an object mapping payload id -> rule")

    for pid, rule in rules.items():
        where = f"auto_update.json: {pid}"
        if not isinstance(pid, str) or not pid.strip():
            raise ConfigError("auto_update.json: payload ids must be non-empty strings")
        if not isinstance(rule, dict):
            raise ConfigError(f"{where}: rule must be an object")
        for key in rule:
            if key not in RULE_KEYS:
                warnings.append(f"WARNING {where}: unknown key {key!r} ignored")
        repo = rule.get("repo")
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
            raise ConfigError(f"{where}: 'repo' must look like 'owner/repo'")
        asset = rule.get("asset")
        asset_regex = rule.get("asset_regex")
        if asset is None and asset_regex is None:
            raise ConfigError(f"{where}: needs 'asset' (glob) and/or 'asset_regex'")
        if asset is not None:
            patterns = [asset] if isinstance(asset, str) else asset
            if (
                not isinstance(patterns, list)
                or not patterns
                or not all(isinstance(p, str) and p for p in patterns)
            ):
                raise ConfigError(f"{where}: 'asset' must be a non-empty glob string or list of globs")
        if asset_regex is not None:
            if not isinstance(asset_regex, str) or not asset_regex:
                raise ConfigError(f"{where}: 'asset_regex' must be a non-empty regex string")
            try:
                re.compile(asset_regex)
            except re.error as exc:
                raise ConfigError(f"{where}: invalid 'asset_regex': {exc}") from None
        exclude = rule.get("exclude")
        if exclude is not None:
            excludes = [exclude] if isinstance(exclude, str) else exclude
            if not isinstance(excludes, list) or not all(isinstance(p, str) and p for p in excludes):
                raise ConfigError(f"{where}: 'exclude' must be a glob string or list of globs")
        tag = rule.get("tag")
        if tag is not None and (not isinstance(tag, str) or not tag.strip()):
            raise ConfigError(f"{where}: 'tag' must be a non-empty string")
        version_from = rule.get("version_from", "tag")
        if version_from not in ("tag", "asset"):
            raise ConfigError(f"{where}: 'version_from' must be 'tag' or 'asset'")
        for flag in ("allow_prerelease", "enabled"):
            if flag in rule and not isinstance(rule[flag], bool):
                raise ConfigError(f"{where}: '{flag}' must be true or false")
        note = rule.get("note")
        if note is not None and not isinstance(note, str):
            raise ConfigError(f"{where}: 'note' must be a string")
    return warnings


def validate_catalog(data: Any) -> set[str]:
    """Validate the minimal catalog shape. Raises CatalogError; returns the id set."""
    if not isinstance(data, dict) or not isinstance(data.get("payloads"), list):
        raise CatalogError("payloads_extra.json must be an object with a 'payloads' array")
    seen: set[str] = set()
    for index, entry in enumerate(data["payloads"]):
        if not isinstance(entry, dict):
            raise CatalogError(f"payloads_extra.json: payloads[{index}] must be an object")
        pid = entry.get("id")
        if not isinstance(pid, str) or not pid.strip():
            raise CatalogError(f"payloads_extra.json: payloads[{index}] has no 'id'")
        if pid in seen:
            raise CatalogError(f"payloads_extra.json: duplicate payload id {pid!r}")
        seen.add(pid)
    return seen


# ---------------------------------------------------------------------------
# Asset matching / selection
# ---------------------------------------------------------------------------

def _glob_match(pattern: str, name: str) -> bool:
    return fnmatch.fnmatchcase(name.lower(), str(pattern).lower())


def asset_matches(rule: dict, name: str) -> bool:
    """True when the asset name satisfies the rule's asset / asset_regex / exclude filters."""
    if not isinstance(name, str) or not name:
        return False
    excludes = rule.get("exclude")
    if excludes is not None:
        if isinstance(excludes, str):
            excludes = [excludes]
        if any(_glob_match(pattern, name) for pattern in excludes):
            return False

    patterns = rule.get("asset")
    regex = rule.get("asset_regex")
    if patterns is None and regex is None:
        return False
    if patterns is not None:
        if isinstance(patterns, str):
            patterns = [patterns]
        if not any(_glob_match(pattern, name) for pattern in patterns):
            return False
    if regex is not None:
        if re.fullmatch(str(regex), name, re.IGNORECASE) is None:
            return False
    return True


def _sorted_assets(assets: Iterable[dict]) -> list[dict]:
    return sorted(assets, key=lambda a: (str(a.get("name", "")).lower(), str(a.get("name", ""))))


def _prefer_current(assets: list[dict], current_filename: str) -> dict:
    """Prefer the asset whose name equals the current catalog filename, else first sorted."""
    if current_filename:
        for asset in assets:
            if asset.get("name") == current_filename:
                return asset
    return _sorted_assets(assets)[0]


def select_asset(rule: dict, assets: Any, current_filename: str = "") -> dict | None:
    """Choose one release asset deterministically (None when nothing matches).

    * Normal rules (version from release tag): prefer the asset whose name equals
      the current catalog filename, otherwise the first matching asset sorted
      case-insensitively by name.
    * ``version_from: "asset"`` rules (rolling mirrors): prefer the matching
      asset whose file name carries the highest version (``version_from_filename``),
      then fall back to the current filename / sorted order.
    """
    candidates: list[dict] = []
    for asset in assets or []:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(url, str) or not url:
            continue
        if asset_matches(rule, name):
            candidates.append(asset)
    if not candidates:
        return None

    if rule.get("version_from", "tag") == "asset":
        best_version = ""
        for asset in candidates:
            version = version_from_filename(asset["name"])
            if compare_versions(version, best_version) > 0:
                best_version = version
        if best_version:
            candidates = [
                asset
                for asset in candidates
                if compare_versions(version_from_filename(asset["name"]), best_version) == 0
            ]
    return _prefer_current(candidates, current_filename)


# ---------------------------------------------------------------------------
# Release selection
# ---------------------------------------------------------------------------

def parse_release_datetime(release: dict) -> datetime | None:
    """Return the release's publication time (UTC), falling back to created_at."""
    for key in ("published_at", "created_at"):
        value = release.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def select_release(rule: dict, releases: Any) -> dict | None:
    """Pick the release to check for a payload rule.

    * ``tag`` rules: the non-draft release with that tag (exact, then
      case-insensitive), regardless of its prerelease flag.
    * Otherwise: the most recently published non-draft release, ignoring
      prereleases unless ``allow_prerelease`` is true. Ties keep API order
      (GitHub lists the most recently created release first).
    """
    if not isinstance(releases, list):
        return None
    published = [
        release
        for release in releases
        if isinstance(release, dict) and not release.get("draft")
    ]
    wanted_tag = rule.get("tag")
    if wanted_tag:
        for release in published:
            if str(release.get("tag_name") or "") == wanted_tag:
                return release
        for release in published:
            if str(release.get("tag_name") or "").lower() == wanted_tag.lower():
                return release
        return None

    allow_prerelease = bool(rule.get("allow_prerelease", False))
    candidates = [
        release for release in published if allow_prerelease or not release.get("prerelease")
    ]
    best: dict | None = None
    best_dt: datetime | None = None
    for release in candidates:
        dt = parse_release_datetime(release)
        if best is None:
            best, best_dt = release, dt
        elif dt is not None and (best_dt is None or dt > best_dt):
            best, best_dt = release, dt
    return best


def release_date(release: dict, today: str) -> str:
    """Release published date as YYYY-MM-DD, falling back to ``today``."""
    value = release.get("published_at") if isinstance(release, dict) else None
    if isinstance(value, str):
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", value.strip())
        if match:
            try:
                date.fromisoformat(match.group(1))
                return match.group(1)
            except ValueError:
                pass
    return today


def upstream_version(rule: dict, release: dict, asset: dict) -> str:
    if rule.get("version_from", "tag") == "asset":
        return version_from_filename(str(asset.get("name") or ""))
    return str(release.get("tag_name") or "").strip()


# ---------------------------------------------------------------------------
# Entry update
# ---------------------------------------------------------------------------

def apply_update(entry: dict, updates: dict[str, str]) -> dict[str, tuple[Any, Any]]:
    """Write only the five auto-managed fields into ``entry``.

    Existing keys keep their position in the dict (field order preserved);
    every other field is left untouched. Returns {field: (old, new)} for the
    fields that actually changed.
    """
    missing = [key for key in UPDATABLE_FIELDS if key not in updates]
    if missing:
        raise ValueError(f"apply_update: missing fields {missing}")
    filename = updates["filename"]
    url = updates["url"]
    version = updates["version"]
    last_update = updates["last_update"]
    checksum = updates["checksum"]
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("apply_update: filename must be non-empty")
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise ValueError("apply_update: url must be an https:// URL")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("apply_update: version must be non-empty")
    if not isinstance(last_update, str) or not DATE_RE.fullmatch(last_update):
        raise ValueError("apply_update: last_update must be YYYY-MM-DD")
    if not isinstance(checksum, str) or not SHA256_RE.fullmatch(checksum):
        raise ValueError("apply_update: checksum must be 64 lowercase hex chars")

    changed: dict[str, tuple[Any, Any]] = {}
    for key in UPDATABLE_FIELDS:
        new_value = updates[key]
        if entry.get(key) != new_value:
            old_value = entry.get(key)
            entry[key] = new_value
            changed[key] = (old_value, new_value)
    return changed


# ---------------------------------------------------------------------------
# Sync orchestration
# ---------------------------------------------------------------------------

@dataclass
class PayloadResult:
    payload_id: str
    status: str  # updated | would-update | up-to-date | upstream-older | no-release | no-asset | no-version | disabled | error
    old_version: str = ""
    new_version: str = ""
    detail: str = ""


def sync_catalog(
    data: dict,
    config: dict,
    *,
    fetch_releases: Callable[[str], list[dict]],
    download_asset: Callable[[dict], tuple[str, int]],
    today: str,
    dry_run: bool = False,
    only: Iterable[str] | None = None,
    log: Callable[[str], None] = default_log,
) -> list[PayloadResult]:
    """Check every configured payload and update entries in ``data`` in place."""
    results: list[PayloadResult] = []
    selected_ids = set(only) if only else None
    rules: dict[str, dict] = config["payloads"]

    catalog_ids: list[str] = []
    for entry in data["payloads"]:
        pid = str(entry["id"])
        catalog_ids.append(pid)
        if selected_ids is not None and pid not in selected_ids:
            continue
        rule = rules.get(pid)
        if rule is None:
            continue
        if not rule.get("enabled", True):
            log(f"[DISABLED] {pid}: auto-update disabled in auto_update.json")
            results.append(PayloadResult(pid, "disabled"))
            continue

        repo = rule["repo"]
        try:
            releases = fetch_releases(repo)
        except Exception as exc:  # noqa: BLE001 - one broken upstream must not block others
            log(f"[ERROR] {pid}: could not fetch releases for {repo}: {exc}")
            results.append(PayloadResult(pid, "error", detail=str(exc)))
            continue

        release = select_release(rule, releases)
        if release is None:
            wanted = f"release with tag {rule['tag']!r}" if rule.get("tag") else "matching release"
            log(f"[WARN] {pid}: no {wanted} found in {repo} ({len(releases) if isinstance(releases, list) else 0} releases); entry left untouched")
            results.append(PayloadResult(pid, "no-release"))
            continue

        tag = str(release.get("tag_name") or "").strip()
        current_filename = str(entry.get("filename") or "")
        assets = release.get("assets") or []
        asset = select_asset(rule, assets, current_filename)
        if asset is None:
            log(
                f"[WARN] {pid}: no asset matches the rule in {repo}@{tag or '?'} "
                f"({len(assets) if isinstance(assets, list) else 0} assets); entry left untouched"
            )
            results.append(PayloadResult(pid, "no-asset"))
            continue

        new_version = upstream_version(rule, release, asset)
        old_version = str(entry.get("version") or "")
        if not new_version:
            log(f"[WARN] {pid}: could not determine upstream version from {repo}@{tag or '?'} / {asset['name']}; entry left untouched")
            results.append(PayloadResult(pid, "no-version", old_version, detail=asset["name"]))
            continue

        cmp = compare_versions(new_version, old_version)
        if cmp == 0:
            log(f"[OK] {pid}: up to date at {old_version or new_version}")
            results.append(PayloadResult(pid, "up-to-date", old_version, new_version))
            continue
        if cmp < 0:
            log(f"[SKIP] {pid}: upstream {new_version} is older than catalog {old_version or '?'}; entry left untouched")
            results.append(PayloadResult(pid, "upstream-older", old_version, new_version))
            continue

        asset_name = str(asset["name"])
        if dry_run:
            log(f"[UPDATE] {pid}: {old_version or '?'} -> {new_version} (dry run; asset {asset_name}; nothing downloaded)")
            results.append(PayloadResult(pid, "would-update", old_version, new_version, asset_name))
            continue

        try:
            checksum, size = download_asset(asset)
        except Exception as exc:  # noqa: BLE001
            log(f"[ERROR] {pid}: download failed for {asset_name}: {exc}")
            results.append(PayloadResult(pid, "error", old_version, new_version, str(exc)))
            continue

        if not isinstance(size, int) or isinstance(size, bool) or size <= MIN_ASSET_BYTES:
            log(f"[ERROR] {pid}: downloaded {asset_name} is too small ({size!r} bytes; need > {MIN_ASSET_BYTES}); entry left untouched")
            results.append(PayloadResult(pid, "error", old_version, new_version, f"asset too small: {size!r}"))
            continue
        api_size = asset.get("size")
        if isinstance(api_size, int) and not isinstance(api_size, bool) and api_size > 0 and api_size != size:
            log(f"[ERROR] {pid}: size mismatch for {asset_name} (API says {api_size} bytes, download was {size} bytes); entry left untouched")
            results.append(PayloadResult(pid, "error", old_version, new_version, "size mismatch"))
            continue
        if not isinstance(checksum, str) or not SHA256_RE.fullmatch(checksum):
            log(f"[ERROR] {pid}: invalid sha256 for {asset_name}: {checksum!r}; entry left untouched")
            results.append(PayloadResult(pid, "error", old_version, new_version, "invalid sha256"))
            continue

        try:
            apply_update(
                entry,
                {
                    "filename": asset_name,
                    "url": str(asset["browser_download_url"]),
                    "version": new_version,
                    "last_update": release_date(release, today),
                    "checksum": checksum,
                },
            )
        except ValueError as exc:
            log(f"[ERROR] {pid}: refusing to update entry: {exc}")
            results.append(PayloadResult(pid, "error", old_version, new_version, str(exc)))
            continue

        log(f"[UPDATE] {pid}: {old_version or '?'} -> {new_version} | {asset_name} | {size} bytes | sha256 {checksum}")
        results.append(PayloadResult(pid, "updated", old_version, new_version, f"{asset_name} ({size} bytes)"))

    for pid in rules:
        if pid in catalog_ids:
            continue
        if selected_ids is not None and pid not in selected_ids:
            continue
        log(f"[WARN] auto_update.json: {pid!r} is configured but not present in payloads_extra.json (ignored)")

    return results


def format_summary(results: list[PayloadResult], *, untracked: int, dry_run: bool) -> str:
    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    order = (
        "updated",
        "would-update",
        "up-to-date",
        "upstream-older",
        "no-release",
        "no-asset",
        "no-version",
        "disabled",
        "error",
    )
    parts = [f"{status}={counts.get(status, 0)}" for status in order]
    parts.append(f"untracked={untracked}")
    prefix = "Dry-run summary" if dry_run else "Summary"
    return f"{prefix}: " + " ".join(parts)


def serialize_catalog(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------------------
# GitHub HTTP client (stdlib urllib)
# ---------------------------------------------------------------------------

class GitHubClient:
    """Minimal GitHub releases API + asset download client."""

    def __init__(self, token: str = "", timeout: float = DEFAULT_TIMEOUT, user_agent: str = USER_AGENT):
        self._token = (token or "").strip()
        self.timeout = timeout
        self.user_agent = user_agent

    def _api_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": self.user_agent,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def fetch_releases(self, repo: str) -> list[dict]:
        url = f"{GITHUB_API_ROOT}/repos/{repo}/releases?per_page={RELEASES_PER_PAGE}"
        request = Request(url, headers=self._api_headers(), method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001 - best-effort error body
                pass
            hint = ""
            headers = getattr(exc, "headers", None)
            if exc.code in (403, 429) and headers is not None:
                remaining = headers.get("x-ratelimit-remaining")
                reset = headers.get("x-ratelimit-reset")
                if remaining == "0":
                    hint = f" (rate limited; reset at {reset})"
                elif headers.get("retry-after"):
                    hint = f" (retry-after {headers.get('retry-after')}s)"
            raise RuntimeError(f"GitHub API HTTP {exc.code} for {repo}{hint}: {detail}".strip()) from None
        except OSError as exc:
            reason = getattr(exc, "reason", exc)
            raise RuntimeError(f"network error for {repo}: {reason}") from None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"invalid JSON from GitHub API for {repo}: {exc}") from None
        if not isinstance(payload, list):
            message = payload.get("message") if isinstance(payload, dict) else None
            raise RuntimeError(f"unexpected releases response for {repo}: {message or type(payload).__name__}")
        return payload

    def download_asset(self, asset: dict) -> tuple[str, int]:
        url = asset.get("browser_download_url")
        if not isinstance(url, str) or not url.lower().startswith("https://"):
            raise RuntimeError(f"refusing non-https asset URL: {url!r}")
        # No Authorization header here: release assets are public downloads and
        # the token must never be sent to the storage host behind the redirect.
        request = Request(
            url,
            headers={"Accept": "*/*", "User-Agent": self.user_agent},
            method="GET",
        )
        digest = hashlib.sha256()
        total = 0
        try:
            with urlopen(request, timeout=self.timeout) as response:
                while True:
                    chunk = response.read(DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    digest.update(chunk)
                    total += len(chunk)
        except HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} downloading {url}") from None
        except OSError as exc:
            reason = getattr(exc, "reason", exc)
            raise RuntimeError(f"download failed for {url}: {reason}") from None
        return digest.hexdigest(), total


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_today(value: str) -> str:
    if not DATE_RE.fullmatch(value):
        raise ValueError("--today must be YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto_update.py",
        description="Update payloads_extra.json from upstream GitHub releases using PS5 Payload Manager version rules.",
    )
    parser.add_argument(
        "--check",
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="report what would change without downloading assets or writing payloads_extra.json",
    )
    parser.add_argument(
        "--only",
        action="append",
        metavar="ID",
        help="only process this payload id (repeatable)",
    )
    parser.add_argument(
        "--today",
        metavar="YYYY-MM-DD",
        help="date used as the last_update fallback (default: today UTC)",
    )
    parser.add_argument(
        "--token",
        default="",
        help="GitHub token for API requests (default: $GITHUB_TOKEN or $GH_TOKEN)",
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="path to auto_update.json")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG_PATH), help="path to payloads_extra.json")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds (default: 60)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_path = Path(args.config)
    catalog_path = Path(args.catalog)

    try:
        today = _parse_today(args.today) if args.today else datetime.now(timezone.utc).date().isoformat()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"ERROR: cannot read config {config_path}: {exc}", file=sys.stderr)
        return 2
    try:
        warnings = validate_config(config)
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for warning in warnings:
        print(warning, flush=True)

    try:
        catalog_text = catalog_path.read_text(encoding="utf-8")
        data = json.loads(catalog_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"ERROR: cannot read catalog {catalog_path}: {exc}", file=sys.stderr)
        return 2
    try:
        catalog_ids = validate_catalog(data)
    except CatalogError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    only = args.only or None
    if only:
        unknown = [pid for pid in only if pid not in catalog_ids]
        if unknown:
            print(
                f"ERROR: --only refers to unknown payload id(s): {', '.join(unknown)} "
                f"(not in {catalog_path.name})",
                file=sys.stderr,
            )
            return 2
        for pid in only:
            if pid not in config["payloads"]:
                print(f"WARNING: --only {pid}: not configured in {config_path.name}; nothing to do for it", flush=True)

    token = args.token or os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GH_TOKEN", "")
    client = GitHubClient(token=token, timeout=args.timeout)

    def log(message: str) -> None:
        print(message, flush=True)

    results = sync_catalog(
        data,
        config,
        fetch_releases=client.fetch_releases,
        download_asset=client.download_asset,
        today=today,
        dry_run=args.dry_run,
        only=only,
        log=log,
    )
    only_set = set(only) if only else None
    untracked = sum(
        1
        for entry in data["payloads"]
        if str(entry["id"]) not in config["payloads"]
        and (only_set is None or str(entry["id"]) in only_set)
    )
    print(format_summary(results, untracked=untracked, dry_run=args.dry_run), flush=True)

    updated = [result for result in results if result.status == "updated"]
    if args.dry_run:
        if any(result.status == "would-update" for result in results):
            print("Dry run: no files were modified and no assets were downloaded.", flush=True)
        else:
            print("Dry run: nothing to update.", flush=True)
        return 0

    if not updated:
        print("No catalog changes; payloads_extra.json was not rewritten.", flush=True)
        return 0

    output = serialize_catalog(data)
    try:
        if output == catalog_text:
            print("Catalog content is unchanged; payloads_extra.json was not rewritten.", flush=True)
            return 0
        with open(catalog_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(output)
    except OSError as exc:
        print(f"ERROR: cannot write {catalog_path}: {exc}", file=sys.stderr)
        return 2

    print(
        f"Wrote {catalog_path.name}: {len(updated)} entr{'y' if len(updated) == 1 else 'ies'} updated "
        f"({', '.join(result.payload_id for result in updated)}).",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
