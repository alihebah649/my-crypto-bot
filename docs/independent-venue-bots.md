# Independent Binance, OKX and Bybit Paper bots

## Target deployment layout

Use three separate Render Hobby workspaces:

- Existing MAIN workspace: Binance Paper bot only.
- OKX workspace: one standalone OKX Paper bot web service.
- Bybit workspace: one standalone Bybit Paper bot web service.

Each service owns its own process, public market-data connections, market scan, Paper account, position repository, Trade Manager runtime and venue-specific evidence. No OKX or Bybit market feed is proxied through MAIN. The three services share only the Telegram bot/chat and the same Neon project.

Each Render workspace has its own Free runtime-hour and outbound-bandwidth allowance. Keep exactly one always-on Free web service in each new workspace. A 31-day month uses about 744 of the 750 runtime hours for one continuously running service.

Neon is a single shared project, not three independent quotas. Storage, compute and public network transfer remain shared by Binance, OKX and Bybit.

## Deployment configuration

Create one Free web service in each new workspace from the same GitHub repository, branch main:

| Setting | OKX service | Bybit service |
|---|---|---|
| Service name | my-crypto-bot-okx | my-crypto-bot-bybit |
| Runtime | Python | Python |
| Region | Frankfurt | Frankfurt |
| Plan | Free | Free |
| Instances | 1 | 1 |
| Root directory | repository root | repository root |
| Build command | pip install -r requirements.txt | pip install -r requirements.txt |
| Start command | python venue_paper_bot.py | python venue_paper_bot.py |
| Health check path | /healthz | /healthz |
| Auto deploy | Off during cutover | Off during cutover |

Set these environment variables separately on each service:

- PAPER_VENUE = OKX on the OKX service, BYBIT on the Bybit service.
- PAPER_EVIDENCE_DATABASE_URL = the same Neon connection string used by MAIN.
- TELEGRAM_BOT_TOKEN = the same Telegram bot token used by MAIN.
- TELEGRAM_CHAT_ID = the same destination chat used by MAIN.
- PAPER_HOSTED_LAB_ALLOW_ENTRIES = 0 during initial feed-only validation; change to 1 only at cutover.
- PAPER_LOOP_SECONDS = 30.
- PAPER_HOSTED_LAB_SCAN_BATCH = 4.
- PAPER_INITIAL_CASH = 1000.0.
- PAPER_FEE_RATE = 0.001.

The entrypoint forcibly sets PAPER_HOSTED_LAB_TICKER_TRANSPORT=REST_POLL and PAPER_HOSTED_LAB_TICKER_POLL_INTERVAL_SECONDS=30, even if conflicting values are configured. This is intentional: do not re-enable ticker WebSockets or the previous 5-second poll interval.

Market-data transports remain:

- Bybit: 22 Spot symbols, candle WebSockets for 5m/15m/1h/4h, 30-second per-symbol REST ticker polling.
- OKX: 22 Spot symbols, business WebSocket candles for 5m/15m/1h/4h, public ticker WebSocket disabled, 30-second per-symbol REST ticker polling.
- Each venue expects 88 candle series and 22 current tickers.

The service never signs into a trading account and never sends exchange orders. The HostedPaperLabRunner remains the Paper entry, Risk, Trade Manager and exit authority.

## Safe cutover sequence

Do not enable Paper entries in the standalone services while MAIN still hosts the same Bybit and OKX labs. Both sides intentionally use the existing venue-specific evidence identities to continue the current Paper accounts, so concurrent writers could overwrite the same mutable state record or duplicate outcomes.

1. Create both services with PAPER_HOSTED_LAB_ALLOW_ENTRIES=0.
2. Verify each service reaches healthy status and its market-data diagnostics show 22/22 tickers, 88/88 candle series, current prices below the 30-second staleness boundary, zero ticker-poller errors and no parse errors.
3. Configure the two UptimeRobot monitors, then confirm they hit the lightweight endpoint.
4. Stop the old hosted Bybit and OKX labs on MAIN by setting PAPER_HOSTED_VENUE_LABS=0. Keep Binance running. Verify MAIN reports the hosted labs disabled and its Binance data path remains healthy.
5. Set PAPER_HOSTED_LAB_ALLOW_ENTRIES=1 on each standalone venue service. This permits Paper simulation only, not real exchange orders.
6. Confirm each service restored its previous venue-specific Neon Paper state and evidence namespaces. Check balances and open positions before considering cutover complete.

If a standalone service fails its feed or database restore checks, leave its Paper-entry opt-in disabled and fix the issue before proceeding.

## UptimeRobot

Create one five-minute HTTP(S) monitor per service:

- OKX: https://YOUR-OKX-SERVICE.onrender.com/health/uptime
- Bybit: https://YOUR-BYBIT-SERVICE.onrender.com/health/uptime

The /health/uptime endpoint returns a small liveness response and does not query Neon or either exchange. Render's own health check should use /healthz, which includes the runtime status.

## Neon storage and transfer controls

The shared paper_evidence table remains divided by evidence_type and venue:

- PAPER_LAB_STATE_OKX and PAPER_LAB_STATE_BYBIT: one compressed, mutable snapshot per venue.
- PAPER_OUTCOME_OKX_HOSTED_LAB and PAPER_OUTCOME_BYBIT_HOSTED_LAB: append-only closed Paper outcomes.
- ENTRY_V2_CAPTURE_OKX_HOSTED_LAB and ENTRY_V2_CAPTURE_BYBIT_HOSTED_LAB: entry-time shadow evidence.
- PAPER_STRUCTURAL_STOP_COMPARISON_OKX_HOSTED_LAB and PAPER_STRUCTURAL_STOP_COMPARISON_BYBIT_HOSTED_LAB: counterfactual stop-path evidence.

The mutable Paper account snapshot already uses deterministic gzip+base64, is updated only when state changes, omits live market prices and retains active positions plus the existing 40-day closed-position risk window.

Large nested Entry v2 capture and Paper outcome fields are now stored as deterministic gzip+base64 columns inside their JSONB payload. Public read methods transparently restore the original fields, so reports, forensic analysis and structural-stop observers continue to see the same record schema. The queryable top-level identity, venue, position and timestamp fields remain uncompressed.

Postgres evidence retention ceilings stay unchanged in this phase: 10,000 venue outcomes, 2,000 entry captures and 20,000 structural-stop comparison records per evidence type. The store now amortizes retention COUNT queries instead of issuing one for every append. Structural-stop restart recovery fetches only rows tied to positions in that venue's bounded repository instead of downloading the whole history.

Do not lower retention limits or delete old shadow evidence until valid sample counts have been checked. The 50-sample target is an evidence requirement per rule/cohort, not a deletion trigger.

Avoid storing raw ticker snapshots, every candle update or every scan cycle in Neon. Those remain in memory; persist only changed Paper account state, closed outcomes and the required bounded decision evidence.

## Invariants

- All three services remain PAPER_ONLY.
- No real exchange orders are submitted.
- SCALP threshold remains 65; SWING threshold remains 80.
- No Strategy, Risk, Trade Manager, exit or execution rule changes are part of this deployment.
- The Telegram token/chat are shared only for outbound messages; none of the three services polls Telegram updates.
- The two new Render workspaces must stay separate from the MAIN workspace.
- Measure outbound bandwidth separately in all three Render workspaces.
- Monitor Neon storage, public network transfer and compute as one shared budget.
