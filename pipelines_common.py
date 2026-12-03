"""Shared fetch code for the data-pipeline notebooks: no agents, no LLM, only .gov APIs.

Ported from the primer agent repo (src/primer/clients/*), trimmed of its evidence store and run log.
Every network call goes through `request`, which retries transient failures, and every JSON
response is cached on disk for the day (SAM.gov: 7 days), so rerunning a notebook costs nothing.

Layout of what gets written (all under data/, which is gitignored):
    data/cache/{namespace}/{hash}.json     response cache
    data/raw/{source}/{company}/{name}.json   exact responses a notebook wants to keep
    data/silver/{table}.parquet            flat tables
    data/state/sam_quota_{n}.json          SAM.gov requests used per key per UTC day
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import pandas as pd
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
# Precedence: shell environment > extra env file > .env (secrets) > base.env (settings).
# load_dotenv never overrides what is already set, so the highest-priority file loads first.
load_dotenv(ROOT / ".env")
if os.environ.get("PIPELINES_ENV_FILE"):  # an extra env file, for example another checkout's
    load_dotenv(os.environ["PIPELINES_ENV_FILE"])
load_dotenv(ROOT / "base.env")
DATA = Path(os.environ.get("PIPELINE_DATA_DIR") or ROOT / "data")


# ---- settings (base.env) -----------------------------------------------------------------------


def setting(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return default if v is None or not v.strip() else v.strip()


def setting_int(name: str, default: int) -> int:
    return int(setting(name, str(default)))


def setting_bool(name: str, default: bool = False) -> bool:
    return setting(name, "true" if default else "false").lower() in ("1", "true", "yes", "on")


def setting_list(name: str, default: str = "") -> list[str]:
    return [p.strip() for p in setting(name, default).split(",") if p.strip()]


def window_years() -> tuple[int, ...]:
    """WINDOW_YEARS from base.env, for example (1, 3, 5)."""
    return tuple(sorted({int(y) for y in setting_list("WINDOW_YEARS", "1,3,5")}))


def as_of() -> date:
    """AS_OF from base.env (YYYY-MM-DD), or today in UTC."""
    v = setting("AS_OF")
    return date.fromisoformat(v) if v else datetime.now(timezone.utc).date()


def sources() -> set[str]:
    """SOURCES from base.env: which of edgar, usaspending, samgov, dod run_all.py pulls."""
    return set(setting_list("SOURCES", "edgar,usaspending,samgov,dod"))


# ---- paths, files, companies -----------------------------------------------------------------


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def parse_companies(text: str) -> list[dict[str, Any]]:
    """COMPANIES lines 'Legal name | ticker or private | alias, alias' as dicts with a `slug` (the
    lower-case ticker, or the name slug for a private company)."""
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        name = parts[0]
        kind = parts[1] if len(parts) > 1 else ""
        private = kind.lower() in ("", "private")
        out.append(
            {
                "name": name,
                "ticker": None if private else kind.upper(),
                "private": private,
                "aliases": [a.strip() for a in parts[2].split(",") if a.strip()] if len(parts) > 2 else [],
                "slug": slug(name) if private else kind.lower(),
            }
        )
    return out


def load_companies() -> list[dict[str, Any]]:
    """Every company in base.env COMPANIES."""
    companies = parse_companies(os.environ.get("COMPANIES", ""))
    if not companies:
        raise RuntimeError("COMPANIES is empty in base.env: add one with add_company.py")
    return companies


def only_slugs() -> list[str]:
    return [s.lower() for s in setting_list("PIPELINE_ONLY")]


def selected(companies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The companies PIPELINE_ONLY names (all when it is blank); an unknown slug is an error."""
    only = only_slugs()
    if not only:
        return companies
    known = {c["slug"] for c in companies}
    missing = [s for s in only if s not in known]
    if missing:
        raise RuntimeError(f"PIPELINE_ONLY names unknown companies {missing}; known: {sorted(known)}")
    return [c for c in companies if c["slug"] in only]


