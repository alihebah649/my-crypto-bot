# Hosted Paper Scan-Event Tape

## Purpose

The BYBIT and OKX hosted Paper labs now emit an append-only, venue-isolated scan-event record whenever a BTCUSDT Paper position reaches the overlay evaluation point. This provides the missing scan-time inputs needed to audit BTC Recovery without inferring them from neighboring 5-minute candles.

The record is diagnostic evidence only. No trading code reads it. It does not change entry authorization, thresholds, risk sizing, stop placement, BTC crash detection, profit protection, BTC Recovery eligibility, Trade Manager decisions, or Paper execution.

## Evidence storage

Events are stored in the existing `paper_evidence` table through `PostgresEvidenceStore`, under separate evidence types:

- `PAPER_LAB_SCAN_EVENT_BYBIT_HOSTED_LAB`
- `PAPER_LAB_SCAN_EVENT_OKX_HOSTED_LAB`

The `capture_id` is unique per venue, position and scan cycle. It is deliberately distinct from `position_id`: one position can produce many scan events, and evidence-store idempotency must not collapse them into one record.

No new database table or migration is introduced. Each hosted lab writes only its own venue's events. Monitor-only labs use a disabled no-I/O sink.

## Captured data

Each record captures:

- venue and cycle identity, scan observation time and evaluation status;
- the position mark, entry, stop, peak, PnL and status immediately before overlays;
- the venue ticker snapshot and its `received_at` timestamp;
- the BTC feed readiness/crash result and the last three confirmed closed 1h BTC candles, including close and receipt timestamps;
- the relevant BTC swing-score fields and the time the cached score was last recomputed, so score age is visible rather than assumed fresh;
- the profit-protection snapshot and whether it short-circuited BTC Recovery;
- BTC Recovery eligibility, the existing-stop condition, whether the overlay actually applied, and the resulting emergency stop;
- the order in which profit protection, BTC Recovery and the Part-8 exit watchdog are evaluated.

A scan skipped because the venue cannot provide fresh prices is explicitly recorded as `SKIPPED_STALE_VENUE_MARK`. If venue prices are fresh but the venue-local BTC crash context is not ready, the event is recorded as `SKIPPED_BTC_CONTEXT_UNAVAILABLE`. Neither status is represented as a valid Recovery evaluation.

## Ordering and execution safety

The scan record is assembled from the pre-overlay position and feed snapshots. The existing overlay and Trade Manager watchdog run in their original order. Evidence is appended after exit handling so a diagnostic database write does not delay a stop or exit decision. A failed evidence write is logged but never blocks or changes Paper lifecycle behavior.

The per-position BTC score age is evidence, not an additional freshness gate. The current cached score behavior is unchanged in this work.

## Replay limitations

This event tape closes the missing scan-time BTC Recovery evidence gap for future BYBIT/OKX hosted Paper cycles. It does not retroactively reconstruct old events, supply tick-by-tick market history, or by itself establish full production parity. A lifecycle replay must still join events by exact `position_id`, preserve event time/order, compare actual Paper outcomes, and report any remaining intrabar ambiguity.

The offline replay harness remains separate and must continue to report `production_parity_status=NOT_ESTABLISHED` until all required history and lifecycle fixtures have been reconciled.
