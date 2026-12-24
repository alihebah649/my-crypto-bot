# Full Paper Lifecycle Replay — Engineering Contract

## Objective

Build an offline, deterministic replay of the bot's actual Paper lifecycle:

1. closed historical market data at a defined decision timestamp;
2. the exact MAIN or hosted-venue entry profile, including lane-specific gates;
3. Part-6 risk approval and sizing;
4. Part-7/Core Paper fill, with explicit historical spread/slippage assumptions;
5. the existing Trade Manager position lifecycle and venue-specific exit overlays;
6. fees, realized net PnL, and comparison against actual Paper outcomes.

This is a research tool, not a new production trading path. It must not write to Render/Neon, call exchange order endpoints, mutate production Paper state, or enable Live execution.

## Verified production path

### MAIN

- `shadow_main.py` embeds `shadow_main_base.py`, which wraps `shadow_main_legacy.py`.
- Market data is assembled into 5m / 15m / 1h / 4h inputs and passed to `dual_mode_strategy.score_symbol`.
- MAIN has dual-lane orchestration: if both lane signals are BUY, its wrapper may request SCALP and SWING independently, subject to the same-underlying-signal duplicate resolution.
- The current `shadow_main.py` orchestrator adds 5m/ticker freshness, loss cooldown, guarded Brain, entry economics, execution-market alignment, outcome attribution and Paper-only exit overlays.
- Opening flows through `ShadowTradeManagerRuntime.open_position` -> Part-6 `CoreRiskGateway` -> `PositionManagementFacade` -> `CoreExecutionGateway` -> `PaperExecutionAdapter`.
- Exits flow through MAIN's Paper profit-protection / BTC-recovery overlays and then `ExitPolicyPositionRiskManager` -> `PositionController` -> Core execution -> Paper adapter.

### Hosted BYBIT / OKX labs

- `core/hosted_paper_labs.py::_VenueLab._try_entry` owns hosted entry orchestration.
- It checks 5m freshness, lane context, duplicate lane positions, loss cooldown, price/ATR, BTC crash context, target economics and guarded Brain authority before calling the Trade Manager runtime.
- `_VenueLab._update_positions` updates only that venue's fresh mark prices, applies its Paper profit-protection / BTC-recovery overlays, then runs the Trade Manager exit watchdog.
- Hosted entry selection differs from MAIN: `_entry_modes` selects one lane when both lanes signal BUY, while MAIN has a distinct dual-lane resolution path. The replay must preserve this distinction.
- Each hosted lab owns its independent account, positions and market-data stream. The replay must keep venue portfolios isolated.

### Shared execution and lifecycle semantics

- `PaperExecutionAdapter` fills synchronously at its market/request price and deducts its configured fee on each BUY/SELL notional. It does not model historical spread/slippage by itself.
- The Trade Manager maintains position quantities, stop state, fee accounting, realized PnL and lifecycle history. The execution gateway is the only path used to complete a Paper close.
- The controller supports partial-fill accounting, but the built-in Paper adapter normally returns full synchronous fills. Do not invent partial fills unless a separate fill model is supplied.
- The manager uses `time.time()` for position age, recovery windows and lifecycle timestamps. A historical runner must virtualize that clock; otherwise holding/recovery durations would use wall time.
- `ReplayClock` virtualizes `time.time()` only. `datetime.now()` fields created inside low-level execution receipts remain wall-clock metadata and must not be treated as replay event time.

## Replay rules

### No lookahead

- A decision at timestamp T may consume only candles with `is_closed == True` and `close_time_ms < T`.
- 5m remains the trigger/decision timeline; 15m, 1h and 4h must be independently aligned to the same T.
- A signal observed at a candle close must not be filled using an earlier price from inside that same candle.
- The historical data book rejects forming candles, inconsistent OHLCV, overlapping or unordered rows, and duplicate normalized symbol/timeframe buckets. Data gaps are visible and not silently interpolated.

### Historical fills and OHLC sequencing

- BUY and SELL use explicit fee, half-spread and adverse-slippage assumptions. These are replay parameters; the production Paper adapter is unchanged.
- For LONG positions, a gap below a stop is priced from the candle open, not the stale stop level.
- If stop and target are both touched inside one OHLC candle and no finer-grained data is available, stop is assumed first and the ambiguity is reported.
- The Trade Manager harness advances bars in the adverse-first sequence OPEN -> LOW -> HIGH -> CLOSE. This avoids using a bar's later high to retroactively protect against an earlier low. It can miss a trailing-stop fill that would occur on a HIGH-then-LOW path, so findings must disclose this conservatism.
- For higher fidelity, 1m or tick data is preferable when a 5m candle touches multiple lifecycle thresholds.

