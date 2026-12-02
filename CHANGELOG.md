# Changelog

All notable changes to the MediaWiki to Wiki.js Migration Tool will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Planned Features
- Verification tool to compare a migration against the source wiki
- CI/CD pipeline setup
- Docker container support

## [0.11.2] - 2026-12-02

### Fixed

#### A page that is empty in MediaWiki counted as a failed import
Wiki.js refuses to store an empty page, answering `POST /pages` with HTTP 400
and "A page cannot be empty", so a MediaWiki page with no content at all - and
a wiki does collect a few - was reported as a failed import on every run. Such
a page is now recognised before the request and reported separately, as
`Pages empty: N (empty in MediaWiki)`, because there is nothing to push and
nothing is lost. An existing page is left alone rather than emptied.

## [0.11.1] - 2026-12-02

### Fixed

#### One export into several Wiki.js sites kept only one import's state
`PageRecord` recorded a single `imported_hash` per page, so with one export
feeding two sites - one Wiki.js site per MediaWiki section - a change pushed to
the first site counted as pushed to the second, which then skipped it as
unchanged and never received it. The bookkeeping (content hash, Wiki.js page id
and timestamp) is now kept per target, keyed by `WikiJsClient.target_key`
(the site id on Wiki.js 3, the server URL on Wiki.js 2).

A manifest written by an older version still has its single unlabelled entry,
which is used as the fallback for a target that has none of its own; that
cannot hold a page back, because a page missing from a site is created whatever
any hash says.

#### `--site-hostname` could not be used with the credential that can write
Resolving a hostname went through `GET /_api/sites`, an administrative route
closed to a personal access token, so the one credential allowed to write pages
could not name its destination by hostname. The site is now resolved with
`GET /_api/sites/{siteIdOrHostname}`, which a token may use; listing every site
is only the last resort, for when nothing was named at all.

#### A mistyped `--site-hostname` imported into the wrong wiki
Wiki.js answers an unknown hostname with the site that serves `*` - its
catch-all - rather than with a 404, so a hostname with a typo in it resolved to
a real but unintended site and the import went there. A hostname that was asked
for explicitly must now come back as the hostname of the site that answers, and
the run stops with the catch-all site named if it does not. A hostname taken
from `WIKIJS_URL` because nothing was named is still allowed to resolve to the
catch-all - that is what the server serves there - but it is now logged as a
warning saying which site it picked.

## [0.11.0] - 2026-12-02

### Changed

#### Wiki.js 3 speaks REST, not GraphQL
Wiki.js 3.7 dropped GraphQL: its backend is Fastify and every operation is an
HTTP route below `/_api`, described by the OpenAPI document the server serves at
`/_api/json`. The 0.10.0 `WikiJsClientV3` targeted the GraphQL API of the
unreleased "vega" branch and could not work against a released 3.x server.

- `WikiJsClientV3` rewritten against the REST API:
  `GET /_api/sites`, `GET,POST /_api/sites/{siteId}/pages`,
  `PATCH /_api/sites/{siteId}/pages/{pageId}` and
  `POST /_api/sites/{siteId}/assets`
- Asset uploads send the **raw file as the request body** with its own
  `Content-Type`, not a multipart form, and the folder is created on demand
  from `folderPath`
- Page content links to the file name the **server reports**, never the one
  sent: Wiki.js sanitises the name, and an upload conflict may rename the file
  to `name-1.ext` or overwrite an existing one
- Wiki.js 3 serves assets below `/_files/<folder>/<file>`
- `detect_api_version()` now probes `GET /_api/sites` for v3 and GraphQL for
  v2, and reports what each endpoint answered when neither matches
- `WIKIJS_API_PATH` / `--api-path` override a proxied Wiki.js 3 API mount;
  `WIKIJS_GRAPHQL_PATH` is now Wiki.js 2 only
- Wiki.js 2 support is unchanged and still GraphQL

#### Wiki.js 3 writes need a personal access token
Wiki.js 3 records an author on every page and asset it saves, and an API key
acts for a group, which has none. Reads work with an API key; writes are
refused with HTTP 401. The client now recognises that answer and says what to
do about it - enable personal access tokens in *Administration →
Authentication*, create one under *Account → Personal Access Tokens* with the
`pages:write` and `assets:write` scopes - instead of reporting it as a
permission problem.

