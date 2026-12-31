# PayloadSync community catalog

This repository hosts the **community extras catalog** for [PayloadSync](https://github.com/Loopayeh) (Windows PS5 payload library & USB updater):

```text
https://raw.githubusercontent.com/Loopayeh/payloadsync-catalog/main/payloads_extra.json
```

PayloadSync downloads this file on launch and on **Refresh**, caches it locally (`%LOCALAPPDATA%\Loopayeh\PayloadSync\cache\extras.json`), merges it with the official PLK mirror catalog and removes duplicates. The same file is also bundled inside the app as an offline fallback, so nothing breaks without internet.

## Automatic updates from upstream GitHub releases

The version pins in [`payloads_extra.json`](payloads_extra.json) (`filename`, `url`, `checksum`, `version`, `last_update`) are kept up to date automatically from each payload's own GitHub releases. No manual JSON editing and no app update are needed: when a payload publishes a newer release, the catalog JSON is bumped here, and every PayloadSync copy picks it up on its next launch / **Refresh**.

- **Script:** [`tools/auto_update.py`](tools/auto_update.py) (Python 3.12, standard library only).
- **Rules:** [`auto_update.json`](auto_update.json) maps each payload `id` to its `owner/repo` and asset matching rule.
- **Workflow:** [`.github/workflows/auto-update.yml`](.github/workflows/auto-update.yml) runs the tests on every push to `main`. On a schedule (**every 6 hours**, `17 */6 * * *` UTC) and on manual dispatch (**Actions → Auto-update catalog → Run workflow**, or `gh workflow run auto-update.yml`) it runs the tests, syncs the catalog, and pushes a commit only when `payloads_extra.json` actually changed (`Auto-update payloads from upstream releases`).
- **Tests:** [`tests/test_auto_update.py`](tests/test_auto_update.py).

What the sync does for every configured payload:

1. Reads the repository's latest published GitHub release. Drafts are never selected; prereleases are skipped unless the rule sets `"allow_prerelease": true`; a fixed release can be pinned with `"tag"`.
2. Selects the matching release asset (`asset` / `asset_regex` / `exclude`). If several match, the asset whose name equals the current `filename` wins, otherwise the first one sorted by name. If nothing matches, a warning is logged and the entry is left untouched.
3. Compares the upstream version with the catalog `version` using the PS5 Payload Manager rules (`v` prefix optional, numeric/alpha tokens, pre-release suffixes). If upstream is the same or older, nothing is downloaded and the entry is skipped.
4. Only when upstream is newer: downloads the asset, requires it to be larger than 1 KB, computes its SHA-256, and updates **only** `filename`, `url`, `version`, `last_update` (release published date, `YYYY-MM-DD`) and `checksum`.
5. Every other field (`name`, `category`, `source`, `description`, `note_en`, `note_fa`, `icon`, `popularity`, `tags`, ...), the entry order and the field order are left untouched. Entries are never deleted and `firmware_support.json` is never touched. Individual payload failures are logged and skipped so one broken upstream does not block the others.

Run it locally from the repository root:

```text
python tools/auto_update.py --dry-run            # report what would change; no downloads, no writes
python tools/auto_update.py                      # sync and rewrite payloads_extra.json if something changed
python tools/auto_update.py --only ps5-control-hub
python tools/auto_update.py --today 2026-12-31   # override the last_update fallback date
python -m unittest discover -s tests -v          # unit tests
```

A GitHub token is optional (`--token`, `GITHUB_TOKEN` or `GH_TOKEN`; the workflow passes `secrets.GITHUB_TOKEN`); it only raises the GitHub API rate limit, asset downloads are public. `--check` is an alias of `--dry-run`. The script exits non-zero only on fatal config / catalog / write errors.

### `auto_update.json`

```json
{
  "version": 1,
  "payloads": {
    "ps5-control-hub": {
      "repo": "coru182/PS5-Control-Hub",
      "asset": "ps5-control-hub-v*.elf",
      "note": "Main payload only; skips the diag/fwprobe builds and the .zip bundle."
    },
    "ps5-syslang": {
      "repo": "owendswang/ps5-syslang",
      "asset": "*en-US*.elf",
      "allow_prerelease": true
    },
    "leonidaloader": {
      "repo": "tamarindmonkey/ps5-payloads-mirror",
      "asset": "LeonidaLoader_*.elf",
      "tag": "payloads-mirror",
      "version_from": "asset"
    }
  }
}
```

| Rule key | Required | Meaning |
| --- | --- | --- |
| `repo` | yes | Upstream GitHub repository as `owner/repo` (taken from the entry's `source`, or the mirror repo for Discord-only payloads). |
| `asset` | one of `asset` / `asset_regex` | Asset file name glob (case-insensitive, full match), or a list of globs where any may match. |
| `asset_regex` | one of `asset` / `asset_regex` | Regular-expression alternative to `asset` (case-insensitive full match). When both are present, an asset must satisfy both. |
| `exclude` | no | Glob or list of globs rejected even if `asset` matches (for example `["*-lsfg4.elf"]`). |
| `tag` | no | Use this exact release tag instead of the latest published release (for rolling releases such as `payloads-mirror`). |
| `version_from` | no | `"tag"` (default) uses the release tag name as the version. `"asset"` parses the version from the asset file name, e.g. `LeonidaLoader_v0.8.0.elf` -> `v0.8.0`; with several matching assets the highest version wins. |
| `allow_prerelease` | no | When `true`, prereleases are eligible (used by `kstuff-lite-dr` and `ps5-syslang`, whose catalog entries track upstream test/rebuild releases). Default `false`. |
| `enabled` | no | Set to `false` to keep the payload pinned/manual: the entry is left exactly as it is in `payloads_extra.json` (default `true`). |
| `note` | no | Free-text comment for maintainers; ignored by the script. |

### Add, pin or exclude a payload

- **Add a payload:** append its object to `payloads` in [`payloads_extra.json`](payloads_extra.json) and add a rule under its `id` in `auto_update.json` (`repo` plus `asset` glob/regex). Payloads without a rule are never touched by the script.
- **Keep a payload manual / pinned:** set `"enabled": false` in its rule (or remove its rule). The entry stays exactly as written; pick the version again by setting `enabled` back to `true` or by updating the entry by hand.
- **Change which asset is tracked:** adjust `asset`, `asset_regex` or `exclude`. A warning is logged and the entry stays untouched whenever no asset matches the rule.
- **Edit metadata freely:** `name`, `category`, `description`, `note_en`, `note_fa`, `icon`, `popularity`, `tags`, etc. are never overwritten by the sync. Hand edits to `filename`, `url`, `version`, `last_update` or `checksum` of an auto-updated payload stay until upstream publishes a newer version.
- **Manual updates still work:** you can always change the five version fields in `payloads_extra.json` yourself (the next sync only overwrites them when upstream is newer than the value you wrote).

## Add or change a payload — no app update needed

Edit [`payloads_extra.json`](payloads_extra.json) (the GitHub web editor works fine) and commit to `main`. Every PayloadSync copy picks the change up on its next refresh/launch:

- **Add a payload:** append an object to the `payloads` array (and, if it should track upstream releases, add a rule in `auto_update.json`).
- **Update a payload:** for manual entries, change its `version`, `last_update`, `filename`, `url`, `checksum`, description, notes, etc. For auto-updated entries the sync does this on the next upstream release.
- **Remove a payload:** delete its object from the array and remove its rule from `auto_update.json` if present.
- **Official mirror wins:** an extra is skipped automatically when its `id` or GitHub `source` repo already exists in the official mirror catalog.

Invalid entries (bad URL, non-64-hex checksum, duplicate target) are rejected and the last valid cached copy stays in use.

## Schema

```json
{
  "name": "Payload Bank extras",
  "payloads": [
    {
      "id": "my-payload",
      "name": "My Payload",
      "filename": "my-payload_v1.0.elf",
      "url": "https://github.com/owner/repo/releases/download/v1.0/my-payload_v1.0.elf",
      "checksum": "64-char lowercase sha256 of the downloaded file",
      "version": "v1.0",
      "last_update": "2026-12-31",
      "category": "Utilities & Tools",
      "source": "https://github.com/owner/repo/releases",
      "description": "One-line description used on cards and in search.",
      "note_en": "Longer English description shown in the details panel.",
      "note_fa": "توضیح کامل فارسی برای حالت فارسی.",
      "icon": "data:image/png;base64,...",
      "popularity": 0,
      "tags": ["gta-vi"]
    }
  ]
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | recommended | Stable id (`a-z 0-9 . _ -`). The USB target file becomes `id` + extension taken from `filename` (e.g. `.elf`, `.bin`, `.zip`, `.exe`). Defaults to a slug of `name`. |
| `name` | yes | Display name. |
| `filename` | yes | Release asset file name (shown as "Package" and used in logs). |
| `url` | yes | Direct `https://` download URL of the payload. |
| `checksum` | recommended | SHA-256 of the downloaded file (64 hex chars). Verified on download and used for USB update checks. |
| `version` | recommended | Version string compared with PS5 Payload Manager rules (`v` prefix optional, numeric/alpha tokens, pre-release suffixes). |
| `last_update` | recommended | `YYYY-MM-DD`; tie-breaker when versions compare equal. |
| `category` | no | One of: `System & Jailbreak`, `Games`, `Networking & Servers`, `Files & Saves`, `Utilities & Tools`, `Loaders`, `Monitoring & Debugging`. |
| `source` | recommended | GitHub repository/releases page, or a Discord invite for Discord-only payloads (the details panel shows and links to it; payloads without a GitHub repo simply show the source URL). |
| `description` | recommended | Short one-liner for cards/search (fallback when there are no notes). |
| `note_en` | recommended | Long English note for the details panel. |
| `note_fa` | recommended | Long Persian note for the فارسی mode of the details panel. |
| `icon` | no | Square icon as a `data:image/png;base64,...` (or jpeg/svg) data URI, about 128×128. Optional: when missing, PayloadSync uses the GitHub repo owner's avatar (`github.com/<owner>.png`), then coloured initials. |
| `popularity` | no | Number used by the **Popularity** sort (higher first). Existing extras use `stars × 100`. |
| `tags` | no | Optional list of tags (strings, trimmed and lowercased, e.g. `["gta-vi"]`). `"tags": ["gta-vi"]` groups a payload under the dedicated **GTA VI** section in PayloadSync, regardless of its normal `category`. Invalid values (non-list, non-string, bad characters) reject the catalog. |
| `extract_file` | no | If the download is a zip, the file to extract from it. |

`category`, `tags`, `icon`, `popularity`, `note_en` and `note_fa` are extensions understood by PayloadSync on top of the regular payload-catalog format. `"tags": ["gta-vi"]` groups a payload under the GTA VI section; PayloadSync also recognizes GTA VI keywords (`GTA VI` / `GTA 6` / `PPSA38500` / `Grand Theft Auto VI`) automatically. General-purpose tools such as `ps-patch-system` are not included in the GTA VI section.
