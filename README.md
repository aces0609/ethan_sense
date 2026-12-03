# Government data notebooks

Jupyter notebooks that pre-pull public contracting and filing data from .gov sites and save it as
files. **No agents and no LLM**: plain HTTP calls to SEC EDGAR, USAspending, SAM.gov and the DoD
daily contract announcements, then flat tables you can load into anything. This is an orphan branch
of the primer agent repo (`main` has the agent that drafts company primers); it shares no history
with it and has no model keys.

| Notebook | Source | Key needed | Tables written (`data/silver/*.parquet`) |
|---|---|---|---|
| `00_setup` | USAspending, SEC tickers | no | `companies` (CIK, UEI set per company) |
| `01_edgar` | SEC EDGAR | `EDGAR_USER_AGENT` | `edgar_filings`, `edgar_facts`, `edgar_annual`, `edgar_quarterly`, `edgar_formd` |
| `02_usaspending` | USAspending | no | `usaspending_awards`, `usaspending_obligations` |
| `03_samgov` | SAM.gov Contract Awards API | `SAM_GOV_API_KEY` | `sam_actions`, `sam_agency_totals` (`sam_entities` if enabled) |
| `04_dod_announcements` | war.gov / defense.gov daily contracts | none (Firecrawl key only as a fallback) | `dod_announcements` |
| `05_manifest` | local | no | `data/manifest.json` (rows, size and age of every table) |

## base.env controls everything

`base.env` is the one file that drives every notebook, and it is committed (it holds no secrets;
API keys live in the gitignored `.env`). Precedence: shell environment, then `.env`, then `base.env`.

| Setting | What it does |
|---|---|
| `COMPANIES` | the companies, one per line: `Legal name \| ticker or private \| aliases` |
| `SOURCES` | which of `edgar,usaspending,samgov,dod` run_all.py pulls |
| `PIPELINE_ONLY` | limit a run to some company slugs (blank = all) |
| `AS_OF` | as-of date, `YYYY-MM-DD` (blank = today, UTC) |
| `WINDOW_YEARS` | rolling windows for obligations by agency, default `1,3,5` |
| `USASPENDING_AWARD_PAGES`, `DOD_DAYS`, `FORM_D_YEARS` | how much to pull from those sources |
| `SAM_GOV_DAILY_CAP`, `SAM_MAX_CALLS`, `SAM_PULL_ENTITIES`, `SAM_ENTITIES_PER_COMPANY` | SAM.gov quota and what to fetch |

Current companies: Lockheed Martin, Boeing, SpaceX, Anduril (private), Northrop Grumman, L3Harris.

## Add a company

```bash
uv run python add_company.py "General Dynamics"                 # unsure of the ticker: lists SEC matches, adds nothing
uv run python add_company.py "General Dynamics Corp" --ticker GD --dry-run   # checks only
uv run python add_company.py "General Dynamics Corp" --ticker GD --alias "General Dynamics" --run
uv run python add_company.py "Shield AI, Inc." --private --alias "Shield AI" --run   # no SEC filings
```

It checks that the ticker exists at the SEC, that USAspending knows the company under that name (and
prints the recipient UEIs it will use), then adds the line to `base.env`. `--run` pulls every source
for just that company; the other companies' rows in the tables are kept. You can also add a line to
`COMPANIES` by hand and run notebook 00 again.

## Standalone CSV notebooks

For self-contained SEC EDGAR and USAspending notebooks that write CSV files, see the
[`csv-notebooks`](https://github.com/aces0609/ethan_sense/tree/csv-notebooks) branch.

## Setup

```bash
uv sync
cp .env.example .env     # secrets only: EDGAR_USER_AGENT, SAM_GOV_API_KEY (more keys as _2, _3)
uv run jupyter lab       # open notebooks/ and run 00 first, then the others
```

Or headless, in order (executed copies with outputs land in `data/executed/`, the committed
notebooks stay clean):

```bash
uv run python run_all.py                       # the sources named in SOURCES, for all companies
uv run python run_all.py 00 02                 # just those notebooks
PIPELINE_ONLY=lmt uv run python run_all.py     # just one company (or set it in base.env)
```

## What lands where (all gitignored)

```
data/cache/{source}/     every API response, cached (1 day; SAM.gov 7 days), so reruns are free
data/raw/{source}/{company}/   exact responses worth keeping (EDGAR submissions and company facts)
data/raw/companies.json  the resolved companies, as-of date and UEI sets that notebooks 01-04 read
data/silver/*.parquet    the flat tables above
data/state/sam_quota_N.json   SAM.gov requests used per key per UTC day
data/executed/           notebooks run by run_all.py, with outputs
```

## SAM.gov quota

A SAM.gov API key whose owner has no SAM.gov role is limited to **10 requests a day** (1,000 with a
role; set `SAM_GOV_DAILY_CAP` to match). A page holds 100 contract actions, so a large contractor needs the
asynchronous extract: `format=json` and `emailId=No` together (either alone is a 400), a download link,
and a zip with one JSON file. That is about 3 to 4 requests per company. Notebook 03 pulls companies in
order, never uses a partial pull, and stops when every key is spent; the cache keeps what it got, so
run it again after 00:00 UTC. Extra keys in `SAM_GOV_API_KEY_2`, `_3` and so on are used once the one
before is spent. SAM.gov withholds DoD actions less than 90 days old.

## Checked against live data (2026-11-03)

- SAM.gov net obligations over five years, same rule as the agent's section 15: Lockheed Martin
  $253.9bn (36,965 actions), Anduril $4.66bn (1,220 actions).
- USAspending's totals for Boeing, Northrop Grumman, L3Harris, SpaceX and Anduril are within a few percent of the agent's earlier
  runs. USAspending leaves out other-transaction agreements, so its figures run lower than SAM.gov's
  (Anduril: $2.83bn against $4.66bn).
- **Fixed 2026-12-03:** `usaspending_obligations` used to count some Lockheed Martin awards twice
  ($467bn over five years against a correct $291bn). A parent UEI also matches its subsidiaries'
  awards, so related UEIs now always go in the same request (`request_groups`). Notebook 02 and the
  `csv-notebooks` USAspending notebook agree for all six companies. Of Lockheed's $291bn, $38bn is
  recipients outside the UEI list (Sikorsky $19bn), the likely reason it is above SAM.gov's $254bn
  (pulled by UEI, on an earlier date).
- EDGAR annual series are read from XBRL company facts (10-K, about a year long); a company with no 10-K
  yet (SpaceX) has none. For a 52/53-week filer a period end can fall a few days off the calendar year end.
- Form D full-text search finds filings that name Anduril; `issuer_match` marks the ones filed by the
  company itself (the hits found so far were investment vehicles named after it).

## Tests

```bash
uv run pytest      # offline: parsers, UEI matching, SAM.gov request handling
```

The agency labelling and net-obligation logic (`awards.py`) and the DoD announcement parser (`dod.py`)
are copied from the agent repo (`src/primer/sections/awards.py`, `src/primer/clients/dod_announcements.py`).
