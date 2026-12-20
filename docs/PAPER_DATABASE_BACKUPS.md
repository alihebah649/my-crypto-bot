# Paper database backups: Render, Neon and Cloudflare R2

## Roles

- Each Render service writes only to its own Render PostgreSQL database.
- Neon is the historical/research archive. It is not used by the trading loop.
- Cloudflare R2 stores independent, compressed, immutable recovery snapshots. R2 is not used by the trading loop.

The R2 worker snapshots only these allow-listed tables:

- \`paper_evidence\`
- \`paper_runtime_state\`
- \`paper_position_history\`
- \`paper_position_history_meta\`
- \`paper_archive_bootstrap\`

Credentials, environment variables, market-data caches, and source files are never included.

## Cloudflare setup

1. Create an R2 Standard bucket dedicated to this bot, for example \`my-halal-paper-backups\`.
2. Create an R2 API token with **Object Read & Write**, scoped to that bucket only. The worker needs read/list/write/delete permissions to verify uploads and retain the newest two snapshots.
3. Keep the Access Key ID and Secret Access Key private. Do not commit them or paste them into chat.
4. Copy the Cloudflare Account ID and bucket name.

R2 encrypts stored objects at rest automatically and the S3 client uploads over HTTPS. This implementation does not add separate client-side encryption; the bucket-scoped token must therefore remain private and limited to this bot's backup bucket.

R2 Standard currently includes 10 GB-month storage, 1 million Class A requests and 10 million Class B requests per month. Egress is free. Usage above the allowance is billed, so the worker also keeps a project-prefix budget below the free storage allowance and retains only two complete snapshots per service.

## Render environment variables

Add the following variables to **each of the three Render services**. Use the same bucket-scoped R2 token, or separate tokens all scoped to the same bucket.

| Variable | Value |
|---|---|
| \`PAPER_R2_ACCOUNT_ID\` | Cloudflare Account ID |
| \`PAPER_R2_ACCESS_KEY_ID\` | R2 Access Key ID |
| \`PAPER_R2_SECRET_ACCESS_KEY\` | R2 Secret Access Key |
| \`PAPER_R2_BUCKET\` | Dedicated R2 bucket name |
| \`PAPER_R2_PREFIX\` | \`my-halal-trading-bot\` |

Optional controls:

| Variable | Default | Meaning |
|---|---:|---|
| \`PAPER_R2_BACKUP_INTERVAL_SECONDS\` | 43200 | 12-hour backup interval; bounded to 6 hours–7 days |
| \`PAPER_R2_KEEP_SNAPSHOTS\` | 2 | Retain the newest 2–4 verified snapshots per service |
| \`PAPER_R2_MAX_STORED_BYTES\` | 8589934592 | Stop before the project prefix exceeds 8 GiB |

The R2 worker is disabled until all four required credentials/identifiers are present. It does not prevent Paper market-data processing if R2 is temporarily unavailable. However, **database rotation must remain blocked unless a fresh, verified R2 snapshot exists**.

## Bootstrap and recovery

For a newly created monthly Render database, set:

\`PAPER_ARCHIVE_BOOTSTRAP_ON_START=1\`

The startup bootstrap first tries Neon. If Neon cannot be reached or the import fails, it tries the newest integrity-verified R2 snapshot for the same Render service ID and venue. If neither source can be restored, startup fails closed rather than silently creating a fresh Paper account.

The local Render database receives a completion marker only after row counts and the account/history manifests have been checked. The archive worker refuses to upload an unbootstrapped database.

## Verification

Each table is exported as compressed JSON Lines. The worker computes SHA-256 and byte/row counts, uploads each object, reads it back to verify the checksum, and uploads the manifest last as the snapshot commit marker. Restore verifies every object before changing the destination database.

R2 backup keys are unique per service and snapshot. The worker prunes older snapshots only after a newer complete snapshot is verified. It never deletes the newest two complete snapshots to force storage under the budget.

## Important operational boundary

This PR adds the backup/restore code, but does not create the R2 bucket, add credentials, or change Render service environment variables. Those remain explicit setup steps. Automated Render database deletion/recreation and environment-variable rotation are a later stage; they must use a separate narrowly scoped Render API token and must not run until R2 restore has been tested end-to-end.
