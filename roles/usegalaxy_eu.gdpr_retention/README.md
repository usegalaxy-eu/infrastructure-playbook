# GDPR/ToS Data Retention pipeline

`files/gdpr_retention.py` implements the GDPR/ToS Data Retention pipeline
(issue #1126) for usegalaxy.eu. It runs monthly on the **dedicated postfix
relay host** (`postfix.bi.privat`), alongside the campaign routing it depends
on. Everything lives under `/opt/gdpr`:

- `gdpr_retention.py` — the pipeline script
- `.pgpass` — read-only credentials for the Galaxy database, deployed by this
  role (mode 0600, owned by the `gdpr` service account this role creates)
- `ledger/gdpr_retention.csv` — append-only audit ledger of every applied action

The pipeline decisions derive exclusively from native Galaxy tables
(`galaxy_user`, `galaxy_session`, `notification`,
`user_notification_association`, `job`) — no external state. The script talks
to the Galaxy API over HTTPS (vaulted `admin_api_key_maintenance`, the same
key the `walle` role uses) and to the database via libpq defaults:
`PGHOST`/`PGUSER`/`PGDATABASE`/`PGPASSFILE` exported by the cron job, so no
credentials appear in the playbook beyond the vaulted password.

Dependencies are managed with **uv**: the script declares them inline
(PEP 723: `celery`, `psycopg2-binary`, `requests`) and runs via
`uv run --script`, so no system Python packages are required. The role
installs `uv`, pre-warms the dependency cache at deploy time, and the cron
job pins `UV_CACHE_DIR` under `/opt/gdpr`.

Stage 3 reuses **Galaxy's own purge machinery**: for every history not yet
purged (or already marked `purged` while still holding unpurged HDAs) it
normalizes any legacy `purged IS NULL` flags on the history's HDAs and
datasets to `FALSE` (Galaxy's `purge_history_datasets` and `user_can_purge`
check `FALSE` strictly and would otherwise skip them), enqueues the same
`purge_history_datasets` celery task that `HistoryManager.purge()` dispatches —
marking HDAs and HDCAs deleted+purged, removing the dataset files from the
object store and recalculating the user's quota — then marks the history itself
deleted+purged in SQL and commits per history. The task is enqueued on
Galaxy's celery broker (`GALAXY_BROKER_URL`, the vaulted
`amqp_internal_connection` from `group_vars/gxconfig.yml`) with
`preserve_owner_update_time=true`, matching Galaxy's own admin-purge
behaviour so the deactivation timestamp that stage 3/4 measure against is
not reset. No raw-SQL marking of datasets, no reliance on later cleanup
jobs, and no dependency on the API being able to list another user's
histories (it cannot — the admin index search matches usernames only).

Stage 3 also removes the account's **credentials and session data**
(API keys, OIDC tokens, password-reset tokens, `activation_token`, and
`galaxy_session` rows — the sessions store IP addresses), which Galaxy's own
purge leaves in place. The session rows are detached first (`job`, `event` and
`user_action` reference them via NO ACTION foreign keys, so the `session_id`
columns are nulled before deletion), then everything is deleted per user.
Stage 3 queries only accounts with pending histories or credentials, so
already-purged accounts drop out and never starve new candidates under
`--limit`.

## Pipeline

```mermaid
stateDiagram-v2
    [*] --> ACTIVE: registration

    ACTIVE --> NOTIFIED: no login for 12 months<br/>(includes accounts inactive 10+ years:<br/>everyone gets an email first)
    NOTIFIED --> ACTIVE: login within 1 month<br/>(notice is "spent")
    NOTIFIED --> DEACTIVATED: no login within 1 month of notice<br/>DELETE /api/users/{id} + deactivation email

    DEACTIVATED --> ACTIVE: admin undelete<br/>(reactivation on request)
    DEACTIVATED --> DATA_DELETED: no login for 6 months after deactivation<br/>histories + datasets purged via Galaxy's purge task<br/>(files removed from the object store)<br/>+ credentials/sessions removed
    DATA_DELETED --> RECORD_PSEUDONYMISED: account shell, inactive 10 years total

    RECORD_PSEUDONYMISED --> [*]: account record pseudonymised<br/>(email/username hashed, password cleared)<br/>COMPLIANCE log entry
```

> The record purge (stage 4) only ever targets accounts that have been
> **deactivated** (stage 2) **and** whose 6-month data-retention window has
> elapsed. An active account is never touched without first receiving an email
> notice and flowing through the deactivation track. Verified end-to-end
> against docker-galaxy 26.1: Galaxy's `UserManager.purge()` does **not**
> delete the row — it **pseudonymises** the account record (email and
> username replaced by salted hashes, roles and addresses redacted) and
> leaves the shell in `galaxy_user` with `deleted=true, purged=true`. That is
> the intended end state (the German "Sperrsatz" / blocking record); this
> pipeline additionally clears the PBKDF2 password hash that Galaxy's purge
> leaves behind. See `gdpr-compliance-rationale.md` in the issue for the
> legal analysis.

