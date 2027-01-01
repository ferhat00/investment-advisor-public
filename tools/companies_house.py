"""Companies House (UK registry) profile, filings, officers and charges.

Needs a FREE API key (register at developer.company-information.service.gov.uk, create a live
application, copy its REST key) in COMPANIES_HOUSE_API_KEY. Without it the tool reports a plain
n/a and exits 0: an unconfigured optional source is not a data gap. Rate limit is 600 requests per
5 minutes per key; calls are paced at 0.6s and cached a day.

Forensic flags read off the register: overdue accounts or confirmation statement, insolvency
history, director churn (resignations in the last 12 months), charges created in the last year.

Ticker -> company number: config/uk_identifiers.json, else a name search matched against the
Yahoo company name (method and matched name are reported).

CLI:
  python companies_house.py profile GSK.L [--number 03888792] [--name "GSK plc"]
"""
import base64
import os
import sys
import urllib.parse

import pandas as pd

from common import (http_json, jprint, load_config_json, main_guard, norm_company, safe,
                    venue_suffix, yahoo_name)

API = "https://api.company-information.service.gov.uk"
SOURCE = "Companies House"
_TTL = 24 * 3600
NO_KEY = ("n/a (manual — set COMPANIES_HOUSE_API_KEY; free key at "
          "developer.company-information.service.gov.uk)")
NOT_UK = "n/a — not a UK listing (Companies House covers UK-registered companies)"


def auth_header(key):
    return {"Authorization": "Basic " + base64.b64encode(f"{key}:".encode()).decode()}


def _getter(key, fetch):
    if fetch:
        return fetch
    hdr = auth_header(key)
    return lambda path: http_json(API + path, "ch", ttl=_TTL, headers=hdr, pace=0.6)


def _get_or_empty(get, path):
    """404 on officers/charges just means none on file."""
    try:
        return get(path)
    except ValueError as e:
        if "HTTP 404" in str(e):
            return {}
        raise


def resolve(ticker, name, get):
    pinned = (load_config_json("uk_identifiers.json").get(str(ticker).upper()) or {}).get("company_number")
    if pinned:
        return {"company_number": pinned, "match_method": "config/uk_identifiers.json", "matched_name": None}
    if not name:
        return {"company_number": None, "match_method": None,
                "note": "no company name to search (pass --name or pin company_number in config/uk_identifiers.json)"}
    res = get("/search/companies?" + urllib.parse.urlencode({"q": name, "items_per_page": 20}))
    items = [i for i in (res or {}).get("items") or [] if i.get("company_number")]
    target = norm_company(name)
    active = [i for i in items if i.get("company_status") == "active"]
    exact = [i for i in active if norm_company(i.get("title")) == target]
    if len(exact) == 1:
        i = exact[0]
        return {"company_number": i["company_number"], "match_method": "name_exact", "matched_name": i.get("title")}
    plcs = [i for i in (exact or active) if "PLC" in str(i.get("title", "")).upper()
            and set(target) <= set(norm_company(i.get("title")))]
    if len(plcs) == 1:
        i = plcs[0]
        return {"company_number": i["company_number"], "match_method": "name_plc", "matched_name": i.get("title")}
    return {"company_number": None, "match_method": "ambiguous" if items else "no_match",
            "candidates": [{"title": i.get("title"), "company_number": i.get("company_number"),
                            "status": i.get("company_status")} for i in (exact or active or items)[:8]]}


def _within(d, days, now):
    try:
        return (now - pd.Timestamp(d)).days <= days
    except Exception:
        return False