def raw_path(source: str, company: str, name: str) -> Path:
    p = DATA / "raw" / source / company / name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def save_json(path: Path, obj: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, default=str), encoding="utf-8")
    return path


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def save_table(
    df: pd.DataFrame, name: str, replace: list[str] | None = None, key: str = "company"
) -> Path:
    """data/silver/{name}.parquet; an empty frame still writes so the manifest can report 0 rows.
    With `replace` (company slugs), rows of other companies already in the table are kept and only
    those companies are replaced, so a run limited by PIPELINE_ONLY does not wipe the others."""
    p = DATA / "silver" / f"{name}.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    if replace is not None and p.exists():
        old = pd.read_parquet(p)
        if key in old.columns and len(old):
            old = old[~old[key].isin(replace)]
            df = pd.concat([old, df], ignore_index=True) if len(df) else old
    df.to_parquet(p, index=False)
    return p


def load_table(name: str) -> pd.DataFrame:
    return pd.read_parquet(DATA / "silver" / f"{name}.parquet")


# ---- http with retries and an on-disk cache ----------------------------------------------------


class DiskCache:
    def __init__(self, namespace: str, ttl_days: float = 1.0) -> None:
        self.dir = DATA / "cache" / namespace
        self.ttl = ttl_days * 86400

    def get_or_fetch(self, key: str, fetch: Callable[[], Any]) -> Any:
        p = self.dir / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        if p.exists() and time.time() - p.stat().st_mtime < self.ttl:
            return json.loads(p.read_text(encoding="utf-8"))
        value = fetch()
        self.dir.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(value), encoding="utf-8")
        return value


RETRIES = 5
BACKOFF_S = (2.0, 6.0, 15.0, 30.0)
_last_call: dict[str, float] = {}


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    timeout: float = 120.0,
    min_interval: float = 0.0,
    raise_for: bool = True,
) -> httpx.Response:
    """One HTTP call, retried on a 5xx, a 429 or a transport error. A 4xx other than 429 raises at
    once (the caller's error). With raise_for=False any final response is returned as is (SAM.gov's
    429 carries the time the quota returns)."""
    host = httpx.URL(url).host
    last: Exception | None = None
    for attempt in range(RETRIES):
        wait = min_interval - (time.monotonic() - _last_call.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last_call[host] = time.monotonic()
        try:
            r = httpx.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                timeout=timeout,
                follow_redirects=True,
            )
        except httpx.TransportError as e:
            last = e
        else:
            if not raise_for:
                return r
            if r.status_code < 400:
                return r
            if r.status_code != 429 and r.status_code < 500:
                r.raise_for_status()
            last = httpx.HTTPStatusError(f"{r.status_code} for {url}", request=r.request, response=r)
        if attempt < RETRIES - 1:
            time.sleep(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)])
    assert last is not None
    raise last


def today() -> str:
    return date.today().isoformat()


# ---- EDGAR ---------------------------------------------------------------------------------------

EDGAR_CACHE = DiskCache("edgar", ttl_days=1)
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
FULLTEXT_URL = "https://efts.sec.gov/LATEST/search-index"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{accn_nodash}/{doc}"


def pad_cik(cik: str | int) -> str:
    return str(int(cik)).zfill(10)


def edgar_json(url: str, params: dict[str, Any] | None = None) -> Any:
    """SEC fair access: a descriptive User-Agent with a contact, and at most 10 requests a second."""
    ua = os.environ.get("EDGAR_USER_AGENT", "")
    if "@" not in ua:
        raise RuntimeError("Set EDGAR_USER_AGENT in .env to 'Your Name your.email@example.com'")

    def fetch() -> Any:
        try:
            r = request(
                "GET", url, headers={"User-Agent": ua}, params=params, min_interval=0.15
            )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 403:
                raise RuntimeError(f"EDGAR 403 for {url}: check EDGAR_USER_AGENT and request rate") from e
            raise
        return r.json()

    return EDGAR_CACHE.get_or_fetch(f"{url}?{json.dumps(params or {}, sort_keys=True)}|{today()}", fetch)


def resolve_ticker(ticker: str) -> dict[str, Any] | None:
    for row in edgar_json(TICKERS_URL).values():
        if row["ticker"].upper() == ticker.upper():
            return {"cik": pad_cik(row["cik_str"]), "title": row["title"], "ticker": row["ticker"]}
    return None


def submissions(cik: str) -> dict[str, Any]:
    return edgar_json(SUBMISSIONS_URL.format(cik=pad_cik(cik)))


