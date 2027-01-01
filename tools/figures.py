"""Labelled figures: every amount carries its currency and what it is per, so a mixed ratio cannot be computed.

Yahoo quotes a price in the venue's currency (sometimes in pence) and per LISTED unit (an ADS may be
several ordinary shares), next to statements in the company's reporting currency and per ORDINARY share.
Dividing one by the other without converting gives a multiple that is wrong by an exchange rate, by 100,
or by the ADS ratio. This module is the one place that puts them on one basis:

  f = figures.load("BIDU")
  f.price                     Amount(62.15, "USD", "listed unit")
  f.price / f.eps             MixedFigures: USD per listed unit over CNY per ordinary share
  f.price_reporting           the price in CNY per ordinary share, comparable with any per-share value
  f.ev_ebitda()               EV and EBITDA both in CNY

  python figures.py show <TICKER>                  the labels, the conversion used, and every gap
  python figures.py compare <TICKER> [<TICKER>...] vendor multiples beside the labelled ones

The reporting currency is the code Yahoo attaches to each statement value (tools/yahoo_urllib.py keeps it as
`statementCurrency`). The ADS ratio is config/entities.json's.
Nothing is assumed: an unknown currency, rate or share basis raises Unlabelled with the reason.
"""
import argparse
import math
from dataclasses import dataclass, field

import common
import entities
from common import jprint, main_guard, rnd

COMPANY, ORDINARY, LISTED = "company", "ordinary share", "listed unit"


class MixedFigures(ValueError):
    """Two amounts in different currencies, or per different things, met in one sum or ratio."""


class Unlabelled(ValueError):
    """A label that a conversion needs is not known."""


@dataclass(frozen=True)
class Amount:
    value: float
    ccy: str
    per: str = COMPANY

    def _same(self, other, what):
        if not isinstance(other, Amount):
            raise MixedFigures(f"{what} needs two labelled amounts, got {other!r}")
        if (self.ccy, self.per) != (other.ccy, other.per):
            raise MixedFigures(f"cannot {what} {self.ccy} per {self.per} and {other.ccy} per {other.per}")

    def __add__(self, other):
        self._same(other, "add")
        return Amount(self.value + other.value, self.ccy, self.per)

    def __sub__(self, other):
        self._same(other, "subtract")
        return Amount(self.value - other.value, self.ccy, self.per)

    def __truediv__(self, other):
        self._same(other, "divide")
        return self.value / other.value

    def times(self, k, ccy=None, per=None):
        """The one way to change a label: multiply by a stated rate or share count."""
        return Amount(self.value * k, ccy or self.ccy, per or self.per)


def share_basis(ticker, quote_ccy, reporting_ccy):
    """(ordinary shares per listed unit or None, where it came from).

    The vendor gives no field for this, so a US listing that reports in another currency is either in the registry or
    refused: it may be an ADS of any number of shares. A home listing trades the ordinary share itself."""
    ratio = entities.ads_ratio(ticker)
    if ratio:
        return float(ratio), "config/entities.json"
    if common.venue_suffix(ticker):
        return 1.0, "home listing"
    if quote_ccy == reporting_ccy:
        return 1.0, "assumed: US listing that reports in USD (an ADS of a USD reporter must be in config/entities.json)"
    return None, f"{ticker} may be an ADS: add its ads_ratio to config/entities.json, or value the home listing"


@dataclass
class Facts:
    ticker: str
    quote_ccy: str = None          # major unit: GBP for a line quoted in pence
    quoted_in: str = None          # as the venue prints it: GBp
    reporting_ccy: str = None
    price: Amount = None           # per listed unit, major quote currency
    shares: float = None           # ordinary shares
    per_unit: float = None         # ordinary shares per listed unit
    per_unit_source: str = None
    fx: float = None               # reporting currency per one unit of quote currency
    items: dict = field(default_factory=dict)      # statement totals, all in reporting_ccy
    gaps: list = field(default_factory=list)

    @property
    def price_scale(self):
        """Factor from the major-unit quoted price to reporting currency per ordinary share."""
        missing = [n for n, v in (("quote currency", self.quote_ccy), ("reporting currency", self.reporting_ccy)) if not v] \
            or [n for n, v in (("exchange rate", self.fx), ("share basis", self.per_unit)) if not v]
        if missing:
            raise Unlabelled(f"{self.ticker}: {', '.join(missing)} unknown, so price and statements cannot be compared"
                             + (f" ({'; '.join(self.gaps)})" if self.gaps else ""))
        return self.fx / self.per_unit

    @property
    def same_basis(self):
        """True when the vendor's own multiples already divide like by like."""
        return self.price_scale == 1.0

    @property
    def price_reporting(self):
        if self.price is None:
            raise Unlabelled(f"{self.ticker}: no price")
        return self.price.times(self.price_scale, self.reporting_ccy, ORDINARY)

    @property
    def market_cap(self):
        if not self.shares:
            raise Unlabelled(f"{self.ticker}: no share count")
        return self.price_reporting.times(self.shares, per=COMPANY)

    def item(self, name):
        v = self.items.get(name)
        if v is None:
            raise Unlabelled(f"{self.ticker}: no {name}")
        return Amount(float(v), self.reporting_ccy, COMPANY)

    @property
    def ev(self):
        out = self.market_cap
        if self.items.get("totalDebt") is not None:
            out = out + self.item("totalDebt")
        if self.items.get("totalCash") is not None:
            out = out - self.item("totalCash")
        return out

    def ratio(self, num, den, positive=True):
        """num / den as a plain number, or None when an input is missing or a non-positive base makes it meaningless."""
        try:
            n, d = (getattr(self, x) if x in ("ev", "market_cap") else self.item(x) for x in (num, den))
        except Unlabelled:
            if num in ("ev", "market_cap") or den in ("ev", "market_cap"):
                self.price_scale      # an unknown label is an error, a missing statement line is a gap
            return None
        return None if d.value == 0 or (positive and d.value < 0) else n / d

    def unit(self, to_quoted):
        """The label a digest prints beside a per-share value: its unit, and the factor to the quoted price."""
        return f"{self.reporting_ccy} per ordinary share" + ("" if abs(to_quoted - 1) < 1e-9 else f", x{to_quoted:.4g} = {self.quoted_in} quoted")

    def basis(self):
        """What a reader needs to use a per-share value from this company's statements."""
        s = self.price_scale
        minor = common.minor_unit_scale({"currency": self.quoted_in})
        return {"quoted_in": self.quoted_in, "reports_in": self.reporting_ccy, "fx": rnd(self.fx, 6),
                "ordinary_shares_per_listed_unit": self.per_unit, "share_basis_source": self.per_unit_source,
                "price_quoted": rnd(self.price.value / minor, 4) if self.price else None,
                "per_share_values_are": f"{self.reporting_ccy} per ordinary share", "unit": self.unit(1 / (s * minor)),
                "to_quoted_price": rnd(1 / (s * minor), 6),
                "note": f"multiply a per-share value here by to_quoted_price to get {self.quoted_in} per listed unit",
                **({"gaps": self.gaps} if self.gaps else {})}


