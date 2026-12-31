# PayloadSync community catalog

This repository hosts the **community extras catalog** for [PayloadSync](https://github.com/Loopayeh) (Windows PS5 payload library & USB updater):

```text
https://raw.githubusercontent.com/Loopayeh/payloadsync-catalog/main/payloads_extra.json
```

PayloadSync downloads this file on launch and on **Refresh**, caches it locally (`%LOCALAPPDATA%\Loopayeh\PayloadSync\cache\extras.json`), merges it with the official PLK mirror catalog and removes duplicates. The same file is also bundled inside the app as an offline fallback, so nothing breaks without internet.

## Add or change a payload — no app update needed

Edit [`payloads_extra.json`](payloads_extra.json) (the GitHub web editor works fine) and commit to `main`. Every PayloadSync copy picks the change up on its next refresh/launch:

- **Add a payload:** append an object to the `payloads` array.
- **Update a payload:** change its `version`, `last_update`, `filename`, `url`, `checksum`, description, notes, etc.
- **Remove a payload:** delete its object from the array.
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
