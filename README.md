# SEC EDGAR and USAspending to CSV

Two self-contained Jupyter notebooks that pull raw public data from .gov APIs and save it as CSV.
No agents, no LLM, no shared code: either notebook can be copied out and run on its own.

| Notebook | Key needed | CSV files (in `csv_output/`) |
|---|---|---|
| [edgar_to_csv.ipynb](edgar_to_csv.ipynb) | none, but SEC requires a contact in the User-Agent | `edgar_companies`, `edgar_filings`, `edgar_annual`, `edgar_quarterly`, `edgar_facts`, `edgar_formd`, `edgar_documents`, plus the filings themselves |
| [usaspending_to_csv.ipynb](usaspending_to_csv.ipynb) | none | `usaspending_recipients`, `usaspending_awards`, `usaspending_obligations` |

## Run

```bash
pip install -r requirements.txt
cp .env.example .env      # EDGAR only: put your name and email in EDGAR_USER_AGENT
jupyter lab               # open a notebook and run all cells
```

Companies and other settings are in the first code cell of each notebook. The defaults are Lockheed
Martin, Boeing, SpaceX, Anduril (private), Northrop Grumman and L3Harris.

## The filing documents

The EDGAR notebook also downloads the filings, with their exhibits (such as 8-K press releases) and
the images they show:

```
csv_output/filings/
  LMT/
    10-K/<filing date>_<accession number>/<files>
    10-Q/...
    8-K/...
    DEF 14A/...
  Anduril Industries, Inc/
    D (filed by others)/...
```

`edgar_documents.csv` lists every file with its type, path and SEC link. XBRL data files are left
out (their values are in `edgar_facts.csv`).

| Setting (first code cell) | Default |
|---|---|
| `DOWNLOAD_FILINGS` | `True` |
| `FILING_FORMS` | 10-K, 10-Q, 8-K, DEF 14A, S-1, 424B4, with amendments; `[]` means every form |
| `YEARS_BACK` | 5 |
| `MAX_PER_TYPE` | 0 (no limit); set 2 for a quick test |
| `INCLUDE_EXHIBITS` | `True` |

A full run with the defaults is about 360 filings for the six companies, likely 1 to 2 GB (estimated
from a small test, not run in full). Files already on disk are skipped, so a stopped run can be run
again.

## Add a company

- **EDGAR:** add its ticker to `TICKERS`, or its legal name to `PRIVATE_COMPANIES` if it has no SEC
  ticker (you get Form D search hits for it).
- **USAspending:** add `{"name": "Legal Name"}` to `COMPANIES`, with `"aliases"` for other names it
  receives awards under, and `"strict": True` for a private company. Then check
  `usaspending_recipients.csv` to see who was counted.

## Reading the numbers

- USAspending totals count contracts only, not other-transaction agreements.
- Searching a parent company's ID also counts its subsidiaries (`searched` is False for those in the
  recipients file; Sikorsky counts under Lockheed Martin). Related IDs are kept in one request so
  nothing is counted twice.
- `award_amount` is an award's amount to date, not the part inside a time window.
- EDGAR values are as each company tagged them. L3Harris tagged fiscal 2025 revenue as a three-month
  value, so it is missing from `edgar_annual` (the notebook warns); it is still in `edgar_facts`.
- Form D hits for a private company include investment vehicles named after it; see
  `filed_by_company`.

`csv_output/` and `.env` are gitignored.
