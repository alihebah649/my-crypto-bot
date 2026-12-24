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
- It accepts an entry candidate only after an external profile adapter has approved it. Part-6 sizing/approval and the actual Trade Manager open/close lifecycle then run unchanged.
- It separates the reference price used by risk from the adverse modeled fill price used by the Paper adapter, so fee/PnL accounting is performed by the actual runtime on the modeled fill.
- It applies SELL spread/slippage only at the replay gateway boundary. It does not patch the production adapter or runtime code.
- It requires synchronized bars for every active symbol before evaluating a batch; this prevents another position from being checked against a stale prior-bar mark.
- Its adverse-first OHLC sequence and gap-through-stop handling are explicit assumptions, not proof of the true intrabar path.

### Not yet complete

The lifecycle adapter is a meaningful integration step, but it is **not yet a complete production-profile replay**. It does not yet invoke all of MAIN's and hosted OKX/BYBIT's separate pre-risk orchestration (strategy routing, Brain context rules, freshness/cooldown/economics gates, execution-market alignment, or their different overlays). Its entry method is intentionally named `open_approved_candidate` to make this boundary explicit.

The next integration stage must create separate MAIN and hosted profile adapters that call the same production decision functions without importing side-effectful service entrypoints. Then known historical Paper fixtures must reproduce entry decisions, quantities, fees, close reasons, and net PnL before the engine can be used to judge strategy quality.

## Validation gates before strategy conclusions

1. Exact as-of candle alignment and no-lookahead tests pass.
2. The replay composes only the concrete PAPER adapter and never initializes a DB/network adapter.
3. Known open/close fixtures reproduce Trade Manager quantities, fees, statuses and net PnL.
4. Gap fills and intrabar ambiguity are reported and tested.
5. MAIN/OKX/BYBIT and SCALP/SWING profiles remain separate.
6. The profile replay matches actual Paper outcomes within declared fill-model assumptions.
7. Only after parity: Walk-forward, lookahead/recursive analysis and Monte Carlo.

No replay finding authorizes a production strategy, risk, exit or execution change by itself.