### Result integrity

- Report MAIN, BYBIT and OKX separately; never pool portfolio state.
- Report SCALP and SWING separately; never pool lane metrics.
- Keep candidates, entry-gate rejections, risk rejections, fills, open positions and closed outcomes in separate counts.
- Use actual Paper net PnL after fees as the comparison baseline. Never call a simulated alternative an actual result.
- Record unmatched/ambiguous capture links instead of time-based guessing.
- Strategy and exit decisions remain unchanged. Only the offline replay's market-data, clock and fill boundary are virtualized.

## Current implementation

### Deterministic primitives — `engine/paper_lifecycle_replay.py`

- Strict closed-candle validation and chronological non-overlap checks.
- An as-of selector that excludes a candle closing at or after the decision time.
- An explicit fee / half-spread / adverse-slippage fill calculator.
- Conservative LONG OHLC stop/target resolver with gap-through-stop behavior and same-bar ambiguity flags.
- A process-local, single-threaded virtual `time.time()` clock that restores the original function even when replay raises.

### Real Trade Manager lifecycle adapter — `engine/paper_trade_manager_replay.py`

- Constructs the actual `ShadowTradeManagerRuntime` with the concrete `PaperExecutionAdapter`, in-memory `PositionRepository`, real Part-6 `CoreRiskGateway`, existing exit policy/controller/watchdog and venue-local `KlineCorrelationProvider`.
- Explicitly disables durable state/history-store initialization. No DB connection or writes are performed.
- It is a low-level, pre-approved-candidate harness used to test Part-6 sizing and the real exit watchdog independently. The CLI orchestration currently uses the higher-level `PaperLifecycleReplay` class in `engine/paper_lifecycle_replay.py`; the two harnesses are separate test surfaces, not chained together.
- It separates the reference price used by risk from the adverse modeled fill price used by the Paper adapter, so fee/PnL accounting is performed by the actual runtime on the modeled fill.
- It applies SELL spread/slippage only at the replay gateway boundary. It does not patch the production adapter or runtime code.
- It requires synchronized bars for every active symbol before evaluating a batch; this prevents another position from being checked against a stale prior-bar mark.
- Its adverse-first OHLC sequence and gap-through-stop handling are explicit assumptions, not proof of the true intrabar path.

### Production-profile entry adapters

Separate MAIN and hosted profile adapters now exist in `engine/paper_replay_authorizers.py`. They recompute the existing dual-mode strategy on closed, time-restricted historical candles and apply their distinct source, lane, freshness, cooldown, BTC guard, Entry v2, economics and Brain checks without importing side-effectful service entrypoints.

This is still not full production parity. MAIN's per-symbol ticker-cache receipt timeline, the timestamped universe-wide market-breadth snapshot used by Brain, and hosted BTC / ticker / kline WebSocket receipt evidence must be supplied as historical inputs. The current MAIN profile consumes Binance-only data; it does not require a second Binance execution-reference quote. Missing proof fails closed. Before judging strategy quality, known Paper fixtures must still reproduce entry dispositions, risk sizing, fees, exit reasons and net PnL within declared fill assumptions.

## Validation gates before strategy conclusions

1. Exact as-of candle alignment and no-lookahead tests pass.
2. The replay composes only the concrete PAPER adapter and never initializes a DB/network adapter.
3. Known open/close fixtures reproduce Trade Manager quantities, fees, statuses and net PnL.
4. Gap fills and intrabar ambiguity are reported and tested.
5. MAIN/OKX/BYBIT and SCALP/SWING profiles remain separate.
6. The profile replay matches actual Paper outcomes within declared fill-model assumptions.
7. Only after parity: Walk-forward, lookahead/recursive analysis and Monte Carlo.

No replay finding authorizes a production strategy, risk, exit or execution change by itself.


## Lifecycle runner added

The next implementation slice now includes `PaperLifecycleReplay`, which composes the real `ShadowTradeManagerRuntime`, Part-6 `CoreRiskGateway`, `PositionManagementFacade`, `PositionController`, `ExitPolicyPositionRiskManager`, and the concrete in-memory `PaperExecutionAdapter`.

Its boundary is deliberately explicit:

