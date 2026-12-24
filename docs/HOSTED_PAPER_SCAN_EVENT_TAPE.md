# Hosted Paper Scan-Event Tape

## Purpose

The BYBIT and OKX hosted Paper labs now emit a venue-isolated scan-event record whenever a BTCUSDT Paper position reaches the overlay evaluation point. The evidence stream is append-style while records remain within the configured retention bound. This provides the missing scan-time inputs needed to audit BTC Recovery without inferring them from neighboring 5-minute candles.

The record is diagnostic evidence only. No trading code reads it. It does not change entry authorization, thresholds, risk sizing, stop placement, BTC crash detection, profit protection, BTC Recovery eligibility, Trade Manager decisions, or Paper execution.

## Evidence storage

Events are stored in the existing `paper_evidence` table through `PostgresEvidenceStore`, under separate evidence types:

- `PAPER_LAB_SCAN_EVENT_BYBIT_HOSTED_LAB`
- `PAPER_LAB_SCAN_EVENT_OKX_HOSTED_LAB`

The `capture_id` is unique per venue, position and scan cycle. It is deliberately distinct from `position_id`: one position can produce many scan events, and evidence-store idempotency must not collapse them into one record.

No new database table or migration is introduced. Each hosted lab writes only its own venue's events. Monitor-only labs use a disabled no-I/O sink.

## Retention boundary

Each venue's scan-event evidence store is configured with `max_records=50_000`. This is a bounded history, not a permanent archive: when the count exceeds the cap, `PostgresEvidenceStore` deletes the oldest records for that venue's evidence type until the configured limit is restored.

The hosted labs manage open positions once per MAIN cycle; the normal MAIN loop is approximately 30 seconds. At that cadence, one continuously active BTCUSDT Paper position produces about 2,880 scan events per day and would reach 50,000 records in about 17.4 days. Two simultaneously active BTCUSDT positions (for example, one SCALP and one SWING) produce about 5,760 events per day and would reach the cap in about 8.7 days. These are theoretical horizons assuming every cycle runs and records are written; actual retention depends on position duration and cycle cadence.

The payload byte volume has not yet been measured. Before enabling this capture on a real hosted Paper cycle, measure actual rows and bytes over a controlled window, then choose a retention or archival approach compatible with the available Neon quota. Do not treat this bounded stream as an indefinite historical archive.

## Captured data

Each record captures:

- venue and cycle identity, scan observation time and evaluation status;
- the position mark, entry, stop, peak, PnL and status immediately before overlays;
- the venue ticker snapshot and its `received_at` timestamp;
- the BTC feed readiness/crash result and the last three confirmed closed 1h BTC candles, including close and receipt timestamps;
- the relevant BTC swing-score fields and the time the cached score was last recomputed, so score age is visible rather than assumed fresh;
- the profit-protection snapshot and whether it short-circuited BTC Recovery;
- BTC Recovery eligibility, the existing-stop condition, whether the overlay actually applied, and the resulting emergency stop;
- the order in which profit protection, BTC Recovery and the Part-8 exit watchdog are evaluated;
- the actual post-watchdog result for that BTC position, including final status, close reason/price/time, stop-fill attribution and any latest partial-exit fill.

A scan skipped because the venue cannot provide fresh prices is explicitly recorded as `SKIPPED_STALE_VENUE_MARK`. If venue prices are fresh but the venue-local BTC crash context is not ready, the event is recorded as `SKIPPED_BTC_CONTEXT_UNAVAILABLE`. Neither status is represented as a valid Recovery evaluation.

## Ordering and execution safety

The scan record begins with the pre-overlay position and feed snapshots. The existing overlay and Trade Manager watchdog run in their original order. After the watchdog finishes, the event is enriched from the same `position_id` with its actual post-watchdog result; a position already closed by profit protection is explicitly marked as not evaluated by Part-8. Evidence is appended only after exit handling so a diagnostic database write does not delay a stop or exit decision. A failed evidence write is logged but never blocks or changes Paper lifecycle behavior.

The per-position BTC score age is evidence, not an additional freshness gate. The current cached score behavior is unchanged in this work.

## Replay limitations

This event tape closes the missing scan-time BTC Recovery evidence gap for future BYBIT/OKX hosted Paper cycles. It does not retroactively reconstruct old events, supply tick-by-tick market history, or by itself establish full production parity. A lifecycle replay must still join events by exact `position_id`, preserve event time/order, compare actual Paper outcomes, and report any remaining intrabar ambiguity.

The offline replay harness remains separate and must continue to report `production_parity_status=NOT_ESTABLISHED` until all required history and lifecycle fixtures have been reconciled.