def companyfacts(cik: str) -> dict[str, Any]:
    return edgar_json(COMPANYFACTS_URL.format(cik=pad_cik(cik)))


def filings_table(cik: str, sub: dict[str, Any]) -> pd.DataFrame:
    """Every filing in the submissions JSON (the recent block plus the older-filings files)."""
    blocks = [sub.get("filings", {}).get("recent", {})]
    for f in sub.get("filings", {}).get("files", []) or []:
        blocks.append(edgar_json(f"https://data.sec.gov/submissions/{f['name']}"))
    rows = []
    for b in blocks:
        n = len(b.get("accessionNumber", []))
        for i in range(n):
            acc = b["accessionNumber"][i]
            doc = b.get("primaryDocument", [""] * n)[i]
            rows.append(
                {
                    "cik": pad_cik(cik),
                    "accession": acc,
                    "form": b["form"][i],
                    "filing_date": b["filingDate"][i],
                    "report_date": b.get("reportDate", [""] * n)[i],
                    "primary_document": doc,
                    "description": b.get("primaryDocDescription", [""] * n)[i],
                    "url": ARCHIVE_URL.format(
                        cik_int=int(cik), accn_nodash=acc.replace("-", ""), doc=doc
                    ),
                }
            )
    return pd.DataFrame(rows)


def facts_table(cik: str, cf: dict[str, Any]) -> pd.DataFrame:
    """Every XBRL fact in companyfacts as one row."""
    rows = []
    for taxonomy, concepts in (cf.get("facts") or {}).items():
        for tag, body in concepts.items():
            for unit, vals in (body.get("units") or {}).items():
                for v in vals:
                    rows.append(
                        {
                            "cik": pad_cik(cik),
                            "taxonomy": taxonomy,
                            "tag": tag,
                            "label": body.get("label"),
                            "unit": unit,
                            "start": v.get("start"),
                            "end": v.get("end"),
                            "value": v.get("val"),
                            "accession": v.get("accn"),
                            "fiscal_year": v.get("fy"),
                            "fiscal_period": v.get("fp"),
                            "form": v.get("form"),
                            "filed": v.get("filed"),
                        }
                    )
    return pd.DataFrame(rows)


METRIC_TAGS: dict[str, tuple[str, list[str]]] = {
    # metric: (kind, us-gaap tags in order of preference); flow = duration, instant = balance sheet
    "revenue": (
        "flow",
        ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"],
    ),
    "net_income": ("flow", ["NetIncomeLoss", "ProfitLoss"]),
    "operating_income": ("flow", ["OperatingIncomeLoss"]),
    "operating_cash_flow": ("flow", ["NetCashProvidedByUsedInOperatingActivities"]),
    "capex": ("flow", ["PaymentsToAcquirePropertyPlantAndEquipment"]),
    "total_assets": ("instant", ["Assets"]),
    "total_liabilities": ("instant", ["Liabilities"]),
    "equity": ("instant", ["StockholdersEquity"]),
    "cash": ("instant", ["CashAndCashEquivalentsAtCarryingValue"]),
}


def metric_series(facts: pd.DataFrame, annual: bool) -> pd.DataFrame:
    """Annual (10-K, ~1-year durations) or quarterly (10-Q, ~3-month durations) values per period end
    for the common metrics. For each metric the first tag with data wins per period; a period seen in
    several filings keeps the most recently filed value."""
    if facts.empty:
        return pd.DataFrame(columns=["metric", "end", "value", "tag", "form", "filed"])
    f = facts[(facts.taxonomy == "us-gaap") & (facts.unit == "USD")].copy()
    f["days"] = (pd.to_datetime(f["end"]) - pd.to_datetime(f["start"])).dt.days
    forms = ("10-K", "10-K/A") if annual else ("10-Q", "10-Q/A")
    f = f[f.form.isin(forms)]
    lo, hi = (350, 380) if annual else (75, 105)
    out = []
    for metric, (kind, tags) in METRIC_TAGS.items():
        for rank, tag in enumerate(tags):
            sub = f[f.tag == tag]
            sub = sub[sub.days.between(lo, hi)] if kind == "flow" else sub[sub.start.isna()]
            if sub.empty:
                continue
            sub = sub.sort_values("filed").drop_duplicates("end", keep="last")
            out.append(
                sub.assign(metric=metric, rank=rank)[
                    ["metric", "end", "value", "tag", "form", "filed", "rank"]
                ]
            )
    if not out:
        return pd.DataFrame(columns=["metric", "end", "value", "tag", "form", "filed"])
    res = pd.concat(out)
    res = res.sort_values(["metric", "end", "rank"]).drop_duplicates(["metric", "end"], keep="first")
    return res.drop(columns="rank").sort_values(["metric", "end"]).reset_index(drop=True)