#### The two Wiki.js 3 credentials reach disjoint parts of the API
A personal access token may write pages and assets but cannot use an
administrative route, whatever its scopes and whatever the user's role; an API
key is the mirror image. `connect()` therefore falls back to the configured
`WIKIJS_SITE_ID` when listing the sites is refused, verifying it directly
instead, and says so when no site id is set. `detect_api_version()` treats any
answer other than 404 from `GET /_api/sites` as proof of a REST API, since a
refusal still shows the route is there.

### Fixed

- **Every page imported into Wiki.js 3 showed up blank.** Wiki.js 3 serves a
  stored render rather than the source, and its markdown pipeline lives in the
  frontend, so the editor renders a page as it saves it and posts both halves.
  A page written through the API has no editor behind it and arrived with an
  empty render. The import now asks the server to render each page it writes
  (`POST /pages/{id}/render`, which drives the same pipeline in a headless
  browser), reports once if the renderer is unavailable rather than per page,
  and takes `--skip-render` to turn the request off.
- **Wiki.js 3 saw no existing pages, so every run recreated them.**
  `GET /_api/sites/{siteId}/pages` is documented as "not implemented yet -
  always answers with an empty list". The page index now comes from
  `GET /_api/sites/{siteId}/pages/search`, paged 100 at a time and filtered by
  locale on the server, which restores the unchanged/updated distinction.
- **Images 404'd on Wiki.js 3.** The export has no server to ask, so the
  transform writes a neutral `/<folder>/<file>`; Wiki.js 2 serves exactly that
  while Wiki.js 3 serves it below `/_files`. The import now rewrites each asset
  URL in a page's markdown to the one the target really serves - taken from the
  manifest, so a file the server renamed is followed - and does it before the
  content hash is taken, so an unchanged page still compares equal on a re-run.
- **Space-indented blocks came out as unreadable runs of inline code.** A
  MediaWiki line beginning with a space is preformatted - how most wikis hold
  a shell session or a block of SQL - but Pandoc's reader makes a paragraph of
  inline code spans joined by hard line breaks out of it, with every space
  replaced by a non-breaking space. What the wiki showed as a neat box became
  a wall of wrapped, run-together text. Such blocks are now wrapped in
  `<syntaxhighlight>` before Pandoc runs, which it does read as a code block,
  leaving regions that are already literal (`<pre>`, `<nowiki>`, `<source>`,
  `<syntaxhighlight>`, `<code>`, `<math>`) untouched. That tag rather than
  `<pre>` because Pandoc writes it as a fenced block, and two fenced blocks
  stay two: written as indented code, a blank line between them does not
  separate them and the wiki's two boxes would become one. This affected 46 of the
  76 pages of a real wiki: 393 blocks, 3134 lines.
- **Every file inside a `<gallery>` was dropped.** Pandoc does not know the
  MediaWiki tag and passes it through as raw HTML, so the files it showed never
  became links - 13 of them across 5 pages of a real 76-page wiki, images and
  attachments alike. Galleries are now expanded into ordinary `[[File:...]]`
  links before Pandoc runs, so their contents follow the same path as every
  other file: embedded when they are images, linked when they are not.
- **`[[Media:...]]` links pointed at pages that do not exist.** MediaWiki's
  `Media:` namespace links straight to a file, and Pandoc keeps the prefix in
  the target, so `[[Media:note.pdf]]` was resolved as the title of a page and
  became `/media-note-pdf`. They now resolve to the asset, always as a link
  and never as an embed - that being the whole difference between `File:` and
  `Media:` - including an image Pandoc produced for one nested in a `File:`
  caption. 14 such links in a real 76-page wiki.
- **A plain link naming an exported file now points at it.** Pandoc writes a
  link rather than an image wherever an image cannot carry what the wikitext
  put in it, and the bare file name it leaves behind resolved to nothing.
- **`transform.py --force` corrupted the export.** A page is converted from
  its wikitext and the export keeps only the result, so a page already in
  markdown has nothing left to convert; running the wikitext converter over it
  again stripped a few more links and images on every pass. `--force` now
  leaves those pages untouched and says that re-exporting is what re-applies a
  changed transformation, because that fetches the wikitext again.
