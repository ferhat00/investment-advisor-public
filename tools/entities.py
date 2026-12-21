#!/usr/bin/env python3
"""Entity resolver: which tickers name the same issuer, and what sits next to it.

Two tickers are the same issuer when
  1. they share a root on the same exchange, or one of them is bare (`ticker_root`: 'ENR' / 'ENR.DE',
     '3750HK' / '3750.HK', '0700.HK' / '700.HK'); a bare root is how this repo writes an IBKR
     contract symbol. '2015.T' (Tokyo) and '2015.HK' share a root but not an issuer; or
  2. both resolve to one entity in config/entities.json (BIDU / 9888.HK, NNND / 0700.HK).
     IBKR contract symbols are mapped to their Yahoo ticker first (tools/common.py IBKR_YAHOO).

One hop out ("related"): names in the same config/taxonomy.json cluster, and the peers that
config/peers.json lists for the name (or that list the name). Used by tools/prior_context.py.

CLI:
  python tools/entities.py resolve BIDU 9888.HK NNND        # entity, listings, themes, peers
  python tools/entities.py audit [--dir decisions]          # tickers in decisions/ grouped by entity
"""
import argparse
import functools
import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import IBKR_YAHOO, jprint, main_guard  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config")


def ticker_root(s):
    """'ENR.DE' -> 'ENR'; '3750HK' / '3750.HK' -> '3750'; '0700.HK' -> '700'; 'BRK-B' stays
    'BRK-B' (a share class is a different security). Upper-cased, '' for empty input."""
    t = str(s or "").strip().upper()
    if not t:
        return ""
    m = re.fullmatch(r"(\d+)\.?[A-Z]{1,3}", t)  # digit-only code + exchange (3750HK, 3750.HK)
    if m:
        return m.group(1).lstrip("0") or "0"
    if "." in t:
        head, tail = t.rsplit(".", 1)
        if head and re.fullmatch(r"[A-Z]{1,3}", tail):
            t = head
    return t.lstrip("0") or "0" if t.isdigit() else t


def _norm(t):
    return str(t or "").strip().upper()


def _suffix(t):
    """Exchange suffix: 'HK' for 9888.HK and 9888HK, '' for BIDU."""
    t = _norm(t)
    m = re.fullmatch(r"\d+\.?([A-Z]{1,3})", t)
    if m:
        return m.group(1)
    if "." in t:
        tail = t.rsplit(".", 1)[1]
        return tail if re.fullmatch(r"[A-Z]{1,3}", tail) else ""
    return ""


def _load(name):
    path = os.path.join(CONFIG, name)
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


@functools.lru_cache(maxsize=1)
def registry():
    """{'entities': {...}, 'index': {TICKER: entity id}, 'roots': {root: {suffix: entity id}}}
    from config/entities.json. A (root, suffix) pair claimed by two entities is dropped (ambiguous)."""
    ents = (_load("entities.json").get("entities") or {})
    index, roots, clash = {}, {}, set()
    for eid, e in ents.items():
        for t in list(e.get("listings") or []) + list(e.get("aliases") or []):
            index[_norm(t)] = eid
            key = (ticker_root(t), _suffix(t))
            if roots.get(key, eid) != eid:
                clash.add(key)
            roots.setdefault(key, eid)
    for key in clash:
        roots.pop(key, None)
    by_root = {}
    for (r, sfx), eid in roots.items():
        by_root.setdefault(r, {})[sfx] = eid
    return {"entities": ents, "index": index, "roots": by_root}


def resolve(t):
    """Entity id from config/entities.json, or None. Tries the ticker, its IBKR->Yahoo mapping,
    then its root on the same exchange suffix ('9888HK' finds Baidu via 9888.HK) or, for a bare
    root ('9888'), the one entity that owns that root. '2015.T' does not find Li Auto (2015.HK)."""
    t = _norm(t)
    if not t or t == "BOOK":
        return None
    reg = registry()
    cands = [c for c in (t, _norm(IBKR_YAHOO.get(t, ""))) if c]
    for cand in cands:
        if cand in reg["index"]:
            return reg["index"][cand]
    for cand in cands:
        by_sfx = reg["roots"].get(ticker_root(cand)) or {}
        sfx = _suffix(cand)
        if sfx in by_sfx:
            return by_sfx[sfx]
        if not sfx and len(set(by_sfx.values())) == 1:
            return next(iter(by_sfx.values()))
    return None


