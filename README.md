# MediaWiki to Wiki.js Migration Tool

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Wiki.js 2 & 3](https://img.shields.io/badge/Wiki.js-2.x%20%7C%203.x-success.svg)](https://js.wiki/)
[![Pandoc Required](https://img.shields.io/badge/requires-pandoc-orange.svg)](https://pandoc.org/)

Migrate a MediaWiki site to Wiki.js: pages, images, internal links and
categories. Supports **Wiki.js 2.x and Wiki.js 3.x**, is safe to run more than
once over the same export, and can import one section of a wiki at a time into
separate Wiki.js sites.

## Features

- **Three independent steps** — export, transform, import. Each can be re-run
  on its own, so a failure never forces you to start over.
- **Wiki.js 2 and 3** — the two expose different kinds of API; the version is
  detected automatically, or pinned with `WIKIJS_API_VERSION`.
- **Code blocks survive** — space-indented wikitext becomes a real code
  block, not a run of inline code spans full of non-breaking spaces
- **Galleries are kept** — the files inside a MediaWiki `<gallery>` become
  ordinary links, instead of being dropped with the tag Pandoc cannot read
- **Multi-site aware** — a Wiki.js 3 server hosting one site per hostname takes
  `--site-id` / `--site-hostname` to choose the destination.
- **Section selection** — import only the pages reachable from a hub page, or
  matching a tag, namespace, path or regular expression.
- **Repeatable and incremental** — unchanged pages are skipped on re-export
  (by MediaWiki revision) and on re-import (by content hash).
- **Resumable** — checkpoints for both export and import, kept separately.
- **Self-describing export** — every page carries YAML front matter and is
  indexed in `export_manifest.json`, so the directory can be committed to git
  and edited by hand.
- **Public and private wikis** — anonymous access, or login first for a
  read-protected wiki.
- **Dry-run everywhere**, CSV error logs and JSON reports.

## Requirements

- **Python** 3.11 or newer
- **Pandoc** — for the wikitext → markdown conversion (export/transform only)
- Network access to MediaWiki (export) and to Wiki.js (import)

### Install Pandoc

```bash
brew install pandoc                 # macOS
sudo apt-get install pandoc         # Debian/Ubuntu
```

Windows: https://pandoc.org/installing.html

## Installation

```bash
git clone https://github.com/giuliolibrando/mediawiki2wikijs.git
cd mediawiki2wikijs
uv sync                             # or: pip install -r requirements.txt
cp .env.example .env                # then edit .env
```

## Quick start

```bash
# 1. Export from MediaWiki (converts to markdown as it goes)
uv run python export.py

# 2. Check what would be imported
uv run python import_wikijs.py --dry-run

# 3. Import into Wiki.js
uv run python import_wikijs.py
```

The export lands in `EXPORT_DIR` (default `./export_output`):

```
export_output/
├── export_manifest.json        index: pages, images, revisions, import state
├── Main/
│   └── Anagrafe Studenti.md    YAML front matter + markdown
├── images/
│   └── stud-internazionali.jpg one copy per MediaWiki file
├── .checkpoint-export          resume state (one per operation)
├── .checkpoint-import
├── errors.csv
└── export_report.json
```

## The three steps

### `export.py` — MediaWiki → local files

Needs only the `MEDIAWIKI_*` settings.

```bash
uv run python export.py                                   # Main namespace
uv run python export.py --namespaces 0 10 14              # Main, Template, Category
uv run python export.py --start-page "Pagina principale" --max-depth 2
uv run python export.py --incremental                     # only what changed
uv run python export.py --resume                          # continue after a stop
uv run python export.py --no-transform                    # keep raw wikitext
uv run python export.py --dry-run
```

### `transform.py` — wikitext → Wiki.js markdown

Offline; needs only Pandoc. `export.py` already runs this as its last phase, so
reach for it to convert an export taken with `--no-transform`, to re-run the
conversion after exporting more pages (so more links resolve), or to convert an
export made by an older version of this tool.

```bash
uv run python transform.py                # everything still raw wikitext
uv run python transform.py --force        # re-convert everything
uv run python transform.py --limit 3      # try it on three pages first
uv run python transform.py --dry-run
```

### `import_wikijs.py` — local files → Wiki.js

Needs only the `WIKIJS_*` settings.

```bash
uv run python import_wikijs.py --dry-run
uv run python import_wikijs.py
uv run python import_wikijs.py --force         # overwrite unchanged pages too
uv run python import_wikijs.py --skip-existing # never touch existing pages
uv run python import_wikijs.py --resume
uv run python import_wikijs.py --images-only
```

Images are uploaded before the pages, so the links resolve as soon as a page
appears. A second import only pushes the pages whose content actually changed.

## Importing one section at a time

A MediaWiki often holds several independent bodies of documentation. Wiki.js 3
can serve one site per hostname, so each section can go to its own site.

On a multi-site Wiki.js 3 the API answers on **every** one of the server's
hostnames, so `WIKIJS_URL` may be any of them. What decides where the pages land
is the site id in the request, never the hostname in the URL — so always choose
it explicitly with `--site-id` or `--site-hostname`:

```bash
# Which sites exist, and what are their ids?
uv run python import_wikijs.py --list-sites

# Which pages would a section cover? (no connection to Wiki.js)
uv run python import_wikijs.py --filter-linked-from "Settore Basi Dati" --list-selection

# Import each section into its own site
uv run python import_wikijs.py \
    --filter-linked-from "Settore Basi Dati" \
    --site-hostname basidati.wiki.example.it

uv run python import_wikijs.py \
    --filter-linked-from "Settore WIFI" \
    --site-hostname wifi.wiki.example.it
```

Both forms are checked against the server: an id that is not a site is
refused, and so is a hostname no site is served on. That second check matters,
because Wiki.js does **not** answer an unknown hostname with an error - it
answers with the site that serves `*`, the server's catch-all. Without the
check a typo in `--site-hostname` would quietly import a whole section into
whichever wiki that is.

The same export can be imported into several sites, and each one is tracked
separately: the manifest records per site what it was last given, so a page
already updated in one site is still pending for the other.

`--filter-linked-from` walks the wiki's own links from a hub page, using the
link graph recorded in the manifest, so it works offline on an export you
already have. The other selectors:

| Option | Selects |
|---|---|
| `--filter-linked-from TITLE` | pages reachable from a hub page (repeatable) |
| `--filter-depth N` | how many link hops to follow (`-1` = unlimited) |
| `--filter-title TITLE` | one exact title (repeatable) |
| `--filter-title-regex REGEX` | titles matching a regular expression |
| `--filter-namespace NAME` | a whole namespace, e.g. `Help` |
| `--filter-tag TAG` | a tag / MediaWiki category |
| `--filter-path PREFIX` | a target path prefix |
| `--filter-list FILE` | titles listed in a file, one per line |
| `--exclude-title-regex REGEX` | drops matching pages afterwards |

Filters combine with OR; exclusions are applied last. Only the images used by
the selected pages are uploaded.

## Wiki.js 2 vs Wiki.js 3

The tool speaks both. The differences it handles for you:

Wiki.js 3.7 **dropped GraphQL altogether**: the backend is Fastify and every
operation is an HTTP route below `/_api`. The server publishes its own OpenAPI
document at `/_api/json`, with Swagger UI at `/_api`.

| | Wiki.js 2.x | Wiki.js 3.x |
|---|---|---|
| Kind of API | GraphQL | REST (OpenAPI 3.1) |
| Endpoint | `/graphql` | `/_api` |
| Credential | API key | **personal access token** |
| Create a page | `pages { create(...) }` | `POST /sites/{siteId}/pages` |
| Update a page | `pages { update(id: Int!, ...) }` | `PATCH /sites/{siteId}/pages/{pageId}` |
| Move a page | part of `update` | `PUT /sites/{siteId}/pages/{pageId}/path` |
| List pages | `pages { list { ... } }` | `GET /sites/{siteId}/pages` |
| Result shape | `responseResult { succeeded errorCode }` | `{ok, message, page}` |
| Page id | integer | UUID |
| Upload an asset | `POST /u` (multipart) | `POST /sites/{siteId}/assets` (raw body) |
| Asset folders | created explicitly | created from `folderPath` |
| Assets served at | `/<folder>/<file>` | `/_files/<folder>/<file>` |
| Sites | one per instance | several, chosen by `siteId` |

Pin the version with `WIKIJS_API_VERSION=2` or `3` if the probe guesses wrong.
`WIKIJS_GRAPHQL_PATH` and `WIKIJS_API_PATH` override a proxied endpoint.

### Wiki.js 3: use a personal access token, not an API key

Wiki.js 3 records an **author** on every page and asset it saves. An API key
acts for a group, which has no author, so a write made with one is refused:

```
401  Saving a page requires a logged in user. API keys act for groups rather
     than for a user, so they cannot be used for this — use a personal
     access token instead.
```

Reads (listing sites and pages) do work with an API key; creating a page or
uploading a file does not. Put a **personal access token** in
`WIKIJS_API_KEY`:

1. *Administration → Authentication* → enable personal access tokens.
2. *Account → Personal Access Tokens* → create one.
3. Grant the scopes `pages:write` and `assets:write` (`write` includes `read`).
   Add `profile:read` if you also want `--list-sites` to work from the token.
4. Copy it once — Wiki.js stores only its last characters.

The token acts as the user who made it, with that user's groups and page rules,
so the pages it writes are attributed to them.

**The two credentials reach disjoint parts of the API.** A token may write
pages and assets but not use an administrative route; an API key may list the
sites but not write. Being a general administrator does not change this: Wiki.js
refuses personal tokens on the administration area "whatever their scopes". So
`--list-sites` needs an API key, while the destination itself can be named with
a token: `GET /_api/sites/{idOrHostname}` is not an administrative route, so
`WIKIJS_SITE_ID`, `--site-id` and `--site-hostname` all work with one. Only
*listing* the sites to pick one does not.

### Wiki.js 2: API key permissions

Create the key under *Administration → API*. Its group needs:

- `read:pages`, `write:pages`, `manage:pages`
- `read:assets`, `write:assets`
- `read:system` (version probe) / `manage:system` (asset folders)

## Configuration

All settings live in `.env`; see [.env.example](.env.example) for the full,
commented list. The ones worth knowing:

| Variable | Default | Purpose |
|---|---|---|
| `MEDIAWIKI_URL` | — | Source wiki (export only) |
| `MEDIAWIKI_USERNAME` / `_PASSWORD` | empty | Required for a read-protected wiki |
| `MEDIAWIKI_NAMESPACES` | `0` | Namespaces to export by default |
| `WIKIJS_URL` | — | Target Wiki.js base URL |
| `WIKIJS_API_KEY` | — | Wiki.js 2 API key, or a Wiki.js 3 personal access token |
| `WIKIJS_API_VERSION` | `auto` | `auto`, `2` or `3` |
| `WIKIJS_SITE_ID` | empty | Wiki.js 3 destination site |
| `WIKIJS_GRAPHQL_PATH` | `/graphql` | Wiki.js 2: override a proxied endpoint |
| `WIKIJS_API_PATH` | `/_api` | Wiki.js 3: override a proxied endpoint |
| `WIKIJS_LOCALE` | `en` | Locale of the imported pages |
| `WIKIJS_PATH_PREFIX` | empty | Prefix for every page path |
| `WIKIJS_ASSET_FOLDER` | `mediawiki` | Asset folder for the images |
| `INCLUDE_NAMESPACE_IN_PATH` | `false` | Keep the namespace as a path segment |
| `EXPORT_DIR` | `./export_output` | Where the export lives |
| `CHECKPOINT_FREQUENCY` | `10` | Pages between checkpoints |
| `VERIFY_SSL` | `true` | `false` for self-signed certificates |
| `REQUEST_TIMEOUT` | `60` | Per-request timeout in seconds |

Every setting can be overridden per run on the command line; see `--help`.

## Front matter

Each exported page starts with its own metadata, so the export directory is
self-describing and survives hand editing:

```markdown
---
content_format: markdown
namespace: Main
revision_id: '787'
source_id: '42'
source_url: http://wiki.example.com/wiki/Anagrafe_Studenti
tags:
- basi-dati
title: Anagrafe Studenti
wikijs_path: anagrafe-studenti
---

Page content...
```

Edit `title`, `wikijs_path` or `tags` and the next import follows your change.
The front matter is stripped before the content is sent to Wiki.js.

## Project structure

```
export.py                 MediaWiki -> local files
transform.py              wikitext -> Wiki.js markdown (offline)
import_wikijs.py          local files -> Wiki.js
src/lib/
  config.py               settings from .env
  mediawiki_client.py     MediaWiki API (mwclient), legacy-version tolerant
  wikijs_client.py        Wiki.js 2 GraphQL + Wiki.js 3 REST clients, autodetected
  content_transformer.py  Pandoc conversion, link and image rewriting
  transform_runner.py     the transformation phase, shared by the two entry points
  selection.py            which pages take part in an import
  manifest.py             export_manifest.json
  frontmatter.py          YAML front matter
  storage_manager.py      directory layout, checkpoints
  image_processor.py      downloads, deterministic asset names
  link_traversal.py       BFS over wiki links
  slugify.py              paths and filenames
  logger.py               logging, CSV error log
src/models/               WikiPage, ImageAsset, Checkpoint, MigrationReport
tests/                    179 tests, no live server needed
```

## Tests

```bash
uv run pytest              # or: uv run pytest -v
```

The Wiki.js API is mocked, so the suite needs neither a MediaWiki nor a Wiki.js
instance. The content tests skip themselves when Pandoc is missing.

## Troubleshooting

**`readapidenied` from MediaWiki** — the wiki does not allow anonymous API
access. Set `MEDIAWIKI_USERNAME`/`MEDIAWIKI_PASSWORD`, or allow API reads on the
server with `$wgGroupPermissions['*']['read'] = true;` in `LocalSettings.php`
(on MediaWiki < 1.32 also check `$wgEnableAPI = true;`). The tool logs in before
its first query, which is what a read-protected wiki requires.

**`Saving a page requires a logged in user`** (Wiki.js 3, HTTP 401) — the
credential is an API key, and Wiki.js 3 needs a **personal access token** to
write. Reads succeed with either, so this shows up only once the import starts
writing. See [Wiki.js 3: use a personal access
token](#wikijs-3-use-a-personal-access-token-not-an-api-key).

**`Could not determine the Wiki.js API version`** — the tool probes
`GET /_api/sites` (Wiki.js 3) and then GraphQL on `/graphql` (Wiki.js 2). The
message lists what each endpoint answered. Check that the instance is running
and reachable at `WIKIJS_URL`; `GET <WIKIJS_URL>/_api/json` should return an
OpenAPI document on a 3.x server. Pin `WIKIJS_API_VERSION` if the probe is
guessing wrong.

**`Wiki.js rejected the credential`** — the key or token is wrong or expired,
or it lacks `pages:write` / `assets:write` (Wiki.js 3) or `write:pages` /
`write:assets` (Wiki.js 2).

**Tags are dropped or a tagged page fails** — writing tags needs the
`write:tags` permission in addition to `pages:write`. The tool omits the field
entirely for a page with no tags, so a token without it still imports.

**`.txt is a page extension on this site`** (Wiki.js 3) — Wiki.js reserves the
extensions listed in a site's *Page Extensions* for pages, so a file using one
cannot be uploaded as an attachment. The default list is `md, html, txt`, which
blocks every `.txt` attachment a MediaWiki export carries. Remove the clashing
extension in *Administration → (the site) → Generale → URL Handling → Page
Extensions* and re-run with `--images-only`. The import names every clashing
extension in one line at the end of the upload phase. The tool cannot change
the setting itself: it is an administrative route, and a personal access token
is refused on all of them.

**Wiki.js 3: every imported page looks blank** — Wiki.js 3 stores a page
twice, the source and the HTML it serves, and its markdown pipeline lives in
the frontend: the editor renders a page as it saves it and posts both halves.
A page written through the API has no editor behind it, so it arrives with an
empty render and shows nothing however correct its source is. The import
therefore asks the server to render each page it writes, which it does by
driving that same pipeline in a headless browser. That needs the **Puppeteer
extension**; without it the call answers 503, the import says so once and the
pages stay blank until each is opened and saved. `--skip-render` turns the
request off.

**Wiki.js 3: an uploaded image 404s at `/_files/...`** — that path is right;
Wiki.js resolves the site from the hostname and then judges the request against
`read:assets`, answering "not readable" as 404 so a URL cannot be used to probe
for files. If anonymous visitors get a 404 while signed-in ones see the image,
the guests group simply has no read access to that site — the same reason an
anonymous request for a page of it also 404s. Grant it in *Administration →
Groups* if the wiki is meant to be public.

**Wiki.js 3: `--list-sites` fails with a personal access token** — listing the
sites is an administrative route, closed to tokens whatever their scopes and
whatever the user's role. Read the site id from the admin area, or use an API
key for that one command.

**Wiki.js 3: pages land on the wrong site** — run `--list-sites` and pass
`--site-id` or `--site-hostname`. The API answers on every hostname of the
server, so `WIKIJS_URL` does not decide the destination: without an explicit
site the tool matches the URL's hostname and otherwise falls back to the first
enabled site, which it warns about.

**Two pages ended up with `-2` in their path** — MediaWiki capitalises only the
first letter of a title, so "Problematiche Spot" and "Problematiche spot" are
two different pages that reduce to one file name and one Wiki.js path. The
export keeps them apart by suffixing the second, and says so; the assignment is
recorded in the manifest and stays the same on later runs.

**`Pandoc is required`** — install Pandoc, or run `export.py --no-transform` and
convert later with `transform.py`.

**Internal links 404 in Wiki.js** — the target was not part of the export. The
transform reports the unresolved titles; export those pages too and re-run
`transform.py --force` so the links resolve.

**MediaWiki templates appear as `{{Template}}`** — Pandoc cannot expand
templates. The transform lists the ones it found so you can recreate them in
Wiki.js by hand.

**Images are missing** — images and documents are downloaded through the same
authenticated session as the API. Check `errors.csv`, and that the files are
local to the wiki (files on a remote repository such as Commons have no local
URL to download).

**Self-signed certificates** — `VERIFY_SSL=false` skips verification and allows
legacy TLS ciphers for old MediaWiki servers.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Please run `uv run pytest` before
opening a pull request.

## License

MIT — see [LICENSE](LICENSE).
