# Lapsed-entry sweep, 2026-11-12

130 open entries are past their Review-by date (208 open in total). This is a worksheet, not a set of changes: no decision record has been edited.

Proposed step, by rule:

- **check fill**: a buy level read from the Stance sentence has traded. Confirm against your fills, then close as `triggered` or `expired`.
- **close-right / close-wrong**: a directional call whose horizon has passed; the scorecard graded it on GBP return against VWRP.L.
- **expire or extend**: a WAIT-FOR / WATCH entry with no level reached and nothing to grade.
- **review**: no usable price data, a book-level entry, or a multi-leg call; needs a human read.

Close with `python3 tools/decision_review.py close <DEC-ID> --outcome "<token> ..." --lesson "..."` (new ids) or by editing the Outcome line in `DECISION_LOG.md` (legacy ids).

| Entry | Ticker(s) | Stance | Review-by | Days over | GBP return % | vs VWRP.L % | Proposed |
|---|---|---|---|---|---|---|---|
| DEC-009 | ASML | HOLD | 2026-07-15 | 120 | +0.7 | +0.0 | close-right |
| DEC-010 | GOOGL | TRIM | 2026-07-22 | 113 | -5.3 | -6.3 | close-right |
| DEC-029 | SAP (NYSE ADR, USD; held-line reference  | BUY-STAGED | 2026-07-23 | 112 | -8.3 | -7.7 | review |
| DEC-025 | IBM | WAIT-FOR | 2026-07-23 | 112 | -4.2 | -2.9 | expire or extend |
| DEC-015 | BOOK | DE-RISK | 2026-07-23 | 112 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-041 | INTC (NASDAQ, USD) | WAIT-FOR | 2026-07-24 | 111 | -9.9 | -9.2 | expire or extend |
| DEC-021 | BOOK | DE-RISK | 2026-07-29 | 106 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-019 | NBIS | HOLD | 2026-07-29 | 106 | -31.4 | -30.9 | close-wrong |
| DEC-006 | BOOK | DE-RISK | 2026-07-29 | 106 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-003 | NBIS | HOLD | 2026-07-29 | 106 | -31.4 | -29.3 | close-wrong |
| DEC-039 | AAPL (NASDAQ, USD) | WAIT-FOR | 2026-07-30 | 105 | +1.1 | +2.6 | expire or extend |
| DEC-035 | ICE (NYSE, USD) | WAIT-FOR | 2026-07-30 | 105 | +11.8 | +12.0 | expire or extend |
| DEC-031 | COIN | WAIT-FOR | 2026-07-30 | 105 | +4.0 | +4.2 | expire or extend |
| DEC-012 | RR.L | HOLD | 2026-07-30 | 105 | +4.5 | +5.2 | close-right |
| DEC-004 | JPY=X | WAIT-FOR | 2026-07-31 | 104 | -1.8 | +0.2 | check fill: JPY=X close < 159.6 USD (first 2026-08-03) |
| DEC-046 | BOOK | DE-RISK-THEN-DEPLOY | 2026-08-03 | 101 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-045 | BOOK | DE-RISK | 2026-08-03 | 101 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-023 | 000660.KS, HY9H.F, SKHY | HOLD | 2026-08-03 | 101 | -10.4 | -10.5 | close-wrong |
| DEC-051 | BOOK | DE-RISK | 2026-08-04 | 100 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-048 | BOOK; buys IMB.L, SAN.PA, VICI, NWG.L, S | DEPLOY-AND-PRUNE | 2026-08-04 | 100 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-061 | BOOK | DE-RISK | 2026-08-05 | 99 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-043 | AMD (NASDAQ, USD) | WAIT-FOR | 2026-08-05 | 99 | -11.7 | -14.9 | expire or extend |
| DEC-036 | IONQ (NYSE, USD) | WAIT-FOR | 2026-08-05 | 99 | +8.6 | +5.2 | expire or extend |
| DEC-030 | NVO (NYSE ADR, USD); NOVO-B.CO (Copenhag | WAIT-FOR | 2026-08-05 | 99 | +10.7 | +8.4 | close-right |
| DEC-062 | BOOK | DE-RISK | 2026-08-06 | 98 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-030 | NBIS | HOLD | 2026-08-06 | 98 | +10.7 | +8.4 | close-right |
| DEC-056 | NBIS (NASDAQ, USD) — basket also HY9H.SG | SELL | 2026-08-07 | 97 | +22.2 | +18.5 | close-wrong |
| DEC-053 | OKLO, CCJ (full deep-dives); scan univer | PASS | 2026-08-07 | 97 | +12.6 | +9.0 | close-wrong |
| DEC-018 | PLTR | PASS | 2026-08-10 | 94 | +31.4 | +28.4 | close-wrong |
| DEC-008 | CRWV | PASS | 2026-08-10 | 94 | -2.9 | -5.8 | close-right |
| DEC-044 | SHA0.DE (XETRA, EUR) | PASS | 2026-08-12 | 92 | -3.0 | -6.2 | close-right |
| DEC-077 | COHR | EXIT | **2026-08- | 91 | -0.3 | -1.0 | close-right |
| DEC-063 | SPCX | EXIT | 2026-08-15 | 89 | +10.9 | +10.3 | close-wrong |
| DEC-036 | AI-INFRA CLUSTER — NVDA, AMZN, GOOGL, ME | TRIM-TO-CAP | 2026-08-15 | 89 | +8.6 | +5.2 | review (no GBP price window for AI-INFRA; no GBP price window for CLUSTER) |
| DEC-033 | SPCX | TRIM | 2026-08-15 | 89 | +12.1 | +8.3 | close-wrong |
| DEC-060 | BOOK | DE-RISK | 2026-08-18 | 86 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-049 | XOM | WAIT-FOR | 2026-08-18 | 86 | +2.7 | +1.6 | expire or extend |
| DEC-037 | CRCL (NYSE, USD) | HOLD | 2026-08-18 | 86 | -0.3 | -1.6 | close-wrong |
| DEC-026 | BZ=F, XLE | BUY-STAGED | 2026-08-18 | 86 | +8.5 | +7.6 | review |
| DEC-067 | NVDA | HOLD | 2026-08-26 | 78 | -5.3 | -4.3 | close-wrong |
| DEC-065 | CRWD | PASS | 2026-08-26 | 78 | -10.7 | -9.8 | close-right |
| DEC-050 | BOOK | DE-RISK | 2026-08-26 | 78 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-005 | NVDA | HOLD | 2026-08-26 | 78 | +5.6 | +5.1 | close-right |
| DEC-085 | CRWV, NBIS, IREN, CORZ, HUT; broader scr | PASS | 2026-08-27 | 77 | -4.1 | -3.5 | close-right |
| DEC-068 | MRVL | PASS | 2026-08-28 | 76 | +2.2 | +1.9 | close-right |
| DEC-043 | 0700.HK (SEHK, HKD) | BUY | 2026-08-31 | 73 | -11.7 | -14.9 | review |
| DEC-042 | LAC (NYSE/TSX, USD) | HOLD | 2026-08-31 | 73 | +2.0 | -0.2 | close-wrong |
| DEC-092 | HPE | WAIT-FOR | 2026-09-02 | 71 | -9.6 | -8.8 | expire or extend |
| DEC-066 | SNOW | WAIT-FOR | 2026-09-02 | 71 | -3.6 | -3.0 | expire or extend |
| DEC-113 | BOOK (exits NBIS, HY9H, AEM; trims SGLN, | DE-RISK | first `get | 63 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-099 | COFF.L, WEAT.L, COCO.L, AIGA.L, ISAG.L | WAIT-FOR | 2026-09-11 | 62 | -0.6 | -1.0 | expire or extend |
| DEC-117 | 278A.T | PASS | 2026-09-14 | 59 | -0.1 | +1.0 | close-right |
| DEC-054 | LJPY.L, JPY=X | WAIT | 2026-09-15 | 58 | -3.5 | -5.2 | review (no GBP price window for LJPY.L) |
| DEC-084 | 9022.T, 9843.T, 8725.T, 8267.T, 9020.T,  | PASS | 2026-09-18 | 55 | +0.9 | +1.6 | close-right |
| DEC-055 | LJPY.L (underlying JPY=X; risk-proxy FXY | WAIT-FOR | 2026-09-18 | 55 |  |  | review (no GBP price window for LJPY.L) |
| DEC-054 | LJPY / LJPY.L; reference pair USD/JPY; I | STAGGER | **2026-09- | 55 | -3.5 | -5.2 | review (no GBP price window for LJPY.L) |
| DEC-094 | BB | WAIT-FOR | 2026-09-24 | 49 | +4.3 | +2.5 | expire or extend |
| DEC-097 | NKE | WAIT-FOR | 2026-09-29 | 44 | -7.5 | -9.3 | expire or extend |
| DEC-058 | LJPY.L (also considered: GBJP.L, LJP3.L  | PASS | 2026-09-30 | 43 |  |  | review (no GBP price window for LJPY.L) |
| DEC-034 | AVAV (NASDAQ, USD) | WAIT-FOR | 2026-09-30 | 43 | +1.4 | -3.1 | expire or extend |
| DEC-110 | 6506.T | WAIT-FOR | 2026-10-09 | 34 | +5.2 | +2.7 | expire or extend |
| DEC-104 | SGLN, AEM, GC=F, SSLN.L, PHPT.L, WXBT.L, | WAIT-FOR | 2026-10-12 | 31 | +2.1 | -1.3 | expire or extend |
| DEC-022 | GC=F, GLD, SGLN, GDX, AEM, WPM | BUY-STAGED | 2026-10-12 | 31 | +14.2 | +10.7 | review |
| DEC-115 | TLN, SEI, LBRT, CWEN (context rows: VST, | WAIT-FOR | 2026-10-14 | 29 | +7.3 | +6.2 | expire or extend |
| DEC-20261009-162637 | DRO.AX | WAIT-FOR | 2026-10-16 | 27 | -1.2 | +0.5 | check fill: DRO.AX close <= 1.55 AUD (first 2026-10-12); DRO.AX close <= 1.5 AUD (first 2026-10-14) |
| DEC-133 | BOOK | TRIM | 2026-10-16 | 27 |  |  | review (no price-scorable ticker (process or book-level entry)) |
| DEC-032 | QCOM, CRM, SNPS (scan universe = 48 AI-s | CRM | 2026-10-18 | 25 | +21.1 | +17.7 | review |
| DEC-071 | NFLX | WAIT | 2026-10-20 | 23 | -6.5 | -5.8 | review |
| DEC-102 | TSLA | WAIT | 2026-10-21 | 22 | +14.1 | +12.8 | review |
| DEC-059 | RIO.L | WAIT-FOR | 2026-10-21 | 22 | -8.5 | -10.1 | expire or extend |
| DEC-20261008-081853 | VLO | PASS | 2026-10-22 | 21 | -5.2 | -2.6 | close-right |
| DEC-130 | 3750.HK, 300750.SZ, ALFEN.AS, 688005.SS, | WAIT-FOR | 2026-10-22 | 21 | -14.2 | -12.1 | expire or extend |
| DEC-118 | FCX | HOLD | 2026-10-22 | 21 | -8.1 | -7.2 | close-wrong |
| DEC-114 | 3750.HK, GRID.L, 300274.SZ, SQM, PLS.AX, | WAIT-FOR | 2026-10-22 | 21 | -21.8 | -20.1 | expire or extend |
| DEC-095 | F | WAIT-FOR | 2026-10-22 | 21 | -13.4 | -12.8 | expire or extend |
| DEC-080 | 3750.HK (ref twin 300750.SZ) | PASS | **2026-10- | 21 | -47.6 | -46.2 | close-right |
| DEC-076 | TECK | WAIT-FOR | **2026-10- | 21 | -10.1 | -8.7 | expire or extend |
| DEC-20261020-072737 | ITKY.L,TURU.L | WAIT-FOR | 2026-10-23 | 20 | -4.7 | -3.8 | expire or extend |
| DEC-20261016-082540 | LTAM.L,SEML.L | BUY | 2026-10-27 | 16 | -6.2 | -6.2 | close-wrong |
| DEC-20261021-081532 | META | HOLD | 2026-10-28 | 15 | -11.7 | -12.0 | close-wrong |
| DEC-20261016-132634 | AEM,SGLN,GC=F | DE-RISK | 2026-10-28 | 15 | -3.2 | -3.4 | close-right |
| DEC-20261013-112527 | 000660.KS, HY9H.F | TRIM | 2026-10-28 | 15 | +1.9 | +3.1 | close-wrong |
| DEC-124 | META | WAIT-FOR | 2026-10-28 | 15 | -16.8 | -15.3 | expire or extend |
| DEC-112 | CGNX | WAIT-FOR | 2026-10-28 | 15 | -1.4 | -2.2 | expire or extend |
| DEC-096 | GEV, ENR.DE, BKR, 7011.T, 034020.KS, WRT | WAIT-FOR | 2026-10-28 | 15 | -14.2 | -15.1 | expire or extend |
| DEC-082 | AEM, SGLN, GC=F | TRIM | **2026-10- | 15 | -3.9 | -3.9 | close-right |
| DEC-074 | MSFT | PASS | **2026-10- | 15 | +7.7 | +7.9 | close-wrong |
| DEC-20261013-062434 | SNDK | PASS | 2026-10-29 | 14 | -11.1 | -9.3 | close-right |
| DEC-123 | AAPL | WAIT-FOR | 2026-10-29 | 14 | +2.9 | +4.4 | expire or extend |
| DEC-073 | GLEN.L | WAIT-FOR | **2026-10- | 14 | -4.2 | -3.4 | expire or extend |
| DEC-20261022-124413 | BE | WAIT-FOR | 2026-10-30 | 13 | -6.6 | -5.7 | expire or extend |
| DEC-20261020-055246 | CCJ | WAIT-FOR | 2026-10-30 | 13 | -4.6 | -2.9 | expire or extend |
| DEC-20261013-055357 | INTC | WAIT-FOR | 2026-10-30 | 13 | -36.6 | -33.1 | expire or extend |
| DEC-072 | AZN.L / AZN (same directly listed ordina | STAGED | **2026-10- | 13 | +16.9 | +19.4 | review |
| DEC-047 | BARC.L, NWG.L, DBK.DE, HSBA.L, 8306.T | BUY | 2026-10-30 | 13 | -12.1 | -13.4 | close-wrong |
| DEC-136 | DRO.AX | WAIT-FOR | 2026-10-31 | 12 | -21.0 | -16.6 | expire or extend |
| DEC-086 | screen = CARR TT JCI LII 6367.T AAON SPX | PASS | 2026-10-31 | 12 | -8.3 | -5.3 | close-right |
| DEC-081 | AAL.L | WAIT-FOR | **2026-10- | 12 | -7.9 | -5.6 | expire or extend |
| DEC-049 | ULVR.L | WAIT-FOR | 2026-10-31 | 12 | +2.7 | +1.6 | expire or extend |
| DEC-132 | PYPL | BUY | 2026-11-03 | 9 | +6.4 | +9.9 | close-right |
| DEC-106 | AMD | WAIT-FOR | 2026-11-03 | 9 | +2.8 | +4.9 | expire or extend |
| DEC-103 | BNTX, MRNA | PASS | 2026-11-03 | 9 | +26.8 | +28.0 | close-wrong |
| DEC-090 | UBER | WAIT-FOR | 2026-11-03 | 9 | -11.6 | -8.7 | expire or extend |
| DEC-20261022-193927 | AAPL | WAIT-FOR | 2026-11-04 | 8 | -0.2 | +0.1 | expire or extend |
| DEC-20261022-154701 | LMT | WAIT-FOR | 2026-11-04 | 8 | +0.3 | +0.6 | expire or extend |
| DEC-20261008-143240 | MPC | PASS | 2026-11-04 | 8 | -16.8 | -14.0 | close-right |
| DEC-091 | JOBY | WAIT-FOR | 2026-11-04 | 8 | -35.9 | -34.0 | expire or extend |
| DEC-20261029-205154 | INTC | EXIT | 2026-11-05 | 7 | -43.6 | -39.9 | close-right |
| DEC-20261016-151223 | CF, NTR, YAR.OL | WAIT-FOR | 2026-11-05 | 7 | -1.5 | +2.5 | expire or extend |
| DEC-20261013-181052 | WOLF | AVOID | 2026-11-05 | 7 | -29.8 | -24.4 | close-right |
| DEC-131 | SHOP | WAIT-FOR | 2026-11-05 | 7 | -1.7 | +3.2 | expire or extend |
| DEC-101 | MRNA | WAIT-FOR | 2026-11-05 | 7 | +40.0 | +43.3 | expire or extend |
| DEC-070 | WDC | WAIT-FOR | 2026-11-05 | 7 | -38.2 | -33.8 | expire or extend |
| DEC-20261016-134309 | IREN | WATCH | 2026-11-06 | 6 | -20.0 | -16.3 | expire or extend |
| DEC-20261016-134303 | IREN | TRIM | 2026-11-06 | 6 | -20.0 | -16.3 | close-right |
| DEC-083 | IAG.L | BUY-CONDITIONAL | 2026-11-06 | 6 | -2.0 | +2.1 | review |
| DEC-087 | 8035.T (ADR TOELY / TOELF); peers ASML A | WAIT-FOR | 2026-11-07 | 5 | -30.3 | -25.7 | expire or extend |
| DEC-20261101-144839 | OKLO | WAIT-FOR | 2026-11-09 | 3 | +5.8 | +6.5 | check fill: OKLO close <= 19.5 USD (first 2026-11-05) |
| DEC-20261101-093452 | OSCR | AVOID | 2026-11-09 | 3 | +5.4 | +6.0 | close-wrong |
| DEC-20261101-093447 | HUM | PASS | 2026-11-09 | 3 | +1.7 | +2.3 | close-wrong |
| DEC-20261101-093445 | CVS | WAIT-FOR | 2026-11-09 | 3 | -5.9 | -5.3 | check fill: CVS close <= 92 USD (first 2026-11-02) |
| DEC-20261101-093442 | ELV | WAIT-FOR | 2026-11-09 | 3 | -0.8 | -0.2 | check fill: ELV close <= 420 USD (first 2026-11-02) |
| DEC-20261101-093440 | CI | WAIT-FOR | 2026-11-09 | 3 | -1.3 | -0.7 | check fill: CI close <= 300 USD (first 2026-11-02); CI close <= 315 USD (first 2026-11-02) |
| DEC-20261014-193201 | NBIS | WAIT-FOR | 2026-11-10 | 2 | -28.6 | -24.8 | expire or extend |
| DEC-127 | ARM (peers QCOM, AVGO, NVDA, AMD, TSM) | WAIT-FOR | 2026-11-11 | 1 | -38.6 | -36.3 | expire or extend |
| DEC-111 | 6324.T | WAIT-FOR | 2026-11-11 | 1 | -9.2 | -9.2 | expire or extend |
| DEC-078 | LAC | HOLD | 2026-11-11 | 1 | -48.3 | -47.5 | close-wrong |
| DEC-20261014-191625 | CRWV | WAIT-FOR | 2026-11-12 | 0 | -7.9 | -5.5 | expire or extend |
| DEC-138 | AMAT | PASS | 2026-11-12 | 0 | -24.4 | -21.7 | close-right |
| DEC-093 | 0981.HK | WAIT-FOR | 2026-11-12 | 0 | -34.5 | -34.3 | expire or extend |

Proposed steps: expire or extend 50, review 27, close-right 26, close-wrong 21, check fill 6.
