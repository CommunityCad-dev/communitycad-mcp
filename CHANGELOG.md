# Changelog

All notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-12-01

### Fixed

- `edit_model` no longer drops a model's other tags. Tags are added to the ones already on the model, so "add a tag" keeps the rest; the result lists which tags were added, kept and removed. Replacing the whole set still works, but only with the new `replace_tags`. When the current tags can't be read, adding fails instead of overwriting them.
- READMEs with a section headed Measurements, Summary or Parts List were refused even though the site accepts them. All three now match, and headings are compared with emphasis markup and leading numbering removed, at any heading level and in any case.

### Added

- A successful upload or edit now says what would make the page better — no tags, no datasheet, no captions, no source link, no credited author — as suggestions, never errors, and says nothing when there is nothing to add. `edit_model` reports it too, so a page that was never finished can be, without an edit ever being refused for it.
- `page_schema`: ask what a complete model page needs before trying to upload one — which fields stop an upload, which only improve the page, the licences to offer and the accepted README section headings, each with the reason it matters. Read-only, needs no upload permission, and works signed out. The same document is served as the resource `communitycad://page-schema`.
- Upload checks now use the rules the API itself enforces, read from `GET /v1/models/rules`: the length thresholds, the README section headings and every wording that satisfies them, the licence list, and the sourcing choices your account may use. They are read once per account per session. The built-in copy stays as a fallback, so uploads still work signed out, offline, or if the response isn't understood, and where the two disagree the more permissive one is used — this client should never refuse a model the website would accept.
- `upload_model` and `edit_model` take `source_url` and `original_author`, so a model that started as someone else's work can carry its credit. Both come only from what you tell the agent. Crediting another author can lock the model's licence — the protection the credit exists for — so the result says so when it happens.
- `edit_model` can change the 18+ flag and sourcing, which were previously only settable when a model was first uploaded. Each needs your explicit yes to that exact change.
- `edit_model` takes `replace_tags`: the given tags become the model's whole tag list and anything else is removed.

### Changed

- `sourcing="own"` is described for what it does: the site won't add its own buy links, and you add yours on the model page afterwards. It previously read as "the user's links", which suggested the agent could send them; there is no way to, and never was. Which sourcing choices an account may use is the site's to decide, so the agent passes on a refusal rather than picking another.

## [0.1.2] - 2026-11-15

### Removed

- The daily upload cap. Uploads no longer check how many are left before sending files, and results and messages no longer report uploads left today; a missing or null `uploads_left_today` from the API is ignored.

### Changed

- An HTTP 429 from the API (rate limited or limit reached) passes on the API's own message and reset time, and tells the agent not to retry.

## [0.1.1] - 2026-11-15

### Added

- One-click sign-in: `link_account` opens the approval page in your default browser (not over SSH, on a Linux machine without a display, or with `COMMUNITYCAD_NO_BROWSER=1`) and its answer starts with a clickable "Approve CommunityCAD sign-in" link, with the code as a fallback. The approval is picked up in the background and saved, so the next tool call is signed in without telling the agent you're done. Asking again while it waits returns the same link; `account_status` shows a sign-in that's waiting. Once approved: "Signed in as <username>. You can close the browser tab."
- `install`, `uninstall` and `doctor` now also cover OpenCode, Codex, Gemini CLI, GitHub Copilot CLI and Zed, the same set of apps SolidCraft's agent setup configures. Codex's `config.toml` is edited in place.
- README: an Apps table, and how to use CommunityCAD inside SolidCraft's in-app chat.

### Changed

- Config files may contain comments and trailing commas (JSONC). Only the `communitycad` entry is changed; every other byte stays as it was.
- An app counts as installed when its config folder exists. Having `claude` on the PATH is no longer enough for Claude Code.
- `install` keeps settings you changed in the entry, such as OpenCode's `enabled` or Copilot's `tools`. `doctor` reports a server that's turned off.

## [0.1.0] - 2026-11-15

First public release.

### Added

- Local stdio MCP server, run with `uvx communitycad-mcp`.
- Account: `account_status`, `link_account` (device-code sign-in, optional upload permission) and `unlink_account`.
- Discovery: `search_models` (keyword or semantic, with size, file type, CAD source, tag, licence, company and creator filters), `get_model`, `show_images`, `find_similar`, `get_company`, `search_companies`, `get_creator`.
- Datasheets: `list_datasheets`, `read_datasheet`, `search_datasheet`.
- Community (read-only): `get_comments`, `get_scores`.
- Downloads: `check_download` and `download_file`, counted exactly like downloads on communitycad.dev, with the model's licence and attribution line.
- Uploads, each only after the user's explicit yes: `upload_model`, `upload_version`, `add_images`, `add_datasheets`, `edit_model`.
- Prompts `find-a-part` and `review-a-model`; resources for model READMEs and datasheets.
- Claude Code plugin marketplace in this repository, with a `find-a-part` skill.
- Claude Desktop extension (`.mcpb`) attached to each GitHub release.

[Unreleased]: https://github.com/CommunityCad-dev/communitycad-mcp/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/CommunityCad-dev/communitycad-mcp/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/CommunityCad-dev/communitycad-mcp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/CommunityCad-dev/communitycad-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/CommunityCad-dev/communitycad-mcp/releases/tag/v0.1.0
