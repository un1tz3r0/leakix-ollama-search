# Changelog

## 2026-06-08

### Added
- `5_proxy.py`: aiohttp web server that mimics Ollama's HTTP API and
  routes generation to public hosts discovered by the scan. Loads
  `scan-results.jsonl` and exposes only models present on at least
  `--min-hosts` replicas. `/api/tags`, `/api/show`, `/api/ps`,
  `/api/version`, `/v1/models` are answered from the cache;
  `/api/generate`, `/api/chat`, `/api/embed`/`/api/embeddings`,
  `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings` are
  forwarded to a randomly chosen upstream from the model's host list,
  with a configurable first-byte timeout that triggers retry against a
  different host. State-mutating endpoints (`pull`, `push`, `copy`,
  `create`, `delete`, blob upload/exists) return 403. Empty-prompt
  generate / empty-messages chat are intercepted as load operations:
  they set a server-wide loaded-model variable and synthesize a
  success response without contacting any upstream, so `/api/ps`
  reports the currently loaded model.

### Fixed
- `/api/tags` and `/api/ps` now emit a synthetic 64-char SHA-256 digest
  (derived from the model name) instead of an empty string. The Ollama
  CLI truncates digests with `digest[:12]` when rendering `ollama ls` /
  `ollama ps` and panicked client-side on the empty value (the crash
  surfaced only on the client, with nothing logged by the proxy).

## 2026-05-28

### Added
- `4_figures.py`: new script that renders publication-grade PNG figures
  (bar charts + tables) from a scan-results JSONL. Two outputs per
  category — `{family,quant,params,context}_{bars,table}.png` — sized for
  embedding in Medium/Substack/blog articles. Bars via matplotlib;
  tables via great-tables (Selenium + headless Chrome).
- `--theme {dark,light}` on both `3_report.py` and `4_figures.py`. HTML
  defaults to dark (matches the existing report look); figures default
  to light (black-on-white, suited to article embedding). The HTML
  palette was factored into a `_PALETTES` dict so the same vars drive
  both themes.
- Deps: `matplotlib`, `great-tables`, `pandas`, `selenium`.

### Changed
- Click-to-reveal only on bucket-table rows. Removed the mouseenter /
  mouseleave preview and the IntersectionObserver auto-peek; the hint
  text reads "Click a row to expand fine-grained values."
- Main models table: dropped the "Click any column header to sort…"
  hint and added a "Show N more rows with < THRESHOLD installs" button
  at the bottom. Default threshold is 20; configurable via
  `3_report.py --install-threshold`.
- HTML report header: moved the six totals (Unique models, Models w/
  info, Hosts w/ list, Hosts w/ ps, Install events, Run events) out of
  the title bar and into a card-styled stats panel with larger numbers
  and uppercase labels. The header now shows source file, generation
  timestamp, and an optional `--repo-url` link.
- Added `solarized-light` to the theme choices on `3_report.py
  --theme`.

### Added
- `3_report.py --param-bins-per-decade {1,2,4,5,10}` and
  `--context-bins-per-octave {1,2,4}`: control histogram granularity for the
  HTML report's parameter-size and context-window bucket tables. Default
  `2/decade` for params and `4/octave` for context — the latter places 40K
  on a real bucket edge so unusual values like `40000` slot in cleanly.
- `report_html.make_param_buckets()` / `make_context_buckets()`: generate
  log-spaced bucket tuples with edges snapped to round numbers (e.g.
  `40K, 48K, 56K, 64K` for 4/octave around 32K).

### Changed
- Renamed all aggregation table titles from `Hosts by …` to
  `Installed models by …`. The bar widths count install events
  (model×host pairs), not distinct hosts, so the new wording is accurate.
- `_fmt_context`: now formats non-exact-multiple values with two decimals
  (e.g. `40000 → 39.06K`) instead of falling back to raw integer strings.
- Consolidated the duplicate `_fmt_context` in `3_report.py` to re-export
  the one in `report_html.py`.

## 2026-05-27

### Added
- `report_html.py`: self-contained HTML report renderer with no build step
  (CDN-free, all CSS/JS inlined). Dark modern theme.
- `3_report.py --html <path>`: optional flag that writes the HTML report
  alongside the existing terminal output / `--export` JSONL.
- Sortable per-model table with FLIP-animated row reshuffle on column sort.
- Histogram-style bucket tables for parameter size and context window:
  coarse range rows that expand to fine-grained values on click (locked
  toggle), hover (transient preview), or once when scrolling into view
  (auto-peek).
- Inline proportional bars in aggregation tables to give a histogram feel.
