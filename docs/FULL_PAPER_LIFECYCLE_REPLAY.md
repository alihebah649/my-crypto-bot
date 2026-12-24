# Full Paper Lifecycle Replay — Engineering Contract

## Objective

Build an offline, deterministic replay of the bot's actual Paper lifecycle:

1. closed historical market data at a defined decision timestamp;
2. the same strategy and lane-specific entry gates used by the selected production profile;
3. Part-6 risk approval and sizing;
4. Part-7/Core Paper fill, with explicit historical spread/slippage assumptions;
5. the existing Trade Manager position lifecycle and exit policy;
6. fees, realized net PnL, and a comparison against the actual Paper outcome.

This is a research tool, not a new production trading path. It must not write to Render/Neon, call exchange order endpoints, mutate Paper state, or enable Live execution.

## Verified production path

### MAIN

- `shadow_main.py` embeds `shadow_main_base.py`, which wraps `shadow_main_legacy.py`.
- Market data is assembled into 5m / 15m / 1h / 4h inputs and passed to `dual_mode_strategy.score_symbol`.
- MAIN has a dual-lane orchestration path: if both lane signals are BUY, the wrapper can request both SCALP and SWING positions independently.
- The current `shadow_main.py` orchestrator adds the guarded Brain pre-risk gate, entry-economics checks, outcome attribution/evidence and Paper-only overlays around the legacy cycle.
- Opening flows through `ShadowTradeManagerRuntime.open_position` -> Part-6 `CoreRiskGateway` -> `PositionManagementFacade` -> `CoreExecutionGateway` -> `PaperExecutionAdapter`.
- Exits flow through the MAIN overlay/watchdog orchestration -> `ExitPolicyPositionRiskManager` -> `PositionController` -> Core execution -> Paper adapter.

### Hosted BYBIT / OKX labs

- `core/hosted_paper_labs.py::_VenueLab._try_entry` owns hosted entry orchestration.
- It explicitly checks 5m freshness, lane context, duplicate lane positions, loss cooldown, price/ATR, BTC crash context, target economics and guarded Brain authority before calling the same Trade Manager runtime boundary.
- `_VenueLab._update_positions` updates only that venue's fresh mark prices, applies the existing Paper profit-protection / BTC recovery overlays, then runs the Trade Manager exit watchdog.
- Hosted entry selection differs from MAIN: `_entry_modes` selects one lane when both lanes signal BUY, while MAIN can submit both lanes. The replay must represent this distinction rather than silently normalizing it.

### Shared execution and lifecycle semantics

- `PaperExecutionAdapter` fills synchronously at the request price and deducts its configured fee on each BUY/SELL notional. Its own execution result reports no modeled market slippage.
- The Trade Manager maintains position quantities, stop/target state, fee accounting, realized PnL and lifecycle history. The execution gateway is the only path that should complete a Paper close.
- The controller can account for partial fills, but the built-in Paper adapter normally returns a full synchronous fill. A replay must not invent partial fills unless a separate, explicit fill model is supplied.
- The manager uses `time.time()` for entry age, recovery duration and lifecycle timestamps. Historical replay therefore needs a virtual clock; wall-clock timestamps would corrupt multi-day holding/recovery behavior.

## Replay rules

### No lookahead

- A decision at timestamp T may consume only candles with `is_closed == True` and `close_time_ms < T`.
- 5m remains the trigger/decision timeline; 15m, 1h and 4h are independently aligned to the same T.
- A signal observed at a candle close must not be filled using a price from earlier in that candle. The research runner will expose an explicit fill policy; next-bar-open is the conservative default, with same-close available only as a clearly labeled production-parity comparison.

### Historical fills

- BUY and SELL use explicit fee, half-spread and adverse-slippage assumptions; these are replay parameters, not changes to PaperExecutionAdapter.
- For long positions, a gap below a stop is priced from the bar open rather than the stale stop level.
- If stop and target are both touched inside one OHLC candle and no finer-grained data is available, stop is assumed first. The report must count and disclose these ambiguous bars.
- Trailing exits require a consistent intrabar ordering and must not use a candle's high to improve the fill before checking a stop that was already touchable earlier in that same bar.
- Every report records the exact fill model and the assumptions used.

### Result integrity

- Report MAIN, BYBIT and OKX separately; never pool their portfolio state.
- Report SCALP and SWING separately; never pool their lane metrics.
- Keep all attempted candidates, gate rejections, risk rejections, fills, open positions and closed outcomes in separate counts.
- Use actual Paper net PnL after fees for the comparison baseline. Never call a simulated alternative an actual result.
- Record unmatched/ambiguous capture links instead of time-based guessing.
- Strategy and exit decisions remain unchanged. Only the replay market-data, clock and fill boundary may be virtualized.

## Current implementation slice

`engine/paper_lifecycle_replay.py` currently provides the first deterministic primitives:

- strict closed-candle validation and chronological non-overlap checks;
- an as-of selector that excludes the candle closing at or after the decision time;
- an explicit fee / half-spread / adverse-slippage fill calculator;
- conservative LONG OHLC stop/target resolution, including gap-through-stop behavior and same-bar ambiguity flags;
- a process-local virtual clock for offline, single-threaded replay. It restores the original wall clock even when replay raises.

These primitives do not yet claim a complete lifecycle simulation. The next integration stage must wire two separate production-profile entry adapters (MAIN and hosted labs) into the actual Trade Manager runtime, and then prove that deterministic replay reproduces known Paper lifecycle fixtures before it can be used for strategy evaluation.

## Validation gates before strategy conclusions

1. Exact as-of candle alignment and no-lookahead tests pass.
2. Paper-only runtime composition is asserted; no network/database adapter is accepted.
3. Known open/close fixtures reproduce Trade Manager fees, quantity, status and net PnL.
4. Same-bar stop/target ambiguity and gap fills are reported and tested.
5. MAIN/OKX/BYBIT and SCALP/SWING cohorts are isolated.
6. Walk-forward and Monte Carlo analysis run only after replay parity is established.

No replay finding authorizes a production strategy, risk, exit or execution change by itself.