def search_name(name: str) -> str:
    """The name to search for: without a trailing legal suffix, because full-text search for
    "Anduril Industries, Inc." finds nothing where "Anduril Industries" finds the filings."""
    return re.sub(r",?\s+(inc|corp|corporation|co|llc|ltd|limited)\.?$", "", name.strip(), flags=re.I)


def fulltext_hits(
    query: str,
    forms: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    issuer: str | None = None,
) -> pd.DataFrame:
    """EDGAR full-text search hits (used for Form D filings of a company with no 10-K). With `issuer`
    (the company's legal name), `issuer_match` marks hits whose filer is that company: investment
    vehicles named after it (SPVs) match the search but are not its own raise."""
    params: dict[str, Any] = {"q": f'"{query}"'}
    if forms:
        params["forms"] = ",".join(forms)
    if start or end:
        params["dateRange"] = "custom"
        params["startdt"] = (start or date(2001, 1, 1)).isoformat()
        params["enddt"] = (end or date.today()).isoformat()
    hits = (edgar_json(FULLTEXT_URL, params).get("hits") or {}).get("hits") or []
    me = norm_company(issuer) if issuer else None
    rows = []
    for h in hits:
        s = h.get("_source", {})
        names = [re.sub(r"\s*\(CIK[^)]*\)\s*$", "", n).strip() for n in (s.get("display_names") or [])]
        rows.append(
            {
                "adsh": s.get("adsh"),
                "form": s.get("form") or s.get("file_type"),
                "file_date": s.get("file_date"),
                "period_ending": s.get("period_ending"),
                "names": "; ".join(names),
                "ciks": ",".join(s.get("ciks") or []),
                "issuer_match": bool(me) and any(norm_company(n) == me for n in names),
            }
        )
    return pd.DataFrame(rows)


# ---- USAspending (no key) --------------------------------------------------------------------------

USA_CACHE = DiskCache("usaspending", ttl_days=1)
USA_API = "https://api.usaspending.gov/api/v2"
CONTRACT_TYPES = ["A", "B", "C", "D"]  # BPA call, purchase order, delivery order, definitive contract
MAX_TERMS = 8  # recipient identifiers per award search (long lists tend to fail)
MAX_OR = 20  # most identifiers one totals request accepts (24 gets a 503)
AWARD_FIELDS = [
    "Award ID",
    "Recipient Name",
    "Recipient UEI",
    "Start Date",
    "End Date",
    "Award Amount",
    "Description",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Contract Award Type",
    "NAICS",
    "PSC",
    "generated_internal_id",
    "Last Modified Date",
]


def usa_post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    def fetch() -> Any:
        return request("POST", f"{USA_API}{path}", json_body=body).json()

    return USA_CACHE.get_or_fetch(f"POST {path} {json.dumps(body, sort_keys=True)}|{today()}", fetch)


def spending_by_award(
    terms: list[str], start: date, end: date, pages: int = 1, limit: int = 100
) -> list[dict[str, Any]]:
    """Prime contract awards with activity in [start, end] for recipients matching the search terms
    (names or UEIs), largest first. Terms go out MAX_TERMS at a time and the rows are merged by
    award, then ranked again by amount."""
    merged: dict[str, dict[str, Any]] = {}
    for i in range(0, len(terms), MAX_TERMS):
        chunk = terms[i : i + MAX_TERMS]
        for page in range(1, pages + 1):
            body = {
                "filters": {
                    "recipient_search_text": chunk,
                    "time_period": [{"start_date": start.isoformat(), "end_date": end.isoformat()}],
                    "award_type_codes": CONTRACT_TYPES,
                },
                "fields": AWARD_FIELDS,
                "limit": limit,
                "page": page,
                "sort": "Award Amount",
                "order": "desc",
                "subawards": False,
            }
            resp = usa_post("/search/spending_by_award/", body)
            rows = resp.get("results") or []
            for r in rows:
                merged.setdefault(r.get("generated_internal_id") or r.get("Award ID"), r)
            if len(rows) < limit or not (resp.get("page_metadata") or {}).get("hasNext"):
                break
    return sorted(merged.values(), key=lambda r: -(r.get("Award Amount") or 0))


