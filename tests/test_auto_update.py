"""Unit tests for tools/auto_update.py (stdlib unittest only)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import auto_update  # noqa: E402

GOOD_SHA = "a" * 64
GOOD_SHA_2 = "b" * 64


def make_entry(pid: str = "demo", **overrides) -> dict:
    entry = {
        "id": pid,
        "name": "Demo Payload",
        "filename": "demo-v1.0.elf",
        "url": "https://github.com/acme/demo/releases/download/v1.0/demo-v1.0.elf",
        "checksum": "0" * 64,
        "version": "v1.0",
        "last_update": "2026-01-01",
        "category": "Utilities & Tools",
        "source": "https://github.com/acme/demo/releases",
        "description": "Demo payload \u2014 one line",
        "note_en": "English note",
        "note_fa": "\u062a\u0648\u0636\u06cc\u062d \u0641\u0627\u0631\u0633\u06cc",
        "icon": "data:image/png;base64,AAAA",
        "popularity": 123,
        "tags": ["gta-vi"],
    }
    entry.update(overrides)
    return entry


def make_asset(name: str, repo: str = "acme/demo", tag: str = "v2.0", size: int = 4096, url: str | None = None) -> dict:
    return {
        "name": name,
        "size": size,
        "browser_download_url": url or f"https://github.com/{repo}/releases/download/{tag}/{name}",
    }


def make_release(
    tag: str,
    assets: list[dict] | None = None,
    *,
    published_at: str | None = "2026-12-31T10:00:00Z",
    created_at: str | None = None,
    prerelease: bool = False,
    draft: bool = False,
) -> dict:
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": published_at,
        "created_at": created_at or published_at,
        "assets": assets or [],
    }


def make_catalog(*entries: dict) -> dict:
    return {"name": "Payload Bank extras", "payloads": list(entries)}


def make_config(rules: dict) -> dict:
    return {"version": 1, "payloads": rules}


class FakeAPI:
    """Injectable fake for the sync_catalog fetch/download callbacks."""

    def __init__(self, releases: dict[str, list[dict]], downloads: dict[str, tuple[str, int]] | None = None):
        self.releases = releases
        self.downloads = downloads or {}
        self.fetched: list[str] = []
        self.downloaded: list[str] = []

    def fetch_releases(self, repo: str) -> list[dict]:
        self.fetched.append(repo)
        value = self.releases[repo]
        if isinstance(value, Exception):
            raise value
        return value

    def download_asset(self, asset: dict) -> tuple[str, int]:
        name = asset["name"]
        self.downloaded.append(name)
        value = self.downloads.get(name, (GOOD_SHA, 4096))
        if isinstance(value, Exception):
            raise value
        return value


def silent(_message: str) -> None:
    pass


# ---------------------------------------------------------------------------
# Version rules
# ---------------------------------------------------------------------------


class VersionRulesTests(unittest.TestCase):
    def test_tokenize_version(self):
        self.assertEqual(auto_update.tokenize_version("v1.4"), ["1", "4"])
        self.assertEqual(auto_update.tokenize_version("V0.29"), ["0", "29"])
        self.assertEqual(auto_update.tokenize_version("1.2-dr-test2"), ["1", "2", "dr", "test", "2"])
        self.assertEqual(auto_update.tokenize_version("v1.06-p2k.4"), ["1", "06", "p", "2", "k", "4"])
        self.assertEqual(auto_update.tokenize_version("v0.4b"), ["0", "4", "b"])
        self.assertEqual(auto_update.tokenize_version(" 1.00 "), ["1", "00"])
        self.assertEqual(auto_update.tokenize_version(""), [])
        self.assertEqual(auto_update.tokenize_version(None), [])

    def test_compare_versions_numeric_and_prefix(self):
        cmp = auto_update.compare_versions
        self.assertEqual(cmp("v1.4", "v1.4"), 0)
        self.assertEqual(cmp("V1.0.4", "v1.0.4"), 0)  # prefix case-insensitive
        self.assertEqual(cmp("1.00", "v1.00"), 0)  # v prefix optional
        self.assertEqual(cmp("v1.10", "v1.9"), 1)  # numeric, not lexical
        self.assertEqual(cmp("v1.9", "v1.10"), -1)
        self.assertEqual(cmp("v0.29", "v0.26"), 1)
        self.assertEqual(cmp("v0.26", "v0.29"), -1)
        self.assertEqual(cmp("v1.06-p2k.4", "v1.06-p2k.3"), 1)
        self.assertEqual(cmp("v2.0", "v1.9.5"), 1)
        self.assertEqual(cmp("v0.4b", "v0.3"), 1)

    def test_compare_versions_prerelease_rules(self):
        cmp = auto_update.compare_versions
        self.assertEqual(cmp("v1.0.0", "v1.0.0-beta.1"), 1)  # release > prerelease suffix
        self.assertEqual(cmp("v1.0.0-beta.1", "v1.0.0"), -1)
        self.assertEqual(cmp("v1.0.0-beta.2", "v1.0.0-beta.1"), 1)
        self.assertEqual(cmp("1.2-dr-test2", "1.2-dr-test1"), 1)
        self.assertEqual(cmp("1.2-dr-test1", "1.2-dr-test2"), -1)
        self.assertEqual(cmp("1.2-dr-test2", "1.1-dr"), 1)
        # A trailing letter token is a pre-release suffix, so 0.4b < 0.4 (Payload Manager rule).
        self.assertEqual(cmp("v0.4b", "v0.4"), -1)
        self.assertEqual(cmp("v1.0.0-rc1", "v1.0.0-rc2"), -1)

    def test_compare_versions_empty_and_tie_break(self):
        cmp = auto_update.compare_versions
        self.assertEqual(cmp("", ""), 0)
        self.assertEqual(cmp("", "v1.0"), -1)
        self.assertEqual(cmp("v1.0", ""), 1)
        self.assertEqual(cmp("v1.0", "v1.0", "2026-12-30", "2026-12-31"), -1)
        self.assertEqual(cmp("v1.0", "v1.0", "2026-12-31", "2026-12-31"), 0)
        self.assertEqual(cmp("---", "v1.0"), -1)  # no tokens at all

    def test_version_from_filename(self):
        vff = auto_update.version_from_filename
        self.assertEqual(vff("LeonidaLoader_v0.7.1.elf"), "v0.7.1")
        self.assertEqual(vff("syslang-en-US-v0.4b.elf"), "v0.4b")
        self.assertEqual(vff("loopayeh-webkit-autoloader_v1.00.elf"), "v1.00")
        self.assertEqual(vff("ps5-account-tools-v1.4.elf"), "v1.4")
        self.assertEqual(vff("TITAN-CORE-v1.0.elf"), "v1.0")
        self.assertEqual(vff("ViceTuner_v2.4.4.elf"), "v2.4.4")
        self.assertEqual(vff("kstuff.elf"), "")
        self.assertEqual(vff("GTA6-Save-to-Anything.exe"), "")


# ---------------------------------------------------------------------------
# Asset matching / selection
# ---------------------------------------------------------------------------


class AssetRuleTests(unittest.TestCase):
    def test_glob_is_case_insensitive(self):
        rule = {"asset": "*.ELF"}
        self.assertTrue(auto_update.asset_matches(rule, "Foo.elf"))
        self.assertTrue(auto_update.asset_matches(rule, "FOO.ELF"))
        self.assertFalse(auto_update.asset_matches(rule, "Foo.zip"))

    def test_glob_list_and_exclude(self):
        rule = {"asset": ["ps5-fg-ng-*.elf", "*.zip"], "exclude": ["*-lsfg4.elf"]}
        self.assertTrue(auto_update.asset_matches(rule, "ps5-fg-ng-1.0.0.elf"))
        self.assertFalse(auto_update.asset_matches(rule, "ps5-fg-ng-1.0.0-lsfg4.elf"))
        self.assertTrue(auto_update.asset_matches(rule, "Something.ZIP"))
        self.assertFalse(auto_update.asset_matches(rule, "other.elf"))

    def test_asset_regex_fullmatch_and_combination(self):
        regex_rule = {"asset_regex": r"ps5-fg-ng-\d+(?:\.\d+)*\.elf"}
        self.assertTrue(auto_update.asset_matches(regex_rule, "ps5-fg-ng-1.0.0.elf"))
        self.assertFalse(auto_update.asset_matches(regex_rule, "ps5-fg-ng-1.0.0-lsfg4.elf"))
        self.assertFalse(auto_update.asset_matches(regex_rule, "xps5-fg-ng-1.0.0.elf"))  # fullmatch
        combined = {"asset": "ps5-*.elf", "asset_regex": r"ps5-fg-ng-\d+(?:\.\d+)*\.elf"}
        self.assertTrue(auto_update.asset_matches(combined, "ps5-fg-ng-1.0.0.elf"))
        self.assertFalse(auto_update.asset_matches(combined, "ps5-other.elf"))

    def test_rule_without_selector_never_matches(self):
        self.assertFalse(auto_update.asset_matches({}, "anything.elf"))
        self.assertFalse(auto_update.asset_matches({"asset": "*.elf"}, ""))

    def test_select_asset_prefers_current_filename(self):
        assets = [
            make_asset("alpha.elf"),
            make_asset("ps5-control-hub-v026.elf"),
            make_asset("zeta.elf"),
        ]
        rule = {"asset": "*.elf"}
        chosen = auto_update.select_asset(rule, assets, "ps5-control-hub-v026.elf")
        self.assertEqual(chosen["name"], "ps5-control-hub-v026.elf")

    def test_select_asset_sorted_first_when_no_current_match(self):
        assets = [make_asset("Zeta.elf"), make_asset("beta.elf"), make_asset("Alpha.elf")]
        rule = {"asset": "*.elf"}
        chosen = auto_update.select_asset(rule, assets, "missing.elf")
        self.assertEqual(chosen["name"], "Alpha.elf")

    def test_select_asset_excludes_and_skips_incomplete_assets(self):
        assets = [
            {"name": "ps5-fg-ng-1.0.0.elf"},  # no browser_download_url -> unusable
            make_asset("ps5-fg-ng-1.0.0-lsfg4.elf"),
            make_asset("ps5-fg-ng-1.0.0.elf"),
        ]
        rule = {"asset": "ps5-fg-ng-*.elf", "exclude": ["*-lsfg4.elf"]}
        chosen = auto_update.select_asset(rule, assets)
        self.assertEqual(chosen["name"], "ps5-fg-ng-1.0.0.elf")
        self.assertEqual(chosen["browser_download_url"], "https://github.com/acme/demo/releases/download/v2.0/ps5-fg-ng-1.0.0.elf")

    def test_select_asset_none_when_nothing_matches(self):
        rule = {"asset": "*.elf"}
        self.assertIsNone(auto_update.select_asset(rule, [make_asset("only.zip")], "old.elf"))
        self.assertIsNone(auto_update.select_asset(rule, [], ""))
        self.assertIsNone(auto_update.select_asset(rule, None, ""))

    def test_select_asset_version_from_asset_prefers_highest_version(self):
        rule = {"asset": "LeonidaLoader_*.elf", "version_from": "asset"}
        assets = [
            make_asset("LeonidaLoader_v0.7.1.elf", repo="mirror/repo", tag="payloads-mirror"),
            make_asset("LeonidaLoader_v0.8.0.elf", repo="mirror/repo", tag="payloads-mirror"),
            make_asset("LeonidaLoader_v0.7.9.elf", repo="mirror/repo", tag="payloads-mirror"),
        ]
        chosen = auto_update.select_asset(rule, assets, "LeonidaLoader_v0.7.1.elf")
        self.assertEqual(chosen["name"], "LeonidaLoader_v0.8.0.elf")

    def test_select_asset_version_from_asset_prefers_versioned_over_unversioned(self):
        rule = {"asset": "LeonidaLoader_*.elf", "version_from": "asset"}
        assets = [
            make_asset("LeonidaLoader_experimental.elf", repo="mirror/repo", tag="payloads-mirror"),
            make_asset("LeonidaLoader_v0.7.1.elf", repo="mirror/repo", tag="payloads-mirror"),
        ]
        chosen = auto_update.select_asset(rule, assets)
        self.assertEqual(chosen["name"], "LeonidaLoader_v0.7.1.elf")


# ---------------------------------------------------------------------------
# Release selection
# ---------------------------------------------------------------------------


class ReleaseSelectionTests(unittest.TestCase):
    def test_skips_drafts(self):
        releases = [
            make_release("v2.0", draft=True),
            make_release("v1.5", published_at="2026-12-01T00:00:00Z"),
        ]
        chosen = auto_update.select_release({"asset": "*.elf"}, releases)
        self.assertEqual(chosen["tag_name"], "v1.5")

    def test_skips_prereleases_unless_allowed(self):
        releases = [
            make_release("v2.0-beta", prerelease=True, published_at="2026-12-20T00:00:00Z"),
            make_release("v1.5", published_at="2026-12-01T00:00:00Z"),
        ]
        self.assertEqual(auto_update.select_release({"asset": "*.elf"}, releases)["tag_name"], "v1.5")
        chosen = auto_update.select_release({"asset": "*.elf", "allow_prerelease": True}, releases)
        self.assertEqual(chosen["tag_name"], "v2.0-beta")

    def test_newest_published_wins_even_when_listed_last(self):
        # Mirrors the 0x-402/GTA-VI-PS5-Arabic-Patch case: V1.0.4 is newest by
        # published_at but listed last because its created_at is older.
        releases = [
            make_release("v1.0.3", published_at="2026-12-06T00:00:00Z", created_at="2026-11-30T18:18:23Z"),
            make_release("v1.0.2", published_at="2026-12-04T00:00:00Z", created_at="2026-11-30T18:18:23Z"),
            make_release("V1.0.4", published_at="2026-12-12T15:03:45Z", created_at="2026-11-30T18:18:23Z"),
        ]
        chosen = auto_update.select_release({"asset": "*.elf"}, releases)
        self.assertEqual(chosen["tag_name"], "V1.0.4")

    def test_created_at_is_fallback_when_published_missing(self):
        releases = [
            make_release("v1.0", published_at="2026-01-01T00:00:00Z"),
            make_release("v1.1", published_at=None, created_at="2026-02-01T00:00:00Z"),
        ]
        chosen = auto_update.select_release({"asset": "*.elf"}, releases)
        self.assertEqual(chosen["tag_name"], "v1.1")

    def test_empty_or_all_prerelease_returns_none(self):
        self.assertIsNone(auto_update.select_release({"asset": "*.elf"}, []))
        self.assertIsNone(auto_update.select_release({"asset": "*.elf"}, None))
        releases = [make_release("v2.0", prerelease=True)]
        self.assertIsNone(auto_update.select_release({"asset": "*.elf"}, releases))

    def test_fixed_tag_override(self):
        releases = [
            make_release("v2.0", published_at="2026-12-20T00:00:00Z"),
            make_release("payloads-mirror", published_at="2026-12-12T00:00:00Z"),
        ]
        rule = {"asset": "LeonidaLoader_*.elf", "tag": "payloads-mirror", "version_from": "asset"}
        chosen = auto_update.select_release(rule, releases)
        self.assertEqual(chosen["tag_name"], "payloads-mirror")

    def test_fixed_tag_case_insensitive_fallback_and_missing(self):
        releases = [make_release("Payloads-Mirror", published_at="2026-12-12T00:00:00Z")]
        chosen = auto_update.select_release({"asset": "*.elf", "tag": "payloads-mirror"}, releases)
        self.assertEqual(chosen["tag_name"], "Payloads-Mirror")
        self.assertIsNone(auto_update.select_release({"asset": "*.elf", "tag": "nope"}, releases))

    def test_release_date_and_fallback(self):
        self.assertEqual(auto_update.release_date({"published_at": "2026-12-31T15:20:19Z"}, "2027-01-01"), "2026-12-31")
        self.assertEqual(auto_update.release_date({"published_at": "not-a-date"}, "2027-01-01"), "2027-01-01")
        self.assertEqual(auto_update.release_date({"published_at": None}, "2027-01-01"), "2027-01-01")
        self.assertEqual(auto_update.release_date({}, "2027-01-01"), "2027-01-01")
        self.assertEqual(auto_update.release_date({"published_at": "2026-02-30T00:00:00Z"}, "2027-01-01"), "2027-01-01")


# ---------------------------------------------------------------------------
# Entry update
# ---------------------------------------------------------------------------


class ApplyUpdateTests(unittest.TestCase):
    def test_updates_only_five_fields_and_preserves_order(self):
        entry = make_entry()
        original = copy.deepcopy(entry)
        key_order = list(entry.keys())

        changed = auto_update.apply_update(
            entry,
            {
                "filename": "demo-v2.0.elf",
                "url": "https://github.com/acme/demo/releases/download/v2.0/demo-v2.0.elf",
                "version": "v2.0",
                "last_update": "2026-12-31",
                "checksum": GOOD_SHA,
            },
        )

        self.assertEqual(list(entry.keys()), key_order)
        self.assertEqual(
            entry,
            {
                **original,
                "filename": "demo-v2.0.elf",
                "url": "https://github.com/acme/demo/releases/download/v2.0/demo-v2.0.elf",
                "version": "v2.0",
                "last_update": "2026-12-31",
                "checksum": GOOD_SHA,
            },
        )
        for untouched in ("id", "name", "category", "source", "description", "note_en", "note_fa", "icon", "popularity", "tags"):
            self.assertEqual(entry[untouched], original[untouched], untouched)
        self.assertEqual(set(changed), {"filename", "url", "version", "last_update", "checksum"})

    def test_no_change_returns_empty(self):
        entry = make_entry()
        changed = auto_update.apply_update(
            entry,
            {
                "filename": entry["filename"],
                "url": entry["url"],
                "version": entry["version"],
                "last_update": entry["last_update"],
                "checksum": entry["checksum"],
            },
        )
        self.assertEqual(changed, {})

    def test_rejects_invalid_values_without_touching_entry(self):
        entry = make_entry()
        original = copy.deepcopy(entry)
        good = {
            "filename": "demo-v2.0.elf",
            "url": "https://github.com/acme/demo/releases/download/v2.0/demo-v2.0.elf",
            "version": "v2.0",
            "last_update": "2026-12-31",
            "checksum": GOOD_SHA,
        }
        bad_variants = [
            {"checksum": "xyz"},
            {"checksum": GOOD_SHA.upper()},
            {"last_update": "31-12-2026"},
            {"url": "http://example.com/demo.elf"},
            {"filename": ""},
            {"version": "  "},
        ]
        for variant in bad_variants:
            updates = {**good, **variant}
            with self.assertRaises(ValueError, msg=str(variant)):
                auto_update.apply_update(entry, updates)
            self.assertEqual(entry, original)


# ---------------------------------------------------------------------------
# Sync orchestration
# ---------------------------------------------------------------------------


class SyncCatalogTests(unittest.TestCase):
    def _rule(self, **extra) -> dict:
        return {"repo": "acme/demo", "asset": "demo-*.elf", **extra}

    def test_newer_release_updates_entry_and_keeps_everything_else(self):
        first = make_entry("demo")
        second = make_entry(
            "other",
            filename="other-v1.0.elf",
            url="https://github.com/acme/other/releases/download/v1.0/other-v1.0.elf",
        )
        data = make_catalog(first, second)
        first_before = copy.deepcopy(first)
        second_before = copy.deepcopy(second)
        config = make_config({"demo": self._rule()})
        api = FakeAPI(
            {
                "acme/demo": [
                    make_release(
                        "v2.0",
                        [make_asset("demo-v2.0.elf", tag="v2.0", size=4096), make_asset("demo-v2.0.zip", tag="v2.0")],
                        published_at="2026-12-31T15:20:19Z",
                    )
                ]
            },
            downloads={"demo-v2.0.elf": (GOOD_SHA, 4096)},
        )

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=silent,
        )

        self.assertEqual([r.status for r in results], ["updated"])
        self.assertEqual(api.downloaded, ["demo-v2.0.elf"])
        self.assertEqual(first["filename"], "demo-v2.0.elf")
        self.assertEqual(first["url"], "https://github.com/acme/demo/releases/download/v2.0/demo-v2.0.elf")
        self.assertEqual(first["version"], "v2.0")
        self.assertEqual(first["last_update"], "2026-12-31")
        self.assertEqual(first["checksum"], GOOD_SHA)
        self.assertEqual(list(first.keys()), list(first_before.keys()))
        for untouched in ("id", "name", "category", "source", "description", "note_en", "note_fa", "icon", "popularity", "tags"):
            self.assertEqual(first[untouched], first_before[untouched])
        # Untracked entry and overall order are untouched.
        self.assertEqual(data["payloads"][0]["id"], "demo")
        self.assertEqual(data["payloads"][1], second_before)

    def test_dry_run_never_downloads_or_changes_entry(self):
        entry = make_entry("demo")
        before = copy.deepcopy(entry)
        data = make_catalog(entry)
        config = make_config({"demo": self._rule()})
        api = FakeAPI({"acme/demo": [make_release("v2.0", [make_asset("demo-v2.0.elf")])]})
        logs: list[str] = []

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            dry_run=True,
            log=logs.append,
        )

        self.assertEqual([r.status for r in results], ["would-update"])
        self.assertEqual(api.downloaded, [])
        self.assertEqual(entry, before)
        self.assertTrue(any("dry run" in line and "v1.0 -> v2.0" in line for line in logs))

    def test_equal_and_older_upstream_are_skipped_without_download(self):
        equal = make_entry("equal", version="V1.0.4")
        older = make_entry("older", version="v2.0")
        data = make_catalog(equal, older)
        equal_before = copy.deepcopy(equal)
        older_before = copy.deepcopy(older)
        config = make_config({"equal": self._rule(), "older": self._rule()})
        api = FakeAPI(
            {
                "acme/demo": [
                    make_release("v0.0.1", [make_asset("demo-old.elf")]),
                    make_release("v1.0.3", [make_asset("demo-v1.0.3.elf")]),
                ]
            }
        )

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=silent,
        )

        # "equal" pins V1.0.4; newest upstream is v1.0.3 (older) -> skip.
        # "older" pins v2.0; newest upstream is v1.0.3 (older) -> skip.
        self.assertEqual([r.status for r in results], ["upstream-older", "upstream-older"])
        self.assertEqual(api.downloaded, [])
        self.assertEqual(equal, equal_before)
        self.assertEqual(older, older_before)

    def test_equal_version_with_different_checksum_or_prefix_is_not_downloaded(self):
        entry = make_entry("demo", version="v1.0.4", checksum="1" * 64)
        before = copy.deepcopy(entry)
        data = make_catalog(entry)
        config = make_config({"demo": self._rule()})
        api = FakeAPI(
            {
                "acme/demo": [
                    make_release("V1.0.4", [make_asset("demo-v1.0.4.elf", tag="V1.0.4")], published_at="2026-12-12T00:00:00Z")
                ]
            },
            downloads={"demo-v1.0.4.elf": (GOOD_SHA, 4096)},
        )

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=silent,
        )

        self.assertEqual([r.status for r in results], ["up-to-date"])
        self.assertEqual(api.downloaded, [])
        self.assertEqual(entry, before)

    def test_no_matching_asset_leaves_entry_untouched(self):
        entry = make_entry("demo")
        before = copy.deepcopy(entry)
        data = make_catalog(entry)
        config = make_config({"demo": self._rule()})
        api = FakeAPI(
            {"acme/demo": [make_release("v2.0", [make_asset("demo-v2.0.zip"), make_asset("README.txt")])]},
            downloads={"demo-v2.0.zip": (GOOD_SHA, 4096)},
        )
        logs: list[str] = []

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=logs.append,
        )

        self.assertEqual([r.status for r in results], ["no-asset"])
        self.assertEqual(api.downloaded, [])
        self.assertEqual(entry, before)
        self.assertTrue(any("no asset matches" in line for line in logs))

    def test_no_release_leaves_entry_untouched(self):
        entry = make_entry("demo")
        before = copy.deepcopy(entry)
        data = make_catalog(entry)
        config = make_config({"demo": self._rule()})
        for releases in ([], [make_release("v2.0", [make_asset("demo-v2.0.elf")], draft=True)], [make_release("v2.0", [make_asset("demo-v2.0.elf")], prerelease=True)]):
            api = FakeAPI({"acme/demo": releases})
            results = auto_update.sync_catalog(
                data,
                config,
                fetch_releases=api.fetch_releases,
                download_asset=api.download_asset,
                today="2027-01-01",
                log=silent,
            )
            self.assertEqual([r.status for r in results], ["no-release"])
            self.assertEqual(entry, before)

    def test_prerelease_allowed_rule_updates(self):
        entry = make_entry("demo", version="v1.0")
        data = make_catalog(entry)
        config = make_config({"demo": self._rule(allow_prerelease=True)})
        api = FakeAPI(
            {"acme/demo": [make_release("v2.0-test1", [make_asset("demo-v2.0-test1.elf", size=2048)], prerelease=True)]},
            downloads={"demo-v2.0-test1.elf": (GOOD_SHA, 2048)},
        )
        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=silent,
        )
        self.assertEqual([r.status for r in results], ["updated"])
        self.assertEqual(entry["version"], "v2.0-test1")

    def test_individual_failures_are_logged_and_skipped(self):
        failing_fetch = make_entry("fetch-fail")
        ok = make_entry("ok", filename="demo-v1.0.elf")
        failing_download = make_entry("download-fail")
        data = make_catalog(failing_fetch, ok, failing_download)
        failing_fetch_before = copy.deepcopy(failing_fetch)
        failing_download_before = copy.deepcopy(failing_download)
        config = make_config(
            {
                "fetch-fail": {"repo": "acme/down", "asset": "*.elf"},
                "ok": {"repo": "acme/ok", "asset": "*.elf"},
                "download-fail": {"repo": "acme/dl", "asset": "*.elf"},
            }
        )
        api = FakeAPI(
            {
                "acme/down": RuntimeError("GitHub API HTTP 404"),
                "acme/ok": [make_release("v2.0", [make_asset("demo-v2.0.elf", repo="acme/ok", tag="v2.0")])],
                "acme/dl": [make_release("v2.0", [make_asset("dl-v2.0.elf", repo="acme/dl", tag="v2.0")])],
            },
            downloads={
                "demo-v2.0.elf": (GOOD_SHA, 4096),
                "dl-v2.0.elf": RuntimeError("HTTP 500 downloading"),
            },
        )
        logs: list[str] = []

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=logs.append,
        )

        self.assertEqual([r.status for r in results], ["error", "updated", "error"])
        self.assertEqual(failing_fetch, failing_fetch_before)
        self.assertEqual(failing_download, failing_download_before)
        self.assertEqual(ok["version"], "v2.0")
        self.assertEqual(ok["checksum"], GOOD_SHA)
        self.assertTrue(any("[ERROR] fetch-fail" in line for line in logs))
        self.assertTrue(any("[ERROR] download-fail" in line for line in logs))
        self.assertTrue(any("[UPDATE] ok: v1.0 -> v2.0" in line for line in logs))

    def test_download_validation_rejects_small_asset_bad_checksum_and_size_mismatch(self):
        cases = [
            ({"downloads": {"demo-v2.0.elf": (GOOD_SHA, 1024)}}, "too small"),
            ({"downloads": {"demo-v2.0.elf": (GOOD_SHA, 100)}}, "too small"),
            ({"downloads": {"demo-v2.0.elf": ("not-a-sha", 4096)}}, "invalid sha256"),
            ({"downloads": {"demo-v2.0.elf": (GOOD_SHA.upper(), 4096)}}, "invalid sha256"),
            ({"api_size": 9999, "downloads": {"demo-v2.0.elf": (GOOD_SHA, 4096)}}, "size mismatch"),
        ]
        for case, label in cases:
            with self.subTest(label):
                entry = make_entry("demo")
                before = copy.deepcopy(entry)
                data = make_catalog(entry)
                config = make_config({"demo": self._rule()})
                asset = make_asset("demo-v2.0.elf", size=case.get("api_size", 4096))
                api = FakeAPI({"acme/demo": [make_release("v2.0", [asset])]}, downloads=case["downloads"])
                logs: list[str] = []
                results = auto_update.sync_catalog(
                    data,
                    config,
                    fetch_releases=api.fetch_releases,
                    download_asset=api.download_asset,
                    today="2027-01-01",
                    log=logs.append,
                )
                self.assertEqual([r.status for r in results], ["error"], logs)
                self.assertEqual(entry, before)

    def test_disabled_rule_and_untracked_entries(self):
        disabled = make_entry("disabled")
        untracked = make_entry("untracked")
        data = make_catalog(disabled, untracked)
        disabled_before = copy.deepcopy(disabled)
        untracked_before = copy.deepcopy(untracked)
        config = make_config({"disabled": self._rule(enabled=False), "ghost": self._rule()})
        api = FakeAPI({"acme/demo": [make_release("v2.0", [make_asset("demo-v2.0.elf")])]})
        logs: list[str] = []

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=logs.append,
        )

        self.assertEqual([r.status for r in results], ["disabled"])
        self.assertEqual(api.fetched, [])
        self.assertEqual(disabled, disabled_before)
        self.assertEqual(untracked, untracked_before)
        self.assertTrue(any("'ghost' is configured but not present" in line for line in logs))

    def test_only_filter_processes_selected_payload_only(self):
        a = make_entry("a", filename="a-v1.0.elf")
        b = make_entry("b", filename="b-v1.0.elf")
        data = make_catalog(a, b)
        b_before = copy.deepcopy(b)
        config = make_config(
            {
                "a": {"repo": "acme/a", "asset": "*.elf"},
                "b": {"repo": "acme/b", "asset": "*.elf"},
            }
        )
        api = FakeAPI(
            {
                "acme/a": [make_release("v2.0", [make_asset("a-v2.0.elf", repo="acme/a", tag="v2.0")])],
                "acme/b": [make_release("v2.0", [make_asset("b-v2.0.elf", repo="acme/b", tag="v2.0")])],
            },
            downloads={"a-v2.0.elf": (GOOD_SHA, 4096), "b-v2.0.elf": (GOOD_SHA_2, 4096)},
        )

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            only=["a"],
            log=silent,
        )

        self.assertEqual([r.payload_id for r in results], ["a"])
        self.assertEqual(api.fetched, ["acme/a"])
        self.assertEqual(a["version"], "v2.0")
        self.assertEqual(b, b_before)

    def test_version_from_asset_rolling_mirror(self):
        entry = make_entry(
            "leonidaloader",
            filename="LeonidaLoader_v0.7.1.elf",
            url="https://github.com/mirror/repo/releases/download/payloads-mirror/LeonidaLoader_v0.7.1.elf",
            version="v0.7.1",
        )
        data = make_catalog(entry)
        config = make_config(
            {
                "leonidaloader": {
                    "repo": "mirror/repo",
                    "asset": "LeonidaLoader_*.elf",
                    "tag": "payloads-mirror",
                    "version_from": "asset",
                }
            }
        )
        mirror_assets = [
            make_asset("LeonidaLoader_v0.7.1.elf", repo="mirror/repo", tag="payloads-mirror", size=4096),
            make_asset("LeonidaLoader_v0.8.0.elf", repo="mirror/repo", tag="payloads-mirror", size=4096),
            make_asset("etaHEN_2.5B.bin", repo="mirror/repo", tag="payloads-mirror", size=4096),
        ]
        api = FakeAPI(
            {
                "mirror/repo": [
                    make_release("payloads-mirror", mirror_assets, published_at="2026-12-12T22:57:47Z"),
                ]
            },
            downloads={"LeonidaLoader_v0.8.0.elf": (GOOD_SHA_2, 4096)},
        )

        results = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api.fetch_releases,
            download_asset=api.download_asset,
            today="2027-01-01",
            log=silent,
        )

        self.assertEqual([r.status for r in results], ["updated"])
        self.assertEqual(api.downloaded, ["LeonidaLoader_v0.8.0.elf"])
        self.assertEqual(entry["version"], "v0.8.0")
        self.assertEqual(entry["filename"], "LeonidaLoader_v0.8.0.elf")
        self.assertEqual(entry["url"], "https://github.com/mirror/repo/releases/download/payloads-mirror/LeonidaLoader_v0.8.0.elf")
        self.assertEqual(entry["checksum"], GOOD_SHA_2)
        self.assertEqual(entry["last_update"], "2026-12-12")

        # A second run against the same mirror state is a no-op.
        api2 = FakeAPI(
            {
                "mirror/repo": [
                    make_release("payloads-mirror", mirror_assets, published_at="2026-12-12T22:57:47Z"),
                ]
            },
            downloads={"LeonidaLoader_v0.8.0.elf": (GOOD_SHA_2, 4096)},
        )
        results2 = auto_update.sync_catalog(
            data,
            config,
            fetch_releases=api2.fetch_releases,
            download_asset=api2.download_asset,
            today="2027-01-01",
            log=silent,
        )
        self.assertEqual([r.status for r in results2], ["up-to-date"])
        self.assertEqual(api2.downloaded, [])

    def test_summary_format(self):
        results = [
            auto_update.PayloadResult("a", "updated"),
            auto_update.PayloadResult("b", "up-to-date"),
            auto_update.PayloadResult("c", "error"),
        ]
        summary = auto_update.format_summary(results, untracked=2, dry_run=False)
        self.assertIn("updated=1", summary)
        self.assertIn("up-to-date=1", summary)
        self.assertIn("error=1", summary)
        self.assertIn("untracked=2", summary)
        self.assertTrue(summary.startswith("Summary:"))
        self.assertTrue(auto_update.format_summary(results, untracked=0, dry_run=True).startswith("Dry-run summary:"))


# ---------------------------------------------------------------------------
# Config / catalog validation
# ---------------------------------------------------------------------------


class ValidationTests(unittest.TestCase):
    def test_valid_config_and_unknown_key_warning(self):
        config = make_config(
            {
                "demo": {
                    "repo": "acme/demo",
                    "asset": "*.elf",
                    "allow_prerelease": False,
                    "note": "free text",
                }
            }
        )
        self.assertEqual(auto_update.validate_config(config), [])
        config["payloads"]["demo"]["surprise"] = 1
        config["extra"] = True
        warnings = auto_update.validate_config(config)
        self.assertEqual(len(warnings), 2)

    def test_invalid_configs_raise(self):
        bad_configs = [
            [],
            {"payloads": {}},
            {"version": 2, "payloads": {}},
            {"version": True, "payloads": {}},
            {"version": 1, "payloads": []},
            make_config({"demo": {"asset": "*.elf"}}),  # no repo
            make_config({"demo": {"repo": "not-a-repo", "asset": "*.elf"}}),
            make_config({"demo": {"repo": "acme/demo"}}),  # no asset selector
            make_config({"demo": {"repo": "acme/demo", "asset": ""}}),
            make_config({"demo": {"repo": "acme/demo", "asset": []}}),
            make_config({"demo": {"repo": "acme/demo", "asset_regex": "("}}),
            make_config({"demo": {"repo": "acme/demo", "asset": "*.elf", "exclude": 5}}),
            make_config({"demo": {"repo": "acme/demo", "asset": "*.elf", "allow_prerelease": "yes"}}),
            make_config({"demo": {"repo": "acme/demo", "asset": "*.elf", "enabled": 0}}),
            make_config({"demo": {"repo": "acme/demo", "asset": "*.elf", "tag": ""}}),
            make_config({"demo": {"repo": "acme/demo", "asset": "*.elf", "version_from": "filename"}}),
        ]
        for config in bad_configs:
            with self.subTest(config=config), self.assertRaises(auto_update.ConfigError):
                auto_update.validate_config(config)

    def test_catalog_validation(self):
        self.assertEqual(auto_update.validate_catalog(make_catalog(make_entry("a"), make_entry("b"))), {"a", "b"})
        for bad in ([], {"payloads": {}}, {"payloads": [{"name": "no id"}]}, make_catalog(make_entry("a"), make_entry("a"))):
            with self.subTest(bad=bad), self.assertRaises(auto_update.CatalogError):
                auto_update.validate_catalog(bad)

    def test_repository_config_is_valid_and_covers_catalog(self):
        config = json.loads((ROOT / "auto_update.json").read_text(encoding="utf-8"))
        catalog = json.loads((ROOT / "payloads_extra.json").read_text(encoding="utf-8"))
        self.assertEqual(auto_update.validate_config(config), [])
        catalog_ids = auto_update.validate_catalog(catalog)
        self.assertEqual(set(config["payloads"]), catalog_ids)
        # Every rule must match the asset currently pinned in the catalog.
        for entry in catalog["payloads"]:
            rule = config["payloads"][entry["id"]]
            with self.subTest(entry["id"]):
                self.assertTrue(auto_update.asset_matches(rule, entry["filename"]))
                self.assertTrue(rule["repo"].lower() in (entry.get("source") or "").lower() or rule.get("tag"))


# ---------------------------------------------------------------------------
# CLI end-to-end with a fake GitHub client
# ---------------------------------------------------------------------------


class CliTests(unittest.TestCase):
    def _write(self, directory: Path, config: dict, catalog: dict) -> tuple[Path, Path]:
        config_path = directory / "auto_update.json"
        catalog_path = directory / "payloads_extra.json"
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return config_path, catalog_path

    def _run(self, argv: list[str], releases: dict[str, list[dict]], downloads: dict[str, tuple[str, int]] | None = None):
        created: list[FakeAPI] = []

        def factory(*_args, **_kwargs):
            api = FakeAPI(releases, downloads)
            created.append(api)
            return api

        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(auto_update, "GitHubClient", side_effect=factory):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = auto_update.main(argv)
        return code, out.getvalue(), err.getvalue(), created

    def test_dry_run_then_real_run_then_noop(self):
        config = make_config({"demo": {"repo": "acme/demo", "asset": "demo-*.elf"}})
        catalog = make_catalog(make_entry("demo"))
        releases = {
            "acme/demo": [
                make_release(
                    "v2.0",
                    [make_asset("demo-v2.0.elf", tag="v2.0", size=4096)],
                    published_at="2026-12-31T15:20:19Z",
                )
            ]
        }
        downloads = {"demo-v2.0.elf": (GOOD_SHA, 4096)}

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config_path, catalog_path = self._write(directory, config, catalog)
            before_text = catalog_path.read_text(encoding="utf-8")

            # 1) Dry run: reports the update, no download, file untouched.
            code, out, err, clients = self._run(
                ["--config", str(config_path), "--catalog", str(catalog_path), "--dry-run", "--today", "2027-01-01"],
                releases,
                downloads,
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[UPDATE] demo: v1.0 -> v2.0 (dry run", out)
            self.assertIn("Dry-run summary: updated=0 would-update=1", out)
            self.assertEqual(clients[0].downloaded, [])
            self.assertEqual(catalog_path.read_text(encoding="utf-8"), before_text)

            # 2) Real run: downloads, computes checksum, rewrites the entry only.
            code, out, err, clients = self._run(
                ["--config", str(config_path), "--catalog", str(catalog_path), "--today", "2027-01-01"],
                releases,
                downloads,
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[UPDATE] demo: v1.0 -> v2.0", out)
            self.assertIn("Wrote payloads_extra.json: 1 entry updated (demo).", out)
            self.assertEqual(clients[0].downloaded, ["demo-v2.0.elf"])

            written_text = catalog_path.read_bytes().decode("utf-8")
            written = json.loads(written_text)
            entry = written["payloads"][0]
            self.assertEqual(entry["filename"], "demo-v2.0.elf")
            self.assertEqual(entry["url"], "https://github.com/acme/demo/releases/download/v2.0/demo-v2.0.elf")
            self.assertEqual(entry["version"], "v2.0")
            self.assertEqual(entry["last_update"], "2026-12-31")
            self.assertEqual(entry["checksum"], GOOD_SHA)
            self.assertEqual(entry["note_fa"], catalog["payloads"][0]["note_fa"])  # unicode preserved
            # Exact serialization format: UTF-8, ensure_ascii=False, indent=2, trailing newline, LF.
            expected_text = json.dumps(written, ensure_ascii=False, indent=2) + "\n"
            self.assertEqual(written_text, expected_text)
            self.assertNotIn("\r\n", written_text)

            # 3) Second real run: upstream is no longer newer -> no download, file untouched.
            snapshot = catalog_path.read_bytes()
            code, out, err, clients = self._run(
                ["--config", str(config_path), "--catalog", str(catalog_path), "--today", "2027-01-02"],
                releases,
                downloads,
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[OK] demo: up to date at v2.0", out)
            self.assertIn("No catalog changes; payloads_extra.json was not rewritten.", out)
            self.assertEqual(clients[0].downloaded, [])
            self.assertEqual(catalog_path.read_bytes(), snapshot)

    def test_check_flag_alias_and_only(self):
        config = make_config({"demo": {"repo": "acme/demo", "asset": "demo-*.elf"}})
        catalog = make_catalog(make_entry("demo"))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config_path, catalog_path = self._write(directory, config, catalog)
            code, out, err, _ = self._run(
                ["--config", str(config_path), "--catalog", str(catalog_path), "--check", "--only", "demo"],
                {"acme/demo": []},
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[WARN] demo: no matching release found in acme/demo", out)
            self.assertIn("no-release=1", out)
            self.assertIn("Dry-run summary:", out)

    def test_unknown_only_id_is_fatal(self):
        config = make_config({"demo": {"repo": "acme/demo", "asset": "*.elf"}})
        catalog = make_catalog(make_entry("demo"))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config_path, catalog_path = self._write(directory, config, catalog)
            code, _out, err, _ = self._run(["--config", str(config_path), "--catalog", str(catalog_path), "--only", "nope"], {})
            self.assertEqual(code, 2)
            self.assertIn("unknown payload id", err)

    def test_fatal_errors_return_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            code, _out, err, _ = self._run(["--config", str(directory / "missing.json"), "--catalog", str(directory / "missing2.json")], {})
            self.assertEqual(code, 2)
            self.assertIn("cannot read config", err)

            bad_config = directory / "bad.json"
            bad_config.write_text("{not json", encoding="utf-8")
            code, _out, err, _ = self._run(["--config", str(bad_config), "--catalog", str(directory / "missing2.json")], {})
            self.assertEqual(code, 2)
            self.assertIn("cannot read config", err)

            bad_catalog_config = directory / "cfg.json"
            bad_catalog_config.write_text(json.dumps(make_config({})), encoding="utf-8")
            bad_catalog = directory / "catalog.json"
            bad_catalog.write_text('{"payloads": [{"name": "no id"}]}', encoding="utf-8")
            code, _out, err, _ = self._run(["--config", str(bad_catalog_config), "--catalog", str(bad_catalog)], {})
            self.assertEqual(code, 2)
            self.assertIn("has no 'id'", err)

            code, _out, err, _ = self._run(["--config", str(bad_catalog_config), "--catalog", str(bad_catalog), "--today", "2026/12/31"], {})
            self.assertEqual(code, 2)
            self.assertIn("--today must be YYYY-MM-DD", err)

    def test_individual_error_does_not_fail_process(self):
        config = make_config({"demo": {"repo": "acme/demo", "asset": "demo-*.elf"}})
        catalog = make_catalog(make_entry("demo"))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config_path, catalog_path = self._write(directory, config, catalog)
            before = catalog_path.read_bytes()
            code, out, err, _ = self._run(
                ["--config", str(config_path), "--catalog", str(catalog_path)],
                {"acme/demo": RuntimeError("GitHub API HTTP 403 rate limited")},
            )
            self.assertEqual(code, 0, err)
            self.assertIn("[ERROR] demo: could not fetch releases", out)
            self.assertIn("error=1", out)
            self.assertEqual(catalog_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
