"""Onboard a company: check it, add it to base.env, optionally pull its data.

    uv run python add_company.py "Raytheon Technologies" --ticker RTX
    uv run python add_company.py "Shield AI, Inc." --private --alias "Shield AI"
    uv run python add_company.py "General Dynamics"            # suggests tickers, adds nothing
    uv run python add_company.py "Boeing" --ticker BA --dry-run # checks only

Checks before writing: the ticker exists at the SEC and its registered name matches; USAspending has
federal contract awards under the name (the UEIs that will be used are listed). The company line goes
into the COMPANIES block of base.env; `--run` then pulls every source for just that company.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import Any

import awards
import pipelines_common as pc


def format_line(name: str, ticker: str | None, aliases: list[str]) -> str:
    parts = [name, ticker.upper() if ticker else "private"]
    if aliases:
        parts.append(", ".join(aliases))
    return " | ".join(parts)


def insert_company_line(text: str, line: str) -> str:
    """`text` (base.env) with `line` added as the last entry of the COMPANIES block."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    start = next((i for i, l in enumerate(lines) if l.startswith('COMPANIES="')), None)
    if start is None:
        raise RuntimeError('base.env has no COMPANIES="..." block')
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == '"'), None)
    if end is None:
        raise RuntimeError("the COMPANIES block in base.env is not closed with a line holding a quote")
    lines.insert(end, line)
    return nl.join(lines)


def ticker_candidates(name: str, tickers: dict[str, Any], limit: int = 6) -> list[dict[str, str]]:
    """SEC registrants whose name equals, starts with or contains the company name."""
    me = pc.norm_company(name)
    scored = []
    for row in tickers.values():
        n = pc.norm_company(row["title"])
        if not me or me not in n:
            continue
        rank = 0 if n == me else 1 if n.startswith(me) else 2
        scored.append((rank, len(n), {"ticker": row["ticker"], "title": row["title"]}))
    return [c for _, _, c in sorted(scored, key=lambda t: (t[0], t[1]))][:limit]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", help="legal name, as SEC and USAspending know it")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--ticker", help="SEC ticker (a public company)")
    grp.add_argument("--private", action="store_true", help="no SEC registrant")
    ap.add_argument("--alias", action="append", default=[], help="everyday name (repeatable)")
    ap.add_argument("--dry-run", action="store_true", help="check only; do not change base.env")
    ap.add_argument("--force", action="store_true", help="add even if USAspending finds no awards")
    ap.add_argument("--run", action="store_true", help="then pull all sources for this company")
    args = ap.parse_args(argv)

    name = " ".join(args.name.split())
    existing = {c["slug"] for c in pc.load_companies()}

    if not args.ticker and not args.private:
        found = ticker_candidates(name, pc.edgar_json(pc.TICKERS_URL))
        print(f"No --ticker or --private given for {name!r}.")
        if found:
            print("SEC registrants with a similar name:")
            for c in found:
                print(f"  --ticker {c['ticker']:6} {c['title']}")
            print("Re-run with one of those, or with --private if the company has no SEC filings.")
        else:
            print("No SEC registrant found by that name: re-run with --private (or check the spelling).")
        return 2

    ticker = args.ticker.upper() if args.ticker else None
    slug = ticker.lower() if ticker else pc.slug(name)
    if slug in existing:
        print(f"{slug!r} is already in base.env.")
        return 1

    if ticker:
        hit = pc.resolve_ticker(ticker)
        if not hit:
            print(f"Ticker {ticker} is not in the SEC ticker file.")
            return 1
        print(f"SEC: {ticker} = {hit['title']} (CIK {hit['cik']})")
        if pc.norm_company(hit["title"]) != pc.norm_company(name):
            print(f"  note: the SEC name differs from {name!r}; the SEC name is the usual legal name.")

    as_of = pc.as_of()
    rows = pc.spending_by_award([name, *args.alias][:4], awards.window_start(as_of, 5), as_of, pages=1)
    ueis, uei_names = pc.resolve_uei_set(rows, name, strict=args.private)
    if ueis:
        print(f"USAspending: {len(ueis)} recipient UEIs match, for example:")
        for u in ueis[:5]:
            print(f"  {u}  {uei_names[u]}")
    else:
        print("USAspending: no federal contract awards found under that name in five years.")
        if not args.force:
            print("Check the spelling (use the legal name), add an --alias, or pass --force.")
            return 1

    line = format_line(name, ticker, args.alias)
    if args.dry_run:
        print(f"[dry run] would add to base.env: {line}")
        return 0

    path = pc.ROOT / "base.env"
    path.write_text(insert_company_line(path.read_text(encoding="utf-8"), line), encoding="utf-8", newline="")
    print(f"Added to base.env: {line}   (slug: {slug})")

    if args.run:
        # COMPANIES was loaded from base.env when this script started; drop it so the notebooks read
        # the file again and see the line just added
        env = {k: v for k, v in os.environ.items() if k != "COMPANIES"}
        env["PIPELINE_ONLY"] = slug
        print(f"Pulling every source for {slug} ...")
        return subprocess.call([sys.executable, str(pc.ROOT / "run_all.py")], env=env)
    print(f"Next: PIPELINE_ONLY={slug} uv run python run_all.py   (or open the notebooks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
