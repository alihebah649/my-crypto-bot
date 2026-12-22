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

A Free Render Postgres database expires 30 days after creation. Render permits only one active Free Postgres instance per workspace. An expired database becomes inaccessible and can be upgraded during Render's 14-day grace period before deletion.

Because the workspace allows only one active Free Postgres instance, a replacement is created after the source database expires; this is not a zero-downtime process. The opt-in controller described below archives and verifies the service-specific data before expiry, then creates and restores the replacement. Keep the expired source resource through its grace period; the controller does not delete it.

## Opt-in automated Free database rotation

The repository now includes a per-service rotation controller. It is disabled by default and does nothing unless `PAPER_DATABASE_ROTATION_ENABLED=1`.

Configure the following per MAIN, OKX, and BYBIT Render service. The Render API key must be unique to its workspace. The four runtime/cutover variables identified below must be direct service variables; the archive URL, API key, and opt-in switch may be stored in a service-specific linked environment group:

| Variable | Required value |
|---|---|
| `RENDER_API_KEY` | Render API key scoped only to that service's workspace, with the minimum permissions to read/create Postgres, read the service's direct environment variables, update its environment variables, and trigger its deploy |
| `PAPER_RENDER_POSTGRES_ID` | Current Render Postgres ID owned by that service |
| `PAPER_DATABASE_ROTATION_ENABLED` | Leave `0` until the service's Render DB DSN and archive are correctly wired; set to `1` only after a successful rehearsal |
| `PAPER_EVIDENCE_DATABASE_URL` | The service's current Render internal Postgres URL |
| `DATABASE_URL` | Same current Render internal Postgres URL |
| `PAPER_ARCHIVE_DATABASE_URL` | Neon archive URL |
| `PAPER_ARCHIVE_BOOTSTRAP_ON_START` | Keep the existing value; the controller sets `1` on the replacement before deploy |

The four service variables `PAPER_EVIDENCE_DATABASE_URL`, `DATABASE_URL`, `PAPER_RENDER_POSTGRES_ID`, and `PAPER_ARCHIVE_BOOTSTRAP_ON_START` must exist as direct service variables. Render's service-level environment-variable API does not update variables inherited only from a linked environment group. The controller refuses the cutover when any required direct key is missing.

Each service discovers its workspace, database region, PostgreSQL version, and Render environment from its current Postgres resource. It creates a uniquely named Free replacement only after the current Free database has expired, reuses that replacement on retries, waits until its status is `available`, then updates only the four required direct service variables and triggers a deploy. The replacement inherits the current database's region, PostgreSQL version, workspace, and environment.

### Cutover gates

1. During the last 30 minutes before expiry, the controller runs a final Render-to-Neon sync and compares row counts plus deterministic content fingerprints. MAIN also verifies its runtime snapshot, position history, and complete history manifest. OKX and BYBIT each verify their own lab-state record. The receipt is written to Neon only after every check matches.
2. After expiry, the controller requires a receipt for the exact service, venue, source Postgres ID, and expiry time. It must have been verified during the final 20 minutes before expiry. That receipt remains usable after expiry because Render makes the expired source database inaccessible, so it cannot accept further writes. No receipt means no replacement cutover.
3. The replacement is bootstrapped from the Neon slice for that venue. The normal bootstrap verification must succeed before the rotation state is marked `COMPLETE`.
4. The old database is **not deleted** by this controller. Render's Free Postgres policy makes an expired database inaccessible and provides a 14-day upgrade grace period before deletion. Keeping deletion out of this automation avoids an irreversible action.

The normal monitor interval is 15 minutes. During the final catch-up window it syncs every five minutes, but schedules the next pass no later than the start of the final three-minute fingerprint window; fingerprint failures and replacement provisioning are retried every 60 seconds. On a service startup after expiry, preflight waits up to two minutes for an already-created replacement to become available before allowing bootstrap to continue. If provisioning still has not completed, startup fails closed. These are control-plane checks, not market-data polling.

### Failure behavior

- Neon unavailable, stale/incomplete archive receipt, a venue mismatch, an unknown DB state, a missing direct env var, or insufficient Render API permissions all block rotation.
- Environment updates are applied individually, never by replacing the service's entire environment-variable list. If a later update or deploy trigger fails, completed updates are rolled back to their previous values.
- A failed bootstrap stops service startup rather than creating an empty Paper account.
- The monitor runs inside its own Render service. If that service is suspended or out of Free instance hours during the final archive window, it cannot create a fresh receipt; a later startup will fail closed rather than rotate from stale Neon data.
- The existing database is retained; the controller never deletes it or any archive records.
- This controller is not zero-downtime on the Free plan. The source DB becomes inaccessible at expiry, and the replacement is created afterwards.

Render references: [Free Postgres limits and expiry](https://render.com/docs/free), [Create Postgres API](https://api-docs.render.com/reference/create-postgres), [Retrieve connection info](https://api-docs.render.com/reference/retrieve-postgres-connection-info), [Update one service environment variable](https://api-docs.render.com/reference/update-env-var), and [Trigger deploy](https://api-docs.render.com/reference/create-deploy).

This code change does not provision API keys, alter any Render environment, create databases, or trigger deployments. The controller remains disabled until each service is deliberately configured.

## Safety boundaries

- PAPER_ONLY remains mandatory.
- SCALP=65 and SWING=80 remain unchanged.
- MAIN, OKX, and BYBIT account/evidence state stays isolated.
- Neon is the sole historical archive; Cloudflare R2 is not part of this design.
- No database is silently initialized empty after a failed bootstrap.
