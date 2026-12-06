# Public JSON Schemas

JSON Schema (draft 2020-12) definitions for the static data files that [moleculelineage.com](https://moleculelineage.com) publishes with each release. Each data file is generated deterministically from the federal source editions named in `site.json`, and every fact inside it carries its source locator (`source@edition/file:row`).

| Schema | Data file | Describes |
| --- | --- | --- |
| [`site.schema.json`](site.schema.json) | `site.json` | Release-wide metadata: per-source as-of dates, maximum source age, RxNorm version, operator, credits, indexing flags, and which data blocks were built. |
| [`names.schema.json`](names.schema.json) | `names.json`, `az/<letter>.json` | Compact search and A–Z index rows: `n` name, `k` kind (ingredient, brand, synonym, salt, HCPCS code, application number), `i` ingredient slug, `f` family. |
| [`screener.schema.json`](screener.schema.json) | `screener.json` | Cross-catalog screener rows (listed endpoints, Paragraph IV, shortage, spend summaries) plus the recent release differences shown on `/changes/`. |
| [`ingredient.schema.json`](ingredient.schema.json) | `ingredients/<slug>.json` | One active ingredient: key facts, Part D groups, product versions, timeline, price blocks, shortages, and block status. |
| [`family.schema.json`](family.schema.json) | `families/<ingredient>/<family>.json` | One product family: FDA products, application events, patents, presentations, unresolved packages, NADAC, shortages, and Part D rows. |
| [`chart.schema.json`](chart.schema.json) | `chart/<ingredient>/<family>.json` | Price history charts: one panel per product and pricing unit over a shared time domain. |
| [`package.schema.json`](package.schema.json) | `packages/<labeler segment>.json` | Package (NDC) listings grouped by labeler segment. |
| [`audit-sample.schema.json`](audit-sample.schema.json) | `audit-sample.json` | Published NDC-11 benchmarks and synthetic, non-PHI sample claims used by `/audit/`. |
| [`defs.schema.json`](defs.schema.json) | — | Shared definitions (`$defs`) referenced by the schemas above: dates, typed and literal values, provenance (`prov`) citations, shortage rows, Part D cells and groups, block status, and coverage rows. |

Figures are kept as the federal file prints them; they are not summed or adjusted across sources. FDA Purple Book biologic rows appear on web pages for viewing only and are excluded from bulk exports.

Validate a file with any draft 2020-12 validator, for example:

```sh
uvx check-jsonschema --schemafile schemas/site.schema.json site.json
```