def check_ordinary(f, shares):
    """Refuse a hand-set share count that is in ADS-equivalents: the price here is already per ordinary share."""
    if f.shares and f.per_unit and f.per_unit != 1:
        off = [abs(math.log(shares / n)) for n in (f.shares, f.shares / f.per_unit)]
        if off[1] < off[0]:
            raise MixedFigures(f"--shares {shares:,.0f} looks like ADS-equivalents ({f.ticker} is {f.per_unit:g} ordinary "
                               f"shares per ADS and has {f.shares:,.0f} of them): give ordinary shares")


ITEMS = ("totalRevenue", "ebitda", "totalDebt", "totalCash", "freeCashflow", "bookEquity")


def from_info(ticker, info, book_equity=None, rate=common.fx_rate):
    """Facts from a yfinance-shaped info dict. `rate(ccy, base, errs=)` is injectable for tests."""
    f = Facts(ticker=ticker)
    f.quoted_in = info.get("currency")
    f.quote_ccy = common._MINOR_TO_MAJOR[f.quoted_in][0] if f.quoted_in in common._MINOR_TO_MAJOR else f.quoted_in
    f.reporting_ccy = info.get("statementCurrency") or info.get("financialCurrency")
    if not f.quote_ccy:
        f.gaps.append("no quote currency from the vendor")
    if not f.reporting_ccy:
        f.gaps.append("no reporting currency from the vendor")
    px = common.quote_price(info)
    if px is not None and f.quote_ccy:
        f.price = Amount(px, f.quote_ccy, LISTED)
    f.shares = info.get("sharesOutstanding")
    if f.quote_ccy and f.reporting_ccy:
        f.per_unit, f.per_unit_source = share_basis(ticker, f.quote_ccy, f.reporting_ccy)
        if f.per_unit is None:
            f.gaps.append(f.per_unit_source)
        errs = []
        f.fx = 1.0 if f.quote_ccy == f.reporting_ccy else rate(f.quote_ccy, f.reporting_ccy, errs=errs)
        f.gaps += errs
    f.items = {k: info.get(k) for k in ITEMS if info.get(k) is not None}
    if book_equity is not None:
        f.items["bookEquity"] = book_equity
    return f


def load(ticker):
    import yfinance as yf
    info = yf.Ticker(ticker).info or {}
    _inc, bal, _cf = common.yf_statements(ticker)
    return from_info(ticker, info, common.stmt_val(bal, ["Common Stock Equity", "Stockholders Equity"]))


def multiples(f):
    """The price-to-statement multiples, each with both sides on one basis."""
    fcf = f.ratio("freeCashflow", "market_cap")
    return {"market_cap_bn": rnd(f.market_cap.value / 1e9, 1), "ccy": f.reporting_ccy,
            "ev_ebitda": rnd(f.ratio("ev", "ebitda")), "ps": rnd(f.ratio("market_cap", "totalRevenue")),
            "pb": rnd(f.ratio("market_cap", "bookEquity")), "fcf_yield_pct": rnd(100 * fcf) if fcf is not None else None}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["show", "compare"])
    ap.add_argument("tickers", nargs="+")
    a = ap.parse_args()
    out = {}
    for t in a.tickers:
        import yfinance as yf
        try:
            f = load(t)
            out[t] = {"basis": f.basis(), "labelled": multiples(f)}
            if a.cmd == "compare":
                i = yf.Ticker(t).info or {}
                mc, fcf = i.get("marketCap"), i.get("freeCashflow")
                out[t] = {"vendor": {"market_cap_bn": rnd((mc or 0) / 1e9, 1), "ccy": f.quote_ccy,
                                     "ev_ebitda": rnd(i.get("enterpriseToEbitda")),
                                     "ps": rnd(i.get("priceToSalesTrailing12Months")), "pb": rnd(i.get("priceToBook")),
                                     "fcf_yield_pct": rnd(100 * fcf / mc) if fcf and mc else None}, **out[t]}
        except (Unlabelled, MixedFigures) as e:
            out[t] = {"refused": str(e)}
    jprint(out)


if __name__ == "__main__":
    main_guard(main)