- One runner represents one portfolio only: MAIN, BINANCE, BYBIT or OKX. Create separate runner instances and separate inputs for each venue.
- Strategy / Brain / Entry-v2 authorization is supplied by a required callback. That callback receives a decision-only `ReplayAuthorizationCandidate` plus a time-restricted `HistoricalCandleView`, not the unfiltered candle book. It cannot read execution-time spread/quote fields from the entry intent. The decision snapshot must carry a capture timestamp no later than the candidate decision time. A missing, failing or negative authorization blocks the entry.
- The runner enforces the fixed SCALP=65 and SWING=80 minimum scores, then lets the real Part-6 risk gate make its decision. Missing quote-volume data is not substituted with base volume; Part-6 can reject it.
- Entries execute at the next requested 5m bar open. BUY fill price includes the configured half-spread and adverse slippage; the real Paper adapter charges the actual fee and owns the asset balance.
- Every bar close updates the live Trade Manager position. Existing hard stops are resolved before same-bar high-water changes; gap-through-stop exits use the bar open, with adverse spread/slippage applied. The real controller and Paper adapter execute the close, and their position / fee / net-PnL accounting is reported.
- The existing Part-6 correlation provider is attached to the replay runtime and reads only this runner's historical 5m candles. It remains fail-closed when the history needed to compare an already-open position is missing.
- Runtime state is memory-only. The runner asserts the concrete Paper adapter, Paper execution source/profile, no persistent account path and no attached database.

### Exact limitations that remain

This is a genuine Trade Manager / Paper lifecycle runner with separate MAIN and hosted authorizers, but it is not yet proof of complete production-profile parity:

1. The authorizers require a timestamp-aligned, full-universe market-breadth snapshot for the Brain. MAIN's complete per-symbol ticker-cache staleness timeline is not fully reconstructed yet. Hosted profiles require venue-specific ticker / kline and BTC WebSocket receipt timestamps; candle close times alone are insufficient.
2. The shared active Paper profit-protection retracement overlay is now replayed before the Part-8 exit watchdog. The separate BTC-recovery overlay still needs its point-in-time BTC strategy snapshot and feed-readiness adapter for MAIN, BYBIT and OKX.
3. Intrabar OHLC cannot reveal tick order. Same-bar stop/target or newly-raised trailing-stop collisions are treated conservatively and counted; final parity work should use finer-grained trade/tick data when available.
4. Open positions at the end of the historical window remain open and are reported with marked equity. The runner does not force-close them to improve realized results.

Use the current results to validate the deterministic Paper lifecycle and the explicitly supplied entry profile. Do not use them yet to rank Strategy changes or claim production-equivalent performance until the remaining historical inputs and overlay fixtures are closed.


## Separate historical entry profiles

`engine/paper_replay_authorizers.py` now supplies two distinct callbacks:

- `MainPaperReplayAuthorizer`: recomputes the existing dual-mode strategy from the as-of candle set, requires the Binance-only market-data source, reproduces MAIN's 5m trigger + 15m setup freshness check, applies the same 2×ATR stop convention, replays the selected-lane rule, historical loss cooldown, BTC crash guard, Entry v2 target/economics and Guarded Brain authority.
- `HostedPaperReplayAuthorizer("BYBIT" | "OKX")`: keeps the venue-specific lane and candle history isolated, requires the hosted history depths (5m=20, 15m=100, 1h=30, 4h=30), uses the hosted freshness policy, checks the 2×ATR stop, cooldown, BTC guard, Entry v2 target/economics and Brain.

Both authorizers recalculate the lane score from the closed historical candles and reject a mismatch against the candidate's timestamped score. The Brain's universe-wide MTF breadth is derived from a complete `market_breadth_snapshot` carried with the candidate, containing `captured_at_ms`, the exact `expected_symbols` (including BTCUSDT), one strategy record per symbol with its own `captured_at_ms`, matching market-data source and finite MTF weights, and the contemporaneous `btc_crashing` value. Both the breadth snapshot and every symbol record must be no more than 180 seconds old and cannot be from the future. A caller may alternatively inject a point-in-time `market_regime_provider`; missing or incomplete breadth evidence fails closed. The Brain receives that regime plus the actual Entry v2 capture. The optional MAIN seller-pressure trial remains disabled by default.

For hosted profiles, the intent must include `decision_feed_received_at_ms` captured at the decision time: candidate ticker receipt age <=60 seconds; 5m/15m/1h/4h candle-feed receipt ages <=180 seconds; and separate BTC ticker / BTC 1h feed receipt ages <=60 / <=180 seconds. Missing, future or stale receipt timestamps fail closed. The default BTC crash guard then uses the as-of BTC 1h candles; a caller may inject a venue-specific guard provider when it has stronger receipt evidence.

The authorizer sees a decision-only candidate and the as-of candle view. It does not receive the later execution quote or spread. The runner separately applies the next-5m-open fill model and passes execution-time quote conditions to Part-6. For historical Strategy price, a captured `strategy_snapshot.price` is preferred; if absent, the last closed 5m close is used and explicitly labeled as an approximation.