def usa_category(name: str, terms: list[str], start: date, end: date) -> list[dict[str, Any]]:
    """Every page of USAspending's totals by `name` (awarding_subagency, recipient) for one request.
    The endpoint answers a limit over 100 with a 422."""
    rows: list[dict[str, Any]] = []
    page = 1
    while True:
        body = {
            "filters": {
                "recipient_search_text": terms,
                "time_period": [{"start_date": start.isoformat(), "end_date": end.isoformat()}],
                "award_type_codes": CONTRACT_TYPES,
            },
            "limit": 100,
            "page": page,
        }
        resp = usa_post(f"/search/spending_by_category/{name}/", body)
        rows += resp.get("results") or []
        if not (resp.get("page_metadata") or {}).get("hasNext"):
            return rows
        page += 1


def request_groups(ueis: list[str], start: date, end: date) -> list[list[str]]:
    """UEIs split into requests of at most MAX_OR so that no transaction can match two of them.

    A UEI matches its own awards and those of subsidiaries that report it as parent, so a parent
    and its subsidiaries have to go in the same request before the results can be added up;
    otherwise the same dollars count twice.
    """
    if len(ueis) <= MAX_OR:
        return [list(ueis)]
    reach: dict[str, dict[str, float]] = {}  # searched UEI -> {recipient UEI: amount}
    for u in ueis:
        reach[u] = {}
        for r in usa_category("recipient", [u], start, end):
            reach[u][str(r.get("uei"))] = reach[u].get(str(r.get("uei")), 0.0) + float(r.get("amount") or 0)
    keep = list(ueis)
    for u in ueis:  # drop a UEI when another one already brings in all of its money
        if set(reach[u]) <= {u} and any(
            p != u and u in reach[p] and abs(reach[p][u] - reach[u].get(u, 0.0)) < 1 for p in keep
        ):
            keep.remove(u)
    families = [{u} for u in keep]
    for parent in keep:
        for child in reach[parent]:
            if child != parent and child in keep:
                a = next(f for f in families if parent in f)
                b = next(f for f in families if child in f)
                if a is not b:
                    a |= b
                    families.remove(b)
    groups: list[list[str]] = [[]]
    for f in sorted(families, key=len, reverse=True):
        if len(f) > MAX_OR:
            raise RuntimeError(f"{len(f)} related UEIs do not fit in one USAspending request")
        home = next((g for g in groups if len(g) + len(f) <= MAX_OR), None)
        if home is None:
            groups.append([])
            home = groups[-1]
        home.extend(sorted(f))
    return groups


def obligations_by_agency(ueis: list[str], start: date, end: date) -> list[dict[str, Any]]:
    """Net obligations by awarding sub-agency for transactions dated in [start, end], summed over
    the requests from `request_groups`."""
    totals: dict[str, float] = {}
    for group in request_groups(ueis, start, end):
        for r in usa_category("awarding_subagency", group, start, end):
            totals[str(r.get("name"))] = totals.get(str(r.get("name")), 0.0) + float(r.get("amount") or 0)
    return [{"agency": k, "amount": v} for k, v in sorted(totals.items(), key=lambda kv: -kv[1])]


_SUFFIX = re.compile(
    r"\b(corp|corporation|inc|incorporated|co|company|ltd|plc|holdings?|group|limited|sa|nv|ag|se)\b\.?",
    re.I,
)


