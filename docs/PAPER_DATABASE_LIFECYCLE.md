# Paper database lifecycle: Render operations and Neon archive

## Data ownership

Each Paper service has one authoritative Render PostgreSQL database:

- MAIN stores MAIN/Binance Paper state and evidence.
- OKX stores only OKX Paper state and evidence.
- BYBIT stores only BYBIT Paper state and evidence.

Neon is the historical archive and research source. It is not the operational database for the trading loop.

## Environment contract

Configure these values on each Render service:

| Variable | Required value | Purpose |
|---|---|---|
| `PAPER_EVIDENCE_DATABASE_URL` | That service's own Render internal PostgreSQL URL | Runtime evidence and Paper account state |
| `DATABASE_URL` | Same Render internal PostgreSQL URL | Compatibility for code paths that read the standard DSN |
| `PAPER_ARCHIVE_DATABASE_URL` | Neon archive PostgreSQL URL | Bootstrap source and archive destination |
| `PAPER_ARCHIVE_BOOTSTRAP_ON_START` | `1` | Restore the service's archive slice before Paper runtime startup |

Never put the Neon URL in `PAPER_EVIDENCE_DATABASE_URL` or `DATABASE_URL`. The runtime DSN takes precedence from `PAPER_EVIDENCE_DATABASE_URL`, then `DATABASE_URL`.

Keep the Neon URL only in `PAPER_ARCHIVE_DATABASE_URL`. Do not paste database URLs or passwords into chat or commit them to Git.

## New database bootstrap and platform isolation

Bootstrap is resumable and fail-closed. It imports the required records from Neon before the local Render account may initialize:

- OKX database imports only evidence types tagged with the OKX namespace, including the OKX lab-state record.
- BYBIT database imports only evidence types tagged with the BYBIT namespace, including the BYBIT lab-state record.
- MAIN imports MAIN/legacy evidence while excluding the OKX and BYBIT namespaces; MAIN's runtime-state and position-history rows are also copied separately.

The scope is enforced by the venue filter in `core/paper_database_archive_bootstrap.py` and regression-tested in `tests/test_paper_database_archive_sync.py`. A bootstrap completion marker is written only after row-count and account-state verification. A completed bootstrap is a no-op on later restarts.

If Neon cannot be read or the required service-specific state is missing, startup must stop. It must not initialize an empty Paper account and must not import another platform's records as a fallback.

## Ongoing archive sync

After successful bootstrap, the archive worker incrementally syncs the Render database to Neon. It uses stable per-service IDs and persisted cursors, with idempotent upserts. The normal default interval is six hours and can be bounded/configured using `PAPER_ARCHIVE_SYNC_INTERVAL_SECONDS`.

The archive worker does not run if either the Render runtime DSN or `PAPER_ARCHIVE_DATABASE_URL` is missing. It is outside the strategy, risk, execution, and Trade Manager decision path.

## Render Free database lifecycle limitation

A Free Render Postgres database expires 30 days after creation. Render permits only one active Free Postgres instance per workspace. The current code does **not** automatically create a replacement database, update the service connection URL, or trigger the required redeploy.

Until a separately tested rotation controller is added, the operator must schedule the archive/rotation procedure before the expiry date. Never delete or allow the old database to expire until the archive is current and the service-specific restore has been verified. Free database replacement may require downtime because the workspace's one-Free-Postgres limit prevents relying on two active Free databases at once.

## Safety boundaries

- PAPER_ONLY remains mandatory.
- SCALP=65 and SWING=80 remain unchanged.
- MAIN, OKX, and BYBIT account/evidence state stays isolated.
- Neon is the sole historical archive; Cloudflare R2 is not part of this design.
- No database is silently initialized empty after a failed bootstrap.