### Parity limits still open

- MAIN requires the Binance-only source and its 5m/15m candle-freshness check. The complete per-symbol ticker-cache staleness timeline still needs to be reconstructed from archived feed receipts; no second execution-reference quote is required for the current Binance-only profile.
- The built-in breadth path requires a complete, timestamped market-breadth snapshot. A custom `market_regime_provider` may replace it only when it derives the same point-in-time universe state; a static or neutral constant is not acceptable.
- Hosted BTC ticker and BTC 1h receipt timestamps are mandatory on each intent. If the historical feed archive cannot supply them, hosted authorization intentionally fails closed.
- The shared active fee-aware profit-protection retracement overlay is replayed before Part-8 for MAIN and hosted profiles. The BTC-recovery overlay remains open because it needs a point-in-time BTC strategy score plus a verified non-crashing BTC feed at each exit mark.
- The hosted production ticker quote volume used by Part-6 is represented by the execution-time `ReplayMarketConditions.quote_volume_usdt`; historical inputs must supply genuine quote-currency turnover rather than base volume.


## Exact comparison against actual Paper outcomes

Replay intents may carry `reference_position_id` from the immutable actual Paper outcome / position record. The replay propagates this value to its open/close events and closed-position report. The helper `compare_replay_to_actual_paper_outcomes` joins only on that exact ID and compares realized net PnL, fees and exit reason.

It deliberately does not guess matches using symbol, timestamp, or trade mode. Missing IDs, duplicate identities and missing/non-finite accounting fields are rejected or reported as unmatched. This makes the comparison suitable for a later historical audit against MAIN, BYBIT and OKX archives without accidentally pairing unrelated trades.


## From archived market snapshots to full Paper replay

The candidate generator and combined runner now provide one offline entry point:

- `ReplayDecisionSnapshot` is the decision-time record for one symbol. It contains the timestamped ticker price/bid/ask/quote-turnover/spread, the source venue, feed receipt timestamps, full-universe market-breadth snapshot, source-alignment evidence and optional immutable actual `reference_position_id`.
- `generate_replay_entry_intents(...)` re-runs `dual_mode_strategy.score_symbol` on 5m / 15m / 1h / 4h bars that are strictly closed before the decision timestamp. It supplies that historical timestamp to the strategy itself, so the strategy's own final-candle closure logic does not fall back to the machine clock.
- The generator emits an intent only for an existing BUY lane, retains MAIN/hosted source isolation and selected-lane behavior, calculates the existing 2×ATR stop convention, and requires a separate execution-market snapshot for the next 5m bar open. Its default minimum history is venue-specific: MAIN/BINANCE requires 4×5m, 100×15m, 30×1h and 30×4h bars; BYBIT/OKX requires 20×5m, 100×15m, 30×1h and 30×4h bars. A bundle may override these explicitly, but the profile authorizer still enforces its own production minimums.
- `run_historical_paper_replay(...)` composes candidate generation with the real Paper lifecycle runner and returns both scan counts and actual simulated Trade Manager/Paper outcomes.

Decision-time quote conditions and execution-time quote conditions are distinct inputs. The future execution quote is never exposed to the entry authorizer. Missing next-bar execution context, missing historical feeds, mismatched venue source, or incomplete breadth/receipt evidence prevents an entry rather than substituting a value.

Historical input archive needed for a useful run:

1. Closed OHLCV candles for the selected venue's symbols at 5m / 15m / 1h / 4h, with millisecond open/close timestamps and explicit closed status.
2. A point-in-time decision snapshot for each scan (including ticker quote fields and its capture/receipt timestamps).
3. The complete same-cycle symbol-universe MTF snapshot used by Brain breadth, with per-symbol capture time and data source.
4. For MAIN, the source and per-symbol ticker-cache receipt/freshness evidence. For BYBIT / OKX, each venue's own ticker and kline feed receipts plus BTC feed receipts.
5. A separate next-5m-open execution quote context (at minimum quote turnover, spread and ATR) and optional exact actual Paper position ID for reconciliation.

The runner remains offline and memory-only. One runner and one input set per venue; never mix MAIN, BYBIT or OKX account state or candle feeds.

## Offline input bundle and CLI

Run the integrated candidate-scan-to-Paper lifecycle path with:

```bash
python scripts/run_paper_lifecycle_replay.py --input replay_bundle.json --output replay_report.json
```

The accepted JSON contract is documented in `schemas/paper_lifecycle_replay_bundle.v1.schema.json`. It has separate collections for the two different market-clock boundaries:

- `market_history`: complete, venue-local OHLCV series by symbol and timeframe. Do not combine MAIN/Binance candles with BYBIT or OKX venue histories. Include BTCUSDT 1h candles for the BTC crash guard.
- `decision_snapshots`: the ticker quote captured at each actual scan decision (price, bid, ask, quote-currency volume, spread, data source and capture timestamp). MAIN candidates must identify the Binance-only source. Hosted candidates additionally need ticker, 5m/15m/1h/4h and BTC ticker / BTC 1h receipt timestamps.
- `market_breadth_snapshot`: one complete timestamped MTF record for every expected symbol, including BTCUSDT, with each symbol's own capture timestamp and source. It must describe one aligned scan cycle, not a mixture of old scores.
- `execution_market_conditions`: market context at the next 5m bar OPEN, used for Part-6 entry approval and modeled BUY fills.
- `bar_market_conditions`: market context at each 5m bar CLOSE while a position is open, used for Trade Manager mark/exit evaluation. It is separate from entry-open context.
- `actual_paper_outcomes`: optional original outcome rows carrying the exact `position_id`; comparison never infers a match by symbol or nearby time.

The runner reports `market_context_carry_forward_count` and `replay_data_warnings`. Any carried-forward bar context means the exit path did not have exact point-in-time market inputs; that run is not eligible for performance conclusions. Likewise, open positions at the end of the sample and ambiguous OHLC exits are reported rather than silently converted into closed outcomes.

### Existing archive sufficiency

The current Entry v2 capture format persists the scenario and only a short closed-candle window (8 bars per timeframe). It does not persist the full 100-bar 15m / decision-history needed to recompute the strategy score, the full-universe breadth snapshot, or all ticker / feed-receipt fields required by this replay contract. Therefore the existing Neon `ENTRY_V2_CAPTURE` rows and actual Paper outcomes are valuable for retrospective descriptive analysis and exact outcome joins, but they are not, by themselves, sufficient to reconstruct a full historical production decision. Do not fill those gaps with guessed prices, reconstructed current feeds, or time-proximity joins.

The CLI is offline-only: it reads the supplied local JSON bundle and writes a local report. It does not query Neon, Render, Railway, exchange endpoints, or any Paper account.


### BTC Recovery overlay — exact replay boundary still missing

Production evaluates BTC Recovery for BTCUSDT only, after the active profit-protection check and before the Part-8 exit watchdog. Its eligibility conditions are all required:

- latest BTC strategy snapshot has `swing_score >= 80`, `swing_signal == BUY`, and `rsi5m <= 45`;
- either `EMA100_TREND` is present in `swing_reasons` or `mtf_aligned_bullish` is true;
- the venue's BTC crash guard is not active;
- the BTC position's current gross price return is negative, but no worse than the configured 1.20% drawdown limit;
- the current BTC mark is at or below the position's existing stop.

When eligible, production moves the stop to `entry_price * (1 - 1.20%)`, changes the position to `HOLD`, and records `BTC_RECOVERY_OVERLAY` metadata before invoking the normal Trade Manager exit watchdog. MAIN uses its latest BTC score and the most recent BTC 1h crash-guard result. Hosted labs use their own venue's latest BTC score, current BTC mark, and a BTC 1h receipt that must be no more than 180 seconds old; their BTC ticker must also be fresh.

A 5m OHLC bar alone cannot safely reproduce this overlay. The overlay runs on a scan-time current mark before the exit watchdog, while the low/high fields summarize an unknown intrabar path. Resolving a historical low through the old stop before applying the overlay would force-close a position that production might have moved to the emergency stop; applying the overlay first without the scan-time mark could instead revive a stop that had already executed. Either shortcut can materially bias exits.

A parity-grade BTC Recovery replay therefore needs an ordered scan-event tape, separate from entry candidates, with at least:

1. the scan timestamp and captured BTC ticker price for that venue;
2. the recomputed / captured BTC strategy fields (`swing_score`, `swing_signal`, `rsi5m`, `swing_reasons`, `mtf_aligned_bullish`);
3. the BTC crash-guard result and the closed 1h candle window it was derived from;
4. hosted BTC ticker and BTC 1h feed receipt timestamps (plus venue-local freshness evidence);
5. the BTC position's mark and existing stop immediately before the overlay / watchdog sequence.

The ordered event tape must be replayed between the finer-grained price observations that can trigger stops. Until that evidence exists, this implementation deliberately does not run BTC Recovery and reports `exit_overlay_coverage.btc_recovery = NOT_REPLAYED_REQUIRES_SCAN_EVENT_TAPE`. It must not be inferred from the nearest 5m candle or a later score snapshot.
