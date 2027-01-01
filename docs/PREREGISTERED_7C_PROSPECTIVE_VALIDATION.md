# Preregistered 7C Higher-Low Prospective Paper Validation

**Status:** research-only; not enabled in trading decisions.  
**Registration date:** 2026-12-24 UTC.  
**Fixed prospective boundary:** 2027-01-02 00:00:00 UTC (`opened_at >= 1798848000`).  
**Implementation:** `scripts/paper_candle_pattern_capture_replay.py`.

## Frozen hypotheses

The following hypotheses are locked for a prospective observational review:

1. Confirmed 7-candle Higher-Low candidate on the 5m frame, in SCALP positions.
2. Confirmed 7-candle Higher-Low candidate on the 1h frame, in SWING positions.

The candidate definition is unchanged: within the frozen seven closed candles, identify strictly confirmed local swing lows (each pivot has a closed candle on both sides); the most recent two confirmed swing lows must be in ascending order. The newest candle cannot be a pivot. The detector remains diagnostic-only.

## Evaluation population

The report uses only actual Paper positions that:
- have a closed Paper outcome with net realized PnL;
- have a unique exact link to the frozen entry capture;
- have enough valid frozen candles to compute the target timeframe candidate;
- have a parseable numeric `opened_at` timestamp.

The time split is based on **position open time**, not close time:
- Development baseline: `opened_at < 2027-01-02T00:00:00Z`.
- Prospective holdout: `opened_at >= 2027-01-02T00:00:00Z`.

Positions with missing/invalid timestamps, missing pattern values, missing PnL, or incomplete captures are not assigned to the wrong cohort; they are counted as exclusions/unknown coverage.

## Venue isolation

MAIN, BYBIT, and OKX are evaluated independently. No pooling and no approximate cross-venue deduplication are used for this prospective holdout. Each venue gets its own:
- candidate-present and candidate-absent counts;
- W/L/flat, net PnL after fees, Profit Factor;
- Wilson 95% interval for decisive win rate;
- exploratory Fisher exact comparison and per-position mean/median PnL difference.

A venue is marked **eligible for manual review only** after at least 50 valid-PnL positions in the candidate-present group and at least 50 in the candidate-absent group for that hypothesis. This is a review threshold, not statistical proof or approval for production.

## Important limitations

This is an **observational analysis of trades the existing Paper bot actually opened**. It does not observe rejected candidate entries, skipped symbols, or counterfactual outcomes for trades not taken. Therefore it cannot by itself prove that adding Higher Low as an entry filter would improve selection or profitability. A separate opportunity-level shadow capture plus rigorously specified forward outcome simulation would be required for that question.

The two hypotheses were chosen after inspecting historical data. The prospective cutoff prevents the future holdout from being used to choose the hypotheses, but historical results remain exploratory. Repeated positions can be dependent, the venue datasets may share market conditions, and p-values are descriptive only. No strategy conclusion is authorized by a p-value or by reaching 50 samples.

## Safety and operation

- No changes to score formulas, Entry v2, SCALP=65, SWING=80, risk, exits, Trade Manager, or execution.
- No exchange API or order path.
- The analyzer runs read-only and does not write to the database.
- The GitHub workflow's database replay is opt-in only. Its default dispatch runs offline unit tests and does not connect to Neon.
- No Render deployment, PR merge, Neon access, or database migration is part of this experiment.
- The 90-day evidence query is bounded. After restoring the Neon archive and separately verifying each existing Paper wallet, a user may explicitly run the manual read-only replay. Until that gate is satisfied, leave the DB replay input disabled.