def norm_company(name: str) -> str:
    s = re.sub(r"^\s*the\s+", "", name.lower())
    s = _SUFFIX.sub("", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def resolve_uei_set(
    rows: list[dict[str, Any]], legal_name: str, strict: bool = False
) -> tuple[list[str], dict[str, str]]:
    """UEIs whose recipient name normalises to the company name, starts with it, or looks like a
    subsidiary (the first word of the company name leads the recipient name). `strict` (a private
    company) drops the first-word rule: a shared first word is as likely to be another company."""
    me = norm_company(legal_name)
    first = me.split()[0] if me else ""
    ueis: dict[str, float] = {}
    names: dict[str, str] = {}
    for r in rows:
        uei = (r.get("Recipient UEI") or "").strip()
        name = r.get("Recipient Name") or ""
        if not uei:
            continue
        n = norm_company(name)
        keep = bool(n) and (
            n == me or n.startswith(me + " ") or (not strict and bool(first) and n.split()[0] == first)
        )
        if not keep:
            continue
        ueis[uei] = ueis.get(uei, 0.0) + float(r.get("Award Amount") or 0)
        names.setdefault(uei, name)
    ordered = [u for u, _ in sorted(ueis.items(), key=lambda kv: -kv[1])]
    return ordered, {u: names[u] for u in ordered}


# ---- SAM.gov (key; a small daily quota per key) ----------------------------------------------------

SAM_CACHE = DiskCache("samgov", ttl_days=7)
SAM_AWARDS_URL = "https://api.sam.gov/contract-awards/v1/search"
SAM_ENTITY_URL = "https://api.sam.gov/entity-information/v3/entities"
AWARD_SECTIONS = "contractId,coreData,awardDetails"
PAGE = 100


class SamQuotaError(RuntimeError):
    def __init__(self, message: str, next_access: str | None = None) -> None:
        super().__init__(message)
        self.next_access = next_access


def sam_keys() -> list[str]:
    """SAM_GOV_API_KEY, SAM_GOV_API_KEY_2, _3 ...: each is used once the one before it is spent."""
    keys = [os.environ.get("SAM_GOV_API_KEY", "")]
    n = 2
    while os.environ.get(f"SAM_GOV_API_KEY_{n}"):
        keys.append(os.environ[f"SAM_GOV_API_KEY_{n}"])
        n += 1
    return [k for k in keys if k]


def sam_cap() -> int:
    """Requests per key per day: 10 for a key with no SAM.gov role, 1,000 with one."""
    return setting_int("SAM_GOV_DAILY_CAP", 10)


def _quota_file(i: int) -> Path:
    p = DATA / "state" / f"sam_quota_{i + 1}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def sam_used(i: int) -> int:
    p = _quota_file(i)
    day = datetime.now(timezone.utc).date().isoformat()  # SAM.gov resets at 00:00 UTC
    return json.loads(p.read_text()).get(day, 0) if p.exists() else 0


def sam_remaining() -> list[int]:
    """Requests left today for each key."""
    return [max(0, sam_cap() - sam_used(i)) for i in range(len(sam_keys()))]


def _sam_spend(i: int, n: int = 1) -> None:
    day = datetime.now(timezone.utc).date().isoformat()
    _quota_file(i).write_text(json.dumps({day: sam_used(i) + n}))


class SamClient:
    """SAM.gov requests with per-key daily counting and hand-over to the next key."""

    def __init__(self) -> None:
        self.keys = sam_keys()
        if not self.keys:
            raise RuntimeError("Set SAM_GOV_API_KEY in .env")
        self.active = 0
        while self.active < len(self.keys) - 1 and sam_used(self.active) >= sam_cap():
            self.active += 1

    @property
    def key(self) -> str:
        return self.keys[self.active]

    def remaining(self) -> int:
        """Requests left on this key and the ones after it."""
        return sum(sam_remaining()[self.active :])

    def call(self, url: str, params: dict[str, Any]) -> httpx.Response:
        while True:
            if sam_used(self.active) >= sam_cap():
                if self.active + 1 < len(self.keys):
                    self.active += 1
                    continue
                raise SamQuotaError(f"SAM.gov: the {sam_cap()}-request daily cap is used on every key")
            _sam_spend(self.active)
            r = request("GET", url, params={**params, "api_key": self.key}, raise_for=False)
            if r.status_code == 429:
                if self.active + 1 < len(self.keys):
                    self.active += 1
                    continue
                try:
                    nxt = r.json().get("nextAccessTime")
                except ValueError:
                    nxt = None
                raise SamQuotaError(
                    "SAM.gov 429: the daily quota is spent" + (f" (works again {nxt})" if nxt else ""), nxt
                )
            if r.status_code >= 500:
                time.sleep(5)
                continue
            r.raise_for_status()
            return r

    def get_json(self, url: str, params: dict[str, Any]) -> Any:
        return SAM_CACHE.get_or_fetch(
            f"{url}?{json.dumps(params, sort_keys=True)}", lambda: self.call(url, params).json()
        )

    # -- entities -----------------------------------------------------------------------------

    def entity(self, uei: str) -> dict[str, Any] | None:
        """The registration for one UEI (one request), or None when SAM.gov has no active one."""
        resp = self.get_json(
            SAM_ENTITY_URL, {"ueiSAM": uei, "registrationStatus": "A", "page": 0, "size": 10}
        )
        data = resp.get("entityData") or []
        return data[0] if data else None

    # -- contract awards ----------------------------------------------------------------------

    @staticmethod
    def award_params(ueis: list[str], start: date, end: date) -> dict[str, Any]:
        return {
            "awardeeUniqueEntityId": "~".join(ueis[:100]),  # ~ is the API's OR, 100 at most
            "dateSigned": f"[{start.strftime('%m/%d/%Y')},{end.strftime('%m/%d/%Y')}]",
        }

    def awards_page(self, ueis: list[str], start: date, end: date, page: int = 0) -> dict[str, Any]:
        params = self.award_params(ueis, start, end)
        params.update({"limit": PAGE, "offset": page, "includeSections": AWARD_SECTIONS})
        return self.get_json(SAM_AWARDS_URL, params)

    def pull_awards(
        self, ueis: list[str], start: date, end: date, max_calls: int = 8, polls: int = 3, wait: float = 20.0
    ) -> dict[str, Any]:
        """Every contract action signed in [start, end] for the UEIs, or an exception: never a partial
        list (it would give wrong totals). One probe page reads totalRecords; when the pages fit in
        `max_calls` and the quota they are fetched one by one, otherwise the asynchronous extract is
        requested. Returns {records, total, method}."""
        probe = self.awards_page(ueis, start, end, 0)
        total = int(probe.get("totalRecords") or 0)
        records = list(probe.get("awardSummary") or [])
        pages = -(-total // PAGE)
        if total <= len(records):
            return {"records": records, "total": total, "method": "pages"}
        if pages <= min(max_calls, self.remaining() + 1):
            for page in range(1, pages):
                records.extend(self.awards_page(ueis, start, end, page).get("awardSummary") or [])
            if len(records) < total:
                raise RuntimeError(f"SAM.gov returned {len(records)} of {total} actions")
            return {"records": records, "total": total, "method": "pages"}
        records = self._extract(ueis, start, end, polls, wait)
        if len(records) < total:
            raise RuntimeError(f"SAM.gov extract held {len(records)} of {total} actions")
        return {"records": records, "total": total, "method": "extract"}

    def _extract(self, ueis: list[str], start: date, end: date, polls: int, wait: float) -> list[dict[str, Any]]:
        """The asynchronous extract. `format=json` and `emailId=No` must be sent together (either alone
        is a 400; Yes would email the link). The answer carries a presignedUrl; the file is a zip with
        one JSON file {awardSummary: [...]}, ready within a minute or so. Cached whole for 7 days."""
        params = self.award_params(ueis, start, end)
        params.update({"format": "json", "emailId": "No", "includeSections": AWARD_SECTIONS})

        def fetch() -> dict[str, Any]:
            first = self.call(SAM_AWARDS_URL, params).json()
            url = str(first.get("presignedUrl") or "")
            if not url:
                raise RuntimeError(f"SAM.gov extract gave no download link: {first}")
            url = url.replace("REPLACE_WITH_API_KEY", self.key)
            for i in range(polls):
                time.sleep(wait * (i + 1))
                if sam_used(self.active) >= sam_cap():
                    raise SamQuotaError("SAM.gov: no request left to download the extract")
                _sam_spend(self.active)
                r = request("GET", url, raise_for=False)
                if r.status_code == 429:
                    raise SamQuotaError("SAM.gov 429 while downloading the extract")
                if r.status_code == 200:
                    raw = r.content
                    try:
                        if raw[:2] == b"PK":
                            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                                raw = z.read(z.namelist()[0])
                        body = json.loads(raw)
                    except (ValueError, zipfile.BadZipFile, IndexError):
                        continue
                    if isinstance(body, dict) and "awardSummary" in body:
                        return {"awardSummary": body["awardSummary"]}
            raise RuntimeError("SAM.gov extract file was not ready after the polls")

        key = f"extract:{SAM_AWARDS_URL}?{json.dumps(params, sort_keys=True)}"
        return list(SAM_CACHE.get_or_fetch(key, fetch).get("awardSummary") or [])


# ---- DoD contract announcements (defense.gov / war.gov) ----------------------------------------------

DOD_CACHE = DiskCache("dod", ttl_days=1)
DOD_LISTING = "https://www.war.gov/News/Contracts/"
_LINK_MD = re.compile(r"\[\s*(Contracts?\s+[Ff]or[^\]]{4,40})\]\((https?://[^)\s]+/Contracts?/Article/\d+[^)\s]*)\)")
_LINK_HTML = re.compile(
    r'href="(https?://[^"]+/Contracts?/Article/\d+[^"]*)"[^>]*>\s*(?:<[^>]+>\s*)*(Contracts?\s+[Ff]or[^<]{4,40})',
)


def dod_fetch(url: str, as_text: bool = False) -> str:
    """A page as markdown/HTML text: direct first, then Firecrawl's plain scrape endpoint (the site
    refuses most scripted clients). No Firecrawl agent is used. `as_text` turns HTML into paragraphs
    of plain text (for an announcement page); the listing is kept as HTML for its link attributes."""

    def fetch() -> str:
        try:
            r = request(
                "GET", url, headers={"User-Agent": "Mozilla/5.0 (research; contact via repo)"}, timeout=60
            )
            if r.status_code == 200 and "Contracts" in r.text:
                return html_to_text(r.text) if as_text and "<html" in r.text[:2000].lower() else r.text
        except httpx.HTTPError:
            pass
        key = os.environ.get("FIRECRAWL_API_KEY")
        if not key:
            raise RuntimeError(f"{url} refused a direct request and FIRECRAWL_API_KEY is not set")
        r = request(
            "POST",
            "https://api.firecrawl.dev/v1/scrape",
            headers={"Authorization": f"Bearer {key}"},
            json_body={"url": url, "formats": ["markdown"]},
        )
        return (r.json().get("data") or {}).get("markdown") or ""

    return DOD_CACHE.get_or_fetch(f"{url}|{as_text}|{today()}", fetch)


_LINK_ATTR = re.compile(
    r'article-title="([^"]+)"[^>]*?article-url="(https?://[^"]+/Contracts?/Article/\d+[^"]*)"', re.S
)


def html_to_text(html: str) -> str:
    """Page HTML as paragraphs of plain text (what the announcement parser reads). Only the article
    body is kept when the page has one."""
    import html as _html

    m = re.search(r'<div[^>]*class="[^"]*\b(?:body|article-body|dnn-body)\b[^"]*"[^>]*>(.*)', html, re.S)
    body = m.group(1) if m else html
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", body)
    body = re.sub(r"(?i)</p>|<br\s*/?>|</h\d>|</div>", "\n\n", body)
    body = re.sub(r"<[^>]+>", "", body)
    body = _html.unescape(body).replace("\xa0", " ")
    body = re.sub(r"[ \t]+\n", "\n", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def dod_listing_links(text: str) -> list[tuple[str, str]]:
    """(title, url) for each 'Contracts for <date>' link on a listing page (markdown or HTML)."""
    out = [(t.strip(), u) for t, u in _LINK_MD.findall(text)]
    out += [(t.strip(), u) for u, t in _LINK_HTML.findall(text)]
    out += [(t.strip(), u) for t, u in _LINK_ATTR.findall(text)]
    seen, uniq = set(), []
    for t, u in out:
        if u not in seen:
            seen.add(u)
            uniq.append((t, u))
    return uniq


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


import awards  # noqa: E402  (after the settings are loaded)

awards.WINDOWS = window_years()