def same_entity(a, b):
    """True when two tickers denote the same issuer: the same root on the same exchange (or one of
    them bare, which is how this repo writes an IBKR symbol: ENR / ENR.DE), or one registered
    entity (BIDU / 9888.HK). '2015.T' and '2015.HK' share a root but not an issuer. BOOK never
    matches anything."""
    ra, rb = ticker_root(a), ticker_root(b)
    if not ra or not rb or "BOOK" in (ra, rb):
        return False
    sa, sb = _suffix(a), _suffix(b)
    if ra == rb and (sa == sb or not sa or not sb):
        return True
    ea = resolve(a)
    return ea is not None and ea == resolve(b)


def listings(t):
    """Every listing of the issuer (registered entity), else just [t] upper-cased."""
    eid = resolve(t)
    if eid is None:
        return [_norm(t)] if _norm(t) else []
    return [_norm(x) for x in registry()["entities"][eid].get("listings") or []]


def ads_ratio(t):
    """Ordinary shares per ADS for an American listing in the registry, else None."""
    eid = resolve(t)
    if eid is None:
        return None
    ratios = {_norm(k): v for k, v in (registry()["entities"][eid].get("ads_ratio") or {}).items()}
    return ratios.get(_norm(t))


@functools.lru_cache(maxsize=1)
def _clusters():
    tax = _load("taxonomy.json")
    return dict(((tax.get("clusters") or {}).get("members") or {}))


@functools.lru_cache(maxsize=1)
def _peers():
    return dict(_load("peers.json").get("names") or {})


def _member_tickers(k):
    """A taxonomy member key is an IBKR symbol; return it and its Yahoo ticker."""
    return [x for x in {_norm(k), _norm(IBKR_YAHOO.get(k, ""))} if x]


def themes(t):
    """taxonomy.json clusters the issuer belongs to (sorted)."""
    return sorted({c for k, c in _clusters().items() if any(same_entity(t, m) for m in _member_tickers(k))})


def peers(t):
    """peers.json peers of the issuer, plus names that list it as a peer (sorted, upper)."""
    out = set()
    for name, row in _peers().items():
        ps = [_norm(p) for p in (row or {}).get("peers") or []]
        if same_entity(name, t):
            out.update(ps)
        elif any(same_entity(p, t) for p in ps):
            out.add(_norm(name))
    keep = []
    for x in sorted(out):   # one ticker per issuer (BABA and 9988.HK are one peer)
        if not same_entity(x, t) and not any(same_entity(x, k) for k in keep):
            keep.append(x)
    return keep


def related(t):
    """{ticker: reason} one hop out: same-cluster members ('theme:<cluster>') and peers ('peer')."""
    out = {}
    for th in themes(t):
        for k, c in _clusters().items():
            if c == th:
                tk = _norm(IBKR_YAHOO.get(k, k))
                if not same_entity(tk, t):
                    out.setdefault(tk, f"theme:{th}")
    for p in peers(t):
        out.setdefault(p, "peer")
    return out


def related_match(tokens, t, rel=None):
    """The reason a decision whose Ticker(s) are `tokens` is related to `t` (not the same issuer),
    or None. Pass `rel` (from related(t)) when calling in a loop."""
    rel = related(t) if rel is None else rel
    for tok in tokens:
        if not tok or same_entity(tok, t):
            continue
        for r, why in rel.items():
            if same_entity(tok, r):
                return f"{tok}: {why}"
    return None


def describe(t):
    return {"ticker": _norm(t), "entity": resolve(t), "listings": listings(t), "ads_ratio": ads_ratio(t),
            "themes": themes(t), "peers": peers(t)}


def audit(ddir):
    """Tickers used in decisions/*.md grouped by issuer: groups with more than one spelling (so a
    reviewer sees what is merged) and the tickers with no theme and no peers (no one-hop context)."""
    toks = set()
    for f in glob.glob(os.path.join(ddir, "DEC-*.md")):
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                if ln.startswith("- Ticker"):
                    toks.update(_norm(x) for x in re.split(r"[,;/\s]+", re.sub(r"\([^)]*\)", "", ln.split(":", 1)[1])) if x)
    toks.discard("BOOK")
    groups = []
    for t in sorted(toks):
        g = next((g for g in groups if same_entity(g[0], t)), None)
        if g is None:
            groups.append([t])
        else:
            g.append(t)
    return {"tickers": len(toks), "issuers": len(groups),
            "merged": [{"entity": resolve(g[0]), "tickers": g} for g in groups if len(g) > 1],
            "no_context": sorted(g[0] for g in groups if not themes(g[0]) and not peers(g[0]))}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("resolve", help="entity, listings, themes and peers of each ticker")
    p.add_argument("tickers", nargs="+")
    p = sub.add_parser("audit", help="decision tickers grouped by issuer")
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    a = ap.parse_args()
    if a.cmd == "resolve":
        jprint([describe(t) for t in a.tickers])
    else:
        jprint(audit(a.dir))


if __name__ == "__main__":
    main_guard(main)