Notice rows carry a **4-month TTL (120 days)**, sized by three constraints:
(1) it must outlast the 1-month deactivation grace, else an unanswered notice
would be re-sent instead of triggering deactivation; (2) it must survive two
missed monthly cron runs — stage 2 fires ~day 34 after the notice, and with
two missed runs the firing run lands ~day 94, so anything below ~95 days
silently restarts the stage-1 track; (3) it must stay well under 12 months so
a notice "spent" by a login is removed by Galaxy's daily
cleanup-expired-notifications task long before the user can be inactive for
12 months again. The script therefore re-notifies naturally whenever it finds
no notice row — no re-notify bookkeeping, and no stale notices lingering in
users' notification lists.

## Campaign mail routing

Notices are delivered as in-Galaxy notifications *and* emails. The email
channel prefixes the subject with `[Galaxy] New message: ` and the relay's
`header_checks` (same host, `usegalaxy_eu.postfix-relay`) matches the
`[Galaxy bulk]` tag anywhere in the subject, routing the notices to the paced
`bulk` transport (`postfix_bulk_destination_rate_delay`, 30 s per delivery).
The script submits the whole campaign in one run and deliberately does no
pacing itself — the relay enforces the rate.

A user who is deactivated additionally receives a "your account has been
deactivated" email immediately after the `DELETE` returns HTTP 204 —
deactivated users can no longer log in, so the email is the only channel that
reaches them. It carries the same `[Galaxy bulk]` tag and needs no separate
postfix rule. Keep `postfix_bulk_subject_regex` (in `group_vars/postfix.yml`)
in sync with the script's `NOTICE_SUBJECT`/`DEACTIVATION_SUBJECT` tags.

## One scheduled run

Each run executes three passes; `--stages` can restrict it:

```mermaid
flowchart TD
    START([monthly cron on the postfix relay host]) --> P1

    subgraph P1 [Pass 1 — active users]
        A1[active: deleted=false purged=false<br/>not admin] --> A2{"last_activity<br/>≥ 12 months old?"}
        A2 -- no --> NEXT1[no action this run]
        A2 -- yes --> A3{"gdpr notice<br/>exists?"}
        A3 -- "no (never notified, or<br/>earlier notice expired)" --> A4[POST /api/notifications<br/>in-Galaxy + email auto-sent<br/>ledger: notified]
        A3 -- yes --> A5{"no login since the notice<br/>AND notice ≥ 1 month old?"}
        A5 -- yes --> A6["DELETE /api/users/id -> HTTP 204<br/>deactivated, jobs stopped<br/>ledger: deactivated"]
        A6 --> A6b["POST /api/notifications<br/>deactivation email auto-sent<br/>(same [Galaxy bulk] tag -> bulk queue)"]
        A6b --> NEXT1
        A5 -- no --> NEXT1
    end

    P1 --> P2

    subgraph P2 ["Pass 2 — data purge (only accounts already deactivated ≥ 6 months)"]
        B1["filter: deleted=true purged=false<br/>deactivation ≥ 6 months ago"] --> B2["per history not yet purged:<br/>enqueue Galaxy's purge_history_datasets celery task<br/>(HDAs + HDCAs deleted+purged, dataset files removed<br/>from the object store, user quota recalculated)<br/>+ mark history deleted/purged<br/>ledger: data_deleted"]
        B2 --> B3["remove credentials + sessions:<br/>api_keys, oidc tokens, password-reset tokens,<br/>galaxy_session (IPs) — job/event/user_action<br/>session_id detached first<br/>(idempotent, also for already-purged accounts)"]
    end

    P2 --> P3

    subgraph P3 ["Pass 3 — pseudonymisation (only deactivated ≥ 6 months, all histories purged, AND inactive ≥ 10 years)"]
        C1["filter: deactivated ≥ 6 months, no unpurged<br/>histories, AND last_activity ≥ 10 years old"] --> C2["DELETE /api/users/id (if needed)<br/>then DELETE ?purge=true<br/>(Galaxy pseudonymises: email/username → hashes,<br/>roles/addresses redacted, row remains)<br/>+ clear PBKDF2 password hash & any remaining credentials<br/>ledger: pseudonymised"]
    end

    P3 --> LEDGER[(ledger CSV<br/>+ maillog/DSN bounce tracking)]
```

