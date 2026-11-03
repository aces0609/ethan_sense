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

Companies are listed in `companies.yaml` (Lockheed Martin, Boeing, SpaceX, Anduril, Northrop Grumman,
L3Harris; Anduril is private, so it gets Form D filings and strict UEI matching). Edit that file to
add one.

## Setup

```bash
uv sync
cp .env.example .env     # then fill in EDGAR_USER_AGENT and SAM_GOV_API_KEY
uv run jupyter lab       # open notebooks/ and run 00 first, then the others
```

Or headless, in order (executed copies with outputs land in `data/executed/`, the committed
notebooks stay clean):

```bash
uv run python run_all.py          # all notebooks
uv run python run_all.py 00 02    # just those
PIPELINE_ONLY=lmt uv run python run_all.py 03     # one company in the SAM.gov notebook
```

`PIPELINE_AS_OF=YYYY-MM-DD` pins the as-of date (default today, UTC).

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
- **Not explained:** for Lockheed Martin USAspending gives about $459bn over five years against
  SAM.gov's $254bn. The notebooks report both; treat the SAM.gov figure as the better-checked one
  (it matches the agent's own run) until the gap is understood.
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