- **A page could be lost on export.** MediaWiki capitalises only the first
  letter of a title, so "Problematiche Spot" and "Problematiche spot" are two
  pages there, while both reduced to one file name - one overwriting the other
  on a case-insensitive filesystem - and to one Wiki.js path, where the second
  import would overwrite the first. `ExportManifest.reserve_page_slot()` now
  hands the first claimant the plain name and each later one a numeric suffix,
  keeping the file name and the path in step, recording the assignment so that
  re-exporting is stable, and repairing a manifest written before the fix.
- **Stale manifest records were imported as missing files.** The import walks
  the manifest rather than the directory, so a record left behind by a renamed
  or re-slotted page failed on a file that was no longer there.
  `ExportManifest.prune_missing_pages()` drops them at the end of an export,
  checking the directory listing so that a case-insensitive filesystem cannot
  hide a record pointing at another page's file.
- A page with no tags no longer sends an empty `tags` field, which would
  require the `write:tags` permission for nothing.

### Documentation

- README: the Wiki.js 2 vs 3 table now compares GraphQL with REST, with a
  section on personal access tokens and troubleshooting for the 401 it causes
- Corrected the claim that a multi-site Wiki.js 3 serves its API only on the
  main instance, and that a reverse proxy not forwarding POST was a likely
  cause of a failed probe: the REST API answers on every hostname of the
  server, and the destination is decided by the site id in the request

## [0.10.0] - 2026-12-02

### Added

#### Wiki.js 3.x support
- `src/lib/wikijs_client.py` rewritten as `WikiJsClientV2` and `WikiJsClientV3`
  behind one interface, with `create_wikijs_client()` and `detect_api_version()`
- Wiki.js 3 uses root-level `createPage`/`updatePage(patch:)`/`pageByPath`,
  requires a `siteId` and a `publishState`, exposes page ids as UUIDs, has no
  `errorCode` on its `Operation` type, and serves GraphQL on `/_graphql`
  instead of `/graphql` - all handled
- Wiki.js 3 asset uploads via the GraphQL multipart request specification
  (`uploadAssets`), with the `Apollo-Require-Preflight` header that Apollo
  Server's CSRF protection requires
- Multi-site Wiki.js 3: `--list-sites`, `--site-id`, `--site-hostname` and
  `WIKIJS_SITE_ID` choose the destination site, while `WIKIJS_URL` stays on the
  instance that serves the API
- `WIKIJS_API_VERSION` (`auto`/`2`/`3`) and `WIKIJS_GRAPHQL_PATH` overrides

#### Section selection
- `src/lib/selection.py`: import part of an export, by reachability from a hub
  page (`--filter-linked-from`, `--filter-depth`), title, regular expression,
  namespace, tag, path prefix or a list file, with `--exclude-title-regex`
- `--list-selection` previews a selection without contacting Wiki.js
- Only the images used by the selected pages are uploaded
- The page link graph is recorded in the manifest, so selection works offline

#### Repeatable export and import
- `export_manifest.json` (`src/lib/manifest.py`) indexes every page and image
  with its MediaWiki revision, target path, tags, links and import state
- YAML front matter on every exported page (`src/lib/frontmatter.py`), so the
  export is self-describing, editable by hand and reviewable in git
- `export.py --incremental` skips pages whose MediaWiki revision is unchanged
- `import_wikijs.py` skips pages whose content is unchanged since the last
  import, unless `--force`
- `transform.py`: a standalone transformation step for an export already on
  disk, including exports made by earlier versions (no manifest, no front
  matter)
- Export and import keep separate checkpoint files

#### Other
- `tests/`: 128 tests with the Wiki.js API mocked; no live server needed
- `--env-file`, `--verbose`, `--list-sites`, `--list-selection`,
  `--images-only`, `--graphql-path`, `--locale`, `--path-prefix`,
  `--asset-folder` command-line options
- `MEDIAWIKI_NAMESPACES`, `WIKIJS_LOCALE`, `WIKIJS_EDITOR`,
  `WIKIJS_PATH_PREFIX`, `WIKIJS_ASSET_FOLDER`, `INCLUDE_NAMESPACE_IN_PATH`,
  `REQUEST_TIMEOUT` settings

### Fixed

#### Blockers
- Import crashed on every page: `WikiPage` required a non-empty `url`, which a
  page rebuilt from a file does not have