Activity is measured via `MATERIALIZED` CTE range/seq scans + a hash anti-join
against `galaxy_user` (benchmarked at ~2.5 min on `usegalaxy.eu`, vs 45+ min
for per-user correlated `NOT EXISTS` on un-composited indexes) as the most
recent of web session (`last_action`), job run (`job.update_time`), or history
edit (`history.update_time` — covers API-key/MCP-only users who make
metadata-only changes without creating sessions or jobs). Per-user `MAX()` and
the `LATERAL` notice lookup run only on the final `LIMIT` rows. Notice lookups
also check
`expiration_time` so expired notices are ignored even if Galaxy's daily cleanup
task hasn't run yet, and `--stages 1` / `--stages 2` filter on notice presence
so capped waves never starve on already-notified accounts. Admin accounts listed
in `gdpr_retention_admin_emails` are excluded case-insensitively from all
stages. Stage 4 anchors on the **deactivation timestamp**
(`galaxy_user.update_time`, bumped by the stage-2 API DELETE and untouched
afterwards): stage 3 deletes the session rows, so the session-based signal is
gone by then, and falling back to registration time would fire stage 4 early
for old accounts. Job rows that finish after deactivation can still extend the
window, and stage 4 requires all histories to be purged first so `--limit` can
never let stage 4 overtake stage 3. Encoded user IDs are resolved lazily per
candidate via `?f_email=` rather than dumping the entire user table.

## Logging, audit ledger, and scheduling

Operational logs are written to `stderr` with UTC ISO-8601 timestamps and a
per-run `run_id`, and captured by `journald` under
`SyslogIdentifier=gdpr-retention` (`journalctl -u gdpr-retention`).
By default, operational logs are **PII-free** (logging numeric `user_id` only);
pass `--log-pii` only for interactive debugging, never in scheduled runs.

Durable audit files are written to the directory configured by
`GDPR_LEDGER_DIR` (`gdpr_retention_ledger_dir`, default `/opt/gdpr/ledger`):

- `gdpr_retention.csv` — append-only, PII-free per-user audit ledger
  (`run_id,timestamp_utc,user_id,stage,action,detail`).
- `runs.jsonl` — append-only per-run summary (1 JSON object per live run:
  `run_id`, `started_at`, `finished_at`, `duration_seconds`, `stages`,
  `limit`, `batch_size`, `counts`, `exit_code`).

The pipeline is scheduled by a `systemd` timer (`gdpr-retention.timer` →
`gdpr-retention.service`, running as the `gdpr` user with credentials isolated
in a `0600` `EnvironmentFile` at `gdpr_retention_env_file`). The default
schedule is `gdpr_retention_on_calendar: "*-*-04 03:30:00"` (monthly on the
4th at 03:30, `Persistent=true`). Set the real admin addresses in
`gdpr_retention_admin_emails` before enabling it.

## Dry run and rollout

`--dry-run` classifies users and logs per-stage counts plus the estimated
campaign email window (notice count × 30 s), producing no notifications,
emails, database writes, or ledger files. It also opens the DB session in
Postgres-enforced read-only mode (`set_session(readonly=True)`), so even a
bug cannot mutate production during a dry run.

Suggested rollout:

```bash
# 1. review the plan (off-peak; the stage-1/stage-4 aggregates scan large tables)
sudo -u gdpr env GALAXY_API_URL=https://usegalaxy.eu \
    GALAXY_ADMIN_API_KEY="$GALAXY_ADMIN_API_KEY" \
    GDPR_ADMIN_EMAILS=admin@usegalaxy.eu \
    GDPR_LEDGER_DIR=/opt/gdpr/ledger \
    PGHOST=sn11.galaxyproject.eu PGUSER=galaxy PGDATABASE=galaxy \
    PGPASSFILE=/opt/gdpr/.pgpass \
    UV_CACHE_DIR=/opt/gdpr/.uv-cache \
    /usr/local/bin/uv run --script /opt/gdpr/gdpr_retention.py --dry-run

# 2. first wave: notices only, capped
... gdpr_retention.py --stages 1 --limit 100

# 3. inspect the ledger, runs.jsonl, journald, and the postfix bulk queue,
#    then enable gdpr-retention.timer (gdpr_retention_timer_enabled: true)
systemctl list-timers gdpr-retention.timer
journalctl -u gdpr-retention -n 100
```

`GDPR_STATEMENT_TIMEOUT` (default 600000 ms) caps every query so a slow
aggregate cancels visibly instead of loading the DB.

## Prerequisites

- Network access from `postfix.bi.privat` to the Galaxy database host
  (`sn11.galaxyproject.eu:5432`) — verify the DB firewall allows the relay
  host before the first run.
- Network access from `postfix.bi.privat` to the Galaxy celery broker
  (`mq.galaxyproject.eu:5671`, TLS) — stage 3 enqueues the purge task there.
- `secret_group_vars/db-main.yml` loaded by `postfix.yml` (provides
  `postgres_pass` for the deployed `.pgpass`) and the vault file defining
  `rabbitmq_password_galaxy` (for `gdpr_retention_broker_url`).
- Outbound HTTPS to the Galaxy API **and to PyPI** (uv resolves the script's
  dependencies on deploy/pre-warm; pin `gdpr_retention_uv_url` and pre-cache
  if the host is firewalled).