def profile(ticker, number=None, name=None, fetch=None, name_fn=yahoo_name, asof=None):
    # `applicable` / `configured` are real answers, so run_pack grades these short outputs `ok`
    # rather than `empty`: a non-UK name or an unset optional key is not a data gap.
    out = {"ticker": ticker, "source": SOURCE}
    if venue_suffix(ticker) != "L" and not number:
        out.update({"applicable": False, "status": NOT_UK})
        return out
    key = os.environ.get("COMPANIES_HOUSE_API_KEY")
    if not key and fetch is None:
        out.update({"applicable": True, "configured": False, "status": NO_KEY})
        return out
    out.update({"applicable": True, "configured": True})
    get = _getter(key, fetch)
    errors = []
    if number:
        m = {"company_number": number, "match_method": "explicit_number", "matched_name": None}
    else:
        if name is None and name_fn is not None:
            name = name_fn(ticker)
        m = safe(lambda: resolve(ticker, name, get), "resolve", errors) or {"company_number": None}
    out.update({"query_name": name, **m})
    n = m.get("company_number")
    if not n:
        out["status"] = "degraded" if errors else (
            "n/a (manual: name did not resolve to one company; pin company_number in config/uk_identifiers.json)")
        out["errors"] = errors
        return out
    now = pd.Timestamp(asof) if asof else pd.Timestamp.today().normalize()
    out["source_url"] = f"https://find-and-update.company-information.service.gov.uk/company/{n}"
    p = safe(lambda: get(f"/company/{n}"), "profile", errors) or {}
    acc, cs = p.get("accounts") or {}, p.get("confirmation_statement") or {}
    out["profile"] = {
        "company_name": p.get("company_name"), "company_status": p.get("company_status"),
        "type": p.get("type"), "incorporated": p.get("date_of_creation"), "sic_codes": p.get("sic_codes"),
        "accounts_next_due": acc.get("next_due"), "accounts_overdue": acc.get("overdue"),
        "last_accounts_made_up_to": (acc.get("last_accounts") or {}).get("made_up_to"),
        "confirmation_next_due": cs.get("next_due"), "confirmation_overdue": cs.get("overdue"),
        "has_insolvency_history": p.get("has_insolvency_history"), "has_charges": p.get("has_charges"),
    }
    fh = safe(lambda: _get_or_empty(get, f"/company/{n}/filing-history?items_per_page=25"), "filings", errors) or {}
    out["recent_filings"] = [{"date": f.get("date"), "category": f.get("category"), "type": f.get("type"),
                              "description": f.get("description")} for f in (fh.get("items") or [])[:8]]
    of = safe(lambda: _get_or_empty(get, f"/company/{n}/officers?items_per_page=100"), "officers", errors) or {}
    offs = of.get("items") or []
    out["officers"] = {
        "active": of.get("active_count"), "resigned_total": of.get("resigned_count"),
        "appointed_12m": sum(1 for o in offs if _within(o.get("appointed_on"), 365, now)),
        "resigned_12m": sum(1 for o in offs if _within(o.get("resigned_on"), 365, now)),
    }
    ch = safe(lambda: _get_or_empty(get, f"/company/{n}/charges"), "charges", errors) or {}
    items = ch.get("items") or []
    total, sat = ch.get("total_count"), ch.get("satisfied_count")
    out["charges"] = {
        "total": total, "satisfied": sat,
        "outstanding": (total - sat - (ch.get("part_satisfied_count") or 0)) if None not in (total, sat) else None,
        "created_12m": sum(1 for c in items if _within(c.get("created_on"), 365, now)),
    }
    flags = []
    if out["profile"]["accounts_overdue"]:
        flags.append("accounts overdue at Companies House")
    if out["profile"]["confirmation_overdue"]:
        flags.append("confirmation statement overdue")
    if out["profile"]["has_insolvency_history"]:
        flags.append("insolvency history on the register")
    if out["officers"]["resigned_12m"] >= 3:
        flags.append(f"director churn: {out['officers']['resigned_12m']} resignations in 12 months")
    if out["charges"]["created_12m"]:
        flags.append(f"{out['charges']['created_12m']} new charge(s) registered in 12 months")
    out["flags"] = flags
    out["errors"] = errors
    if errors:
        out["status"] = "degraded"
    return out


def _opt(args, flag):
    return args[args.index(flag) + 1] if flag in args else None


def main():
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == "profile":
        jprint(profile(args[0], number=_opt(args, "--number"), name=_opt(args, "--name")))
    else:
        raise ValueError(f"unknown command {cmd!r}; use profile")


if __name__ == "__main__":
    main_guard(main)
