Real answers from Yahoo's keyless v8 chart endpoint, saved as served, for `tests/test_price_fallback.py`.

- `AIR.NZ_2024-06_1d.json`: Air New Zealand daily bars for `period1` 2024-06-01 00:00 UTC to `period2` 2024-06-09
  00:00 UTC (`interval=1d&events=div,splits`). Auckland's sessions open before UTC midnight, so each bar's timestamp
  falls on the UTC day before its session date: the 4 June session is stamped 3 June 22:00 UTC. 3 June 2024 was a
  public holiday in New Zealand, so the sessions are 4 to 7 June.
- `NVDA_2024-06_1d.json`: NVIDIA daily bars for `period1` 2024-06-02 00:00 UTC to `period2` 2024-06-16 00:00 UTC
  (`interval=1d&events=div,splits`): the 3 to 14 June sessions, the 10-for-1 split on 10 June and the 0.01 dividend
  on 11 June. `close` is split-adjusted only; `adjclose` is dividend-adjusted as well.
- `VOD.L_2024-06_1d.json`: Vodafone daily bars for the same window, in pence: the 3 to 14 June sessions and the
  3.7899p dividend that went ex on 6 June.