- No image was ever exported: `ImageAsset` required a non-empty
  `page_references` while `get_image_info()` passed an empty list, and that
  method asked mwclient for `File:File:<name>` because `site.images[...]`
  already adds the prefix
- Export of a read-protected wiki always failed with `readapidenied`:
  `site_init()` ran before the login, but such a wiki answers nothing until the
  client has logged in
- The transformation phase did nothing useful: it never built an image mapping,
  and its link rewriting could not match Pandoc's output, which renders
  `[[links]]` as raw `<a class="wikilink">` HTML. The conversion now targets
  `gfm-raw_html`, so links and images come out as real markdown
- Wiki.js 2 asset uploads always failed: the `/u` endpoint needs a
  `mediaUpload` form field carrying JSON folder metadata, and answers with the
  plain text `ok` rather than JSON
- `--resume` never skipped anything: the export recorded MediaWiki page ids but
  looked them up by title, and the import keyed its checkpoint on Python's
  `hash()`, which is randomised per process
- Export and import shared one `.checkpoint` file and overwrote each other
- `pages_failed` was counted twice, because `MigrationReport.add_error()` also
  incremented it
- A page-collision check compared against Wiki.js error code 1001 instead of
  6002, so a duplicate path was reported as a hard failure
- `export.py --output` only updated one of the two export-directory fields, so
  errors and reports were written to the directory from `.env`
- `import_wikijs.py` constructed a `ContentTransformer` just to slug a title,
  which made Pandoc a hard requirement of the import
- Catastrophic regex backtracking froze the transformation on pages containing
  an unterminated bracket

#### Correctness
- `get_page_by_path()` no longer reports a failed request as "page not found",
  which could create duplicates; the import now builds one bulk page index
- Images are downloaded through the MediaWiki API session, so login cookies and
  `VERIFY_SSL` apply to them; an HTML response is detected instead of being
  saved as an image, and partial downloads are cleaned up
- Exported image filenames are deterministic and derived from the file itself,
  so an image used by several pages is stored, uploaded and referenced once;
  MediaWiki's `_`/space and first-letter-case title equivalence is honoured
- Slugs transliterate accented characters (`università` → `universita`) instead
  of replacing them with hyphens
- Namespaced titles such as `Help:Foo` are no longer mistaken for URLs, and
  localised `File:` aliases (`Immagine:`, `Datei:`, ...) are recognised
- Categories are read from the wikitext as well as the API, and `[[Category:]]`
  markers are removed from the body instead of being rendered
- Section anchors in links are slugified; unresolved links and unexpanded
  templates are reported
- `storage.list_pages()` recurses and skips the images directory
- Images are uploaded before the pages, so links resolve immediately
- Export no longer requires the Wiki.js settings, and import no longer requires
  the MediaWiki settings
- Clearer errors throughout: a 404 endpoint, a rejected API key, a missing
  Pandoc and an unknown site each say what to do next

### Changed
- Export transforms to markdown by default; `--no-transform` keeps the wikitext
- Images are stored in one top-level `images/` directory rather than one per
  namespace (the previous layout is still read)
- Replaced the `gql` dependency with plain `requests`, which allows the
  multipart uploads and the error handling both API versions need; added
  `PyYAML`, dropped `vcrpy`, and moved `pytest`/`responses` to a `dev` extra
- Requires Python 3.11 or newer (was documented as 3.9)

## [0.9.0] - 2025-11-10

### Added (MVP Release - 70% Complete)

#### Phase 1-2: Setup and Foundation
- Project directory structure with `src/`, `tests/`, `specs/`
- Requirements.txt with core dependencies (requests, mwclient, gql, pypandoc, python-dotenv)
- Configuration management via `.env` file
- Comprehensive logging with CSV error reports
- Data models: WikiPage, ImageAsset, LinkReference, Checkpoint, MigrationReport
- Authentication manager with timeout detection (5-minute threshold)
- Storage manager for hierarchical file system organization

#### Phase 3: MediaWiki Export (User Story 1)
- **MediaWiki API Client** (`src/lib/mediawiki_client.py`)
  - Authentication with username/password
  - Support for MediaWiki 1.13.5+
  - List pages by namespace with pagination
  - Fetch page content, links, categories, images
  - Download image files with metadata
