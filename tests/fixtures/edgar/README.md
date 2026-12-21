Synthetic EDGAR and Yahoo fixtures for `tests/test_edgar_insiders.py`. The names and numbers are made up.

- `form4_*.xml`: one Form 4 per class, in EDGAR's ownershipDocument shape: an open-market purchase (P) by an officer, a
  director and a CFO; a sale (S); a grant (A, with an option grant in the derivative table); a DRIP purchase (P with a
  plan footnote); a 10b5-1 purchase (P, aff10b5One = 1); an RSU exercise (M plus its derivative mirror and an F); a
  purchase by a 10% owner; and a Form 4 about another issuer.
- `submissions_domestic.json` / `submissions_fpi.json`: EDGAR submissions feeds for a 10-K filer and for a foreign
  private issuer (20-F / 6-K), each with Schedule 13D / 13G holder filings.
- `yahoo_rio_l_style.csv`: a non-Form-4 issuer's Yahoo insider feed, shaped like RIO.L's in 2026: substantial-holding
  notices from institutions (a February burst), the issuer's own rows, and small PDMR share-plan and dividend-date
  purchases, with no Position and no transaction code.
- `yahoo_form4_style.csv`: a Form 4 filer's Yahoo feed (Yahoo's wording of each Form 4), for the fallback path.
