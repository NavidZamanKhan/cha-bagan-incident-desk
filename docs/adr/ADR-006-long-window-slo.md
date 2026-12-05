# ADR-006: Long-Window SLOs over 72 h Counters (R8)

- **Status:** Accepted
- **Primary Owner:** Tahmid (`feat/signals-domain`)
- **Date:** 2026-12-05
- **Related Artifacts:** `backend/domain/signals/series.py`, `backend/domain/signals/series_sli.py`, `backend/domain/signals/rule_export.py`, `tests/unit/test_series_slo.py`, `fixtures/advanced/`

## Context

R8 asks us to judge SLOs over 72 hours of 1-minute counters, not a 5-minute replay. Real counters have two traps:

- **Counter resets.** When a pod restarts, its counter starts again from zero. A naive "new minus old" gives negative traffic.
- **Scrape gaps.** Some minutes have no value (`null`). If we treat them as zero errors, a blind spot looks healthy.

R8 also asks for a latency SLI, a per-merchant SLI, a low-traffic guard, Occurrences vs Timeslices, and a rule export.

## Decision

1. **Per-minute increase, like Prometheus `increase()`.** A drop means a reset, so the increase is the new value. A gap stays `None`. The first value after a gap is measured from the last known value, so no requests are lost.
2. **Four fixed tiers on real windows:** 1h/5m (14.4x), 6h/30m (6x), 1d/2h (3x), 3d/6h (1x). A tier pages only if **both** windows burn at or above its factor.
3. **Every tier gives one honest status:** `page`, `ok`, `no_data`, `low_traffic` or `not_enough_history`. Missing data is never reported as `ok`.
4. **No-data rule:** a window with less than **95%** of its minutes is `no_data`.
5. **Low-traffic guard:** fewer than **100 requests** in the short window means no page.
6. **Latency SLO:** **99% of requests under 300 ms**, from histogram bucket `le="300"`.
7. **Availability and merchant SLOs:** **99.9%**. Merchant success comes from `payments_requests_total{merchant=...}`.
8. **Both budgeting methods.** Occurrences count bad requests. Timeslices count bad minutes: a minute is bad if its own ratio misses the objective, empty minutes count as good, missing minutes as unknown.
9. **Prometheus rule export** is generated from the same tier table, so exported alerts and the desk's own decisions cannot drift apart. It adds an `SLONoData` alert for gaps.
10. **Every setting is an argument with a default,** not a constant hidden in code, so changing the objective changes the result.

## Why these numbers

- **100-request guard.** On the advanced fixtures the payout route has at most 68 requests in a 6 h window, with 1 error. At 99.9% that single error looks like a 14.7x burn and would page. With the guard it is held as `low_traffic`. Merchant M-1007 still pages: it has 107 requests in 30 minutes and all of them fail.
- **99% latency target, not 99.9%.** Normal charge traffic already has about 1% of requests slower than 300 ms. At 99.9% the latency SLO would page in almost every scenario (about 10x burn all the time), which teaches people to ignore it. At 99% the healthy scenarios stay quiet and the gray failure (scenario N) still pages.
- **95% coverage.** The fixture gap is 2 minutes. That makes the 1 h and 6 h windows `no_data` around the gap, while a 1-day window (2 of 1440 minutes missing) can still be judged.

## Consequences

- Checked on the advanced fixtures (12 tests): reset handled, gap gives `no_data`, M-1007 pages inside a healthy aggregate, the payout route is guarded, scenario N fires latency but not availability, the 3 d tier waits for full history, and changing the objective changes the decision.
- These are pure domain functions. The pipeline and API do not call them yet; Sakib is wiring them in `backend/application` so the frontend can show them.
- The guard and the latency target are tuned on fixture traffic. On real traffic they should be reviewed and kept in the SLO config.

## Alternatives considered

- **Treat gaps as zero.** Rejected: a blind spot would look healthy.
- **Page on any burn in the short window.** Rejected: one error on a quiet route would wake people up.
- **Keep latency at 99.9%.** Rejected: constant paging on healthy traffic.