- **BFS Link Traversal** (`src/lib/link_traversal.py`)
  - Configurable link depth limiting
  - Cycle detection with visited page tracking
  - Link reference collection for relationship mapping
- **Image Processor** (`src/lib/image_processor.py`)
  - HTTP image download with streaming
  - Timeout handling and error recovery
  - Page-based image renaming pattern
- **Export CLI Script** (`export.py`)
  - Command-line argument parsing (12+ options)
  - Two export modes: namespace listing or BFS traversal
  - Checkpoint save/resume every 10 pages
  - Dry-run mode for preview
  - Progress logging and error tracking
  - Export metadata generation

#### Phase 4: Content Transformation (User Story 2)
- **Content Transformer** (`src/lib/content_transformer.py`)
  - Pandoc-based wikitext→markdown conversion
  - Internal link transformation `[[Page]]` → `[Page](/page)`
  - Image reference updating with renamed filenames
  - Category to tag mapping
  - URL-safe path normalization
- **Integration into Export Workflow**
  - Optional `--transform` flag for automatic conversion
  - Batch transformation support
  - Error handling for Pandoc failures

#### Phase 5: Wiki.js Import (User Story 3)
- **Wiki.js GraphQL Client** (`src/lib/wikijs_client.py`)
  - GraphQL API authentication with Bearer token
  - `pages.create` mutation for page creation
  - `pages.update` mutation for collision handling
  - Asset upload via REST multipart API
  - Page listing and path-based lookup
  - Asset folder management
- **Import CLI Script** (`import_wikijs.py`)
  - Command-line argument parsing (13+ options)
  - Import workflow: config → auth → load → import → upload
  - Collision strategies: skip (default) or update (--force)
  - Checkpoint save/resume every 10 pages
  - Dry-run mode for validation
  - Progress logging and migration report
  - Exit codes for success/failure tracking

### Technical Features
- **Authentication Management**
  - Automatic timeout detection (5 minutes)
  - Session reconnection for MediaWiki
  - API key management for Wiki.js
- **Checkpoint System**
  - JSON-based state persistence
  - Resume from interruption
  - Completed page tracking to avoid duplicates
- **Error Handling**
  - CSV error logging with timestamps
  - Exception catching with detailed messages
  - Graceful failure with partial success tracking
- **Progress Tracking**
  - Log every 10 pages processed
  - Success/failure/skipped counts
  - Duration and performance metrics

### Documentation
- Comprehensive README.md with quickstart
- Detailed quickstart guide (quickstart.md)
- Feature specification (spec.md)
- Implementation plan (plan.md)
- Research documentation (research.md)
- Data model definitions (data-model.md)
- Task breakdown with progress tracking (tasks.md)
- API contracts for MediaWiki and Wiki.js

### Project Structure
```
src/
├── export.py (500 lines)
├── import_wikijs.py (443 lines)
├── lib/
│   ├── mediawiki_client.py (375 lines)
│   ├── wikijs_client.py (456 lines)
│   ├── content_transformer.py (253 lines)
│   ├── image_processor.py (145 lines)
│   ├── link_traversal.py (145 lines)
│   ├── storage_manager.py (200+ lines)
│   ├── auth_manager.py (150+ lines)
│   ├── config.py (100+ lines)
│   └── logger.py (100+ lines)
└── models/
    ├── wiki_page.py
    ├── image_asset.py
    ├── link_reference.py
    ├── checkpoint.py
    └── migration_report.py
```

## Implementation Progress

### Completed (63/90 tasks)
- ✅ Phase 1: Setup (5/5 tasks)
- ✅ Phase 2: Foundational (9/9 tasks)
- ✅ Phase 3: Export (19/19 tasks)
- ✅ Phase 4: Transform (12/12 tasks)
- ✅ Phase 5: Import (18/18 tasks)

### Pending (27/90 tasks)
- ⏳ Phase 6: Verification (0/9 tasks)
- ⏳ Phase 7: Polish & Tests (0/18 tasks)

## [0.1.0] - 2025-11-10

### Added
- Initial project setup
- Specification documents
- Design planning

---

## Version History

- **0.9.0** - MVP Release: Complete migration workflow (export + transform + import)
- **0.1.0** - Initial planning and specification

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on how to contribute to this project.
