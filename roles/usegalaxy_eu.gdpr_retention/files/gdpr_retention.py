#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "celery>=5.3",
#     "psycopg2-binary>=2.9",
#     "requests>=2.31",
# ]
# ///
"""GDPR/ToS Data Retention enforcement for usegalaxy.eu.

Tested end-to-end against docker-galaxy 26.1 (all four stages, idempotency,
admin exclusion, dismissed/expired notices, never-logged-in and API/MCP-only
users). Runs on a Galaxy host with read access to the Galaxy database and
admin access to the Galaxy API; see the usegalaxy_eu.postfix-relay role
README for scheduling and operational notes.

Usage: gdpr_retention.py [--dry-run] [--limit N] [--stages 1,2,3,4]

Rate limiting is NOT done here: the whole campaign is submitted to Galaxy in
one run, and the postfix relay enforces the pacing — notices carry the
[Galaxy bulk] subject tag and are delivered through the paced 'bulk'
transport (postfix_bulk_destination_rate_delay, concurrency limit; see the
usegalaxy_eu.postfix-relay role). BULK_RATE_DELAY below only mirrors that
setting to estimate the campaign duration in --dry-run output.

Deactivations (stage 2) are immediately followed by a "account deactivated"
email to the user — they can no longer log in, so the email is the only
channel that reaches them. It carries the same [Galaxy bulk] tag and rides
the same paced bulk transport.
"""

import argparse
import csv
import datetime as dt
import os
import sys

import psycopg2
import requests

# --- ToS Data Retention windows -------------------------------------------------
STAGE1_INACTIVITY  = dt.timedelta(days=365)    # no login        -> notice
STAGE2_GRACE       = dt.timedelta(days=31)     # unseen notice   -> deactivate
STAGE3_DATA_DELETE = dt.timedelta(days=183)    # deactivated     -> delete data
STAGE4_PURGE       = dt.timedelta(days=3650)   # no login -> pseudonymise record

# Mirror of postfix_bulk_destination_rate_delay in the postfix-relay role.
# Enforcement happens in postfix; this value is only used to estimate the
# campaign duration in the dry-run summary.
BULK_RATE_DELAY = 30  # seconds between deliveries to the same destination

NOTICE_SOURCE   = "gdpr"
NOTICE_CATEGORY = "message"
NOTICE_VARIANT  = "urgent"
# The notification row IS the "notice sent" state, and its TTL is part of the
# design. It is sized by three constraints, in order of hardness:
#   1. > STAGE2_GRACE (31 days): the unanswered notice must still exist when
#      stage 2 fires, else the run would re-notify instead of deactivate.
#   2. > two missed monthly cron runs: the cron fires on day 4 of each month,
#      so stage 2 fires ~day 34 after the notice; with two missed runs the
#      firing run lands ~day 94. Below ~95 days an expired notice would look
#      like "never notified" and restart the stage-1 track instead of
#      deactivating (a 3-month delay, not data loss, but still a bug).
#   3. Well under 12 months: expired rows are removed by Galaxy's daily
#      cleanup-expired-notifications task; a user who logs in after the
#      notice becomes a stage-1 candidate again only after 12 more months of
#      inactivity, by which time the row is long gone and the script simply
#      sees "no notice" and sends a fresh one — no re-notify bookkeeping, and
#      stale notices never linger in anyone's notification list.
# 120 days (4 months) satisfies all three with a full month of spare margin.
NOTICE_EXPIRATION = dt.timedelta(days=120)   # 4 months: > grace, < 12 months

# Sent immediately after a successful deactivation (DELETE /api/users -> HTTP
# 204). Deactivated users can no longer log in, so the email is the only
# channel that reaches them; the in-Galaxy notification row doubles as the
# audit record. The [Galaxy bulk] tag routes this email through the same
# paced bulk transport as the retention notices (postfix_bulk_subject_regex
# matches the tag anywhere in the subject) — no separate postfix rule needed.
DEACTIVATION_SOURCE  = "gdpr_deactivation"
DEACTIVATION_SUBJECT = "[Galaxy bulk] European Galaxy - Your account has been deactivated"
DEACTIVATION_BODY    = ("Dear Galaxy community, ... your account has been "
                        "deactivated after 12 months of inactivity and an "
                        "unanswered notice. Your data will be removed after "
                        "6 months; contact us to reactivate. (template from issue #1126)")

API_URL = os.environ.get("GALAXY_API_URL", "").rstrip("/")
API_KEY = os.environ.get("GALAXY_ADMIN_API_KEY", "")
# Optional: when unset, psycopg2 uses the libpq defaults — local unix socket,
# OS user as DB user and database name. On Galaxy hosts the 'galaxy' user can
# connect that way (peer auth / ~/.pgpass), so no credentials go on the
# command line or into the environment.
DB_DSN  = os.environ.get("GALAXY_DB_DSN", "")
LEDGER  = os.environ.get("GDPR_LEDGER", "/tmp/gdpr_ledger.csv")
# Celery broker of the Galaxy instance (galaxy.yml amqp_internal_connection).
# Needed for stage 3, which enqueues Galaxy's own purge_history_datasets
# task; on usegalaxy.eu this is the vaulted rabbitmq_password_galaxy URL.
# When the stage-3 code path is reached without it, the run aborts with a
# clear message.
BROKER_URL = os.environ.get("GALAXY_BROKER_URL", "")
# Postgres statement_timeout (ms) for all queries, so a slow aggregate on a
# large production jobs table cancels visibly instead of loading the DB.
STATEMENT_TIMEOUT = int(os.environ.get("GDPR_STATEMENT_TIMEOUT", "600000"))

ADMIN_EMAILS = sorted(
    e.strip().lower() for e in os.environ.get("GDPR_ADMIN_EMAILS", "").split(",") if e.strip()
)

# NB: the [Galaxy bulk] tag routes this email through the paced 'bulk'
# transport on the maintenance relay (postfix_bulk_subject_regex); regular
# Galaxy email never carries it.
NOTICE_SUBJECT = "[Galaxy bulk] European Galaxy - Updated Terms of Service and Privacy Policy (2026)"
NOTICE_BODY = "Dear Galaxy community, ... (template from issue #1126)"

celery_app = None  # initialised lazily by enqueue_history_purge (stage 3 only)
http = requests.Session()  # keep-alive TLS/TCP pool across all API calls

utcnow = lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# --- API --------------------------------------------------------------------------

def api(method, path, **kwargs):
    kwargs.setdefault("params", {})["key"] = API_KEY
    r = http.request(method, f"{API_URL}{path}", timeout=60, **kwargs)
    r.raise_for_status()
    return r.json() if r.content else None


def lookup_encoded_id(email, deleted=False):
    """Resolve a user's Galaxy *encoded* id by exact case-insensitive email.
    Uses f_email filtering on the admin users index rather than loading the
    entire user table into memory; returns None if not found.

    NB: in Galaxy 26.1, GET /api/users supports limit/offset pagination while
    GET /api/users/deleted ignores them and returns all matches in one list;
    we only paginate for active users to avoid an infinite loop if >100
    deleted emails share a substring."""
    path = "/api/users/deleted" if deleted else "/api/users"
    target = email.lower()
    if deleted:
        page = api("GET", path, params={"f_email": email})
        for u in page or ():
            if u["email"].lower() == target:
                return u["id"]
        return None
    offset, page_size = 0, 100
    while True:
        page = api("GET", path, params={"f_email": email, "limit": page_size, "offset": offset})
        if not page:
            return None
        for u in page:
            if u["email"].lower() == target:
                return u["id"]
        if len(page) < page_size:
            return None
        offset += page_size


def send_notice(encoded_id):
    now = utcnow()
    expires = now + NOTICE_EXPIRATION
    return api("POST", "/api/notifications", json={
        "recipients": {"user_ids": [encoded_id]},
        "notification": {
            "source": NOTICE_SOURCE,
            "category": NOTICE_CATEGORY,
            "variant": NOTICE_VARIANT,
            "publication_time": now.isoformat(),
            "expiration_time": expires.isoformat(),
            "content": {
                "category": NOTICE_CATEGORY,
                "subject": NOTICE_SUBJECT,
                "message": NOTICE_BODY,
            },
        },
    })


def send_deactivation_notice(encoded_id):
    """Immediate follow-up to a successful DELETE /api/users (HTTP 204)."""
    now = utcnow()
    expires = now + NOTICE_EXPIRATION
    return api("POST", "/api/notifications", json={
        "recipients": {"user_ids": [encoded_id]},
        "notification": {
            "source": DEACTIVATION_SOURCE,
            "category": NOTICE_CATEGORY,
            "variant": NOTICE_VARIANT,
            "publication_time": now.isoformat(),
            "expiration_time": expires.isoformat(),
            "content": {
                "category": NOTICE_CATEGORY,
                "subject": DEACTIVATION_SUBJECT,
                "message": DEACTIVATION_BODY,
            },
        },
    })


# --- SQL --------------------------------------------------------------------------

ACTIVE_NOTICE_SUBQUERY = """
    SELECT 1 FROM user_notification_association una
    JOIN notification n ON n.id = una.notification_id
    WHERE una.user_id = u.id
      AND n.source = %(notice_source)s
      AND (n.expiration_time IS NULL OR n.expiration_time > (now() AT TIME ZONE 'utc'))
"""

ACTIVE_USERS_SQL = """
    -- Uses one range/seq scan per activity table into MATERIALIZED CTEs and a
    -- hash anti-join against galaxy_user (measured ~2.5 min on usegalaxy.eu vs
    -- 45+ min for per-user correlated NOT EXISTS). Per-user MAX() and the
    -- LATERAL notice lookup run only on the final LIMIT rows.
    WITH recent_job AS MATERIALIZED (
        SELECT DISTINCT user_id FROM job
        WHERE user_id IS NOT NULL
          AND update_time >= (now() AT TIME ZONE 'utc') - %(inactivity)s
    ),
    recent_hist AS MATERIALIZED (
        SELECT DISTINCT user_id FROM history
        WHERE user_id IS NOT NULL
          AND update_time >= (now() AT TIME ZONE 'utc') - %(inactivity)s
    ),
    recent_sess AS MATERIALIZED (
        SELECT DISTINCT user_id FROM galaxy_session
        WHERE user_id IS NOT NULL
          AND COALESCE(last_action, update_time)
                  >= (now() AT TIME ZONE 'utc') - %(inactivity)s
    ),
    recent_all AS MATERIALIZED (
        SELECT user_id FROM recent_job
        UNION SELECT user_id FROM recent_hist
        UNION SELECT user_id FROM recent_sess
    ),
    limited AS (
        SELECT u.id, u.email, u.username, u.create_time
        FROM galaxy_user u
        WHERE u.deleted = FALSE
          AND u.purged  = FALSE
          AND u.active = TRUE       -- activated accounts only; 'active' is the
                                    -- email-confirmation flag, NOT a "deleted"
                                    -- marker (API DELETE does not touch it).
                                    -- Never-activated ghost registrations are
                                    -- excluded here (no data, likely invalid
                                    -- addresses) and need a separate policy.
          AND lower(u.email) != ALL(%(admin_emails)s)
          AND COALESCE(u.create_time, '1970-01-01'::timestamp)
                  < (now() AT TIME ZONE 'utc') - %(inactivity)s
          AND NOT EXISTS (
              SELECT 1 FROM recent_all r WHERE r.user_id = u.id
          )
          {notice_filter}
        ORDER BY u.create_time, u.id
        LIMIT %(limit)s
    )
    SELECT l.id, l.email, l.username,
           GREATEST(
               COALESCE(l.create_time, '1970-01-01'::timestamp),
               (SELECT MAX(COALESCE(s.last_action, s.update_time))
                  FROM galaxy_session s WHERE s.user_id = l.id),
               (SELECT MAX(j.update_time)
                  FROM job j WHERE j.user_id = l.id),
               (SELECT MAX(h.update_time)
                  FROM history h WHERE h.user_id = l.id)
           ) AS last_activity,
           ln.notice_id, ln.notice_time, ln.una_deleted
    FROM limited l
    LEFT JOIN LATERAL (
        SELECT n.id AS notice_id, n.create_time AS notice_time,
               una.deleted AS una_deleted
        FROM user_notification_association una
        JOIN notification n ON n.id = una.notification_id
        WHERE una.user_id = l.id
          AND n.source = %(notice_source)s
          AND (n.expiration_time IS NULL OR n.expiration_time > (now() AT TIME ZONE 'utc'))
        ORDER BY n.create_time DESC
        LIMIT 1
    ) ln ON TRUE
    ORDER BY last_activity, l.id
    -- NB: no upper bound: accounts inactive >= 10 years are NOT excluded here.
    -- They enter the notice track like everyone else (email first), then flow
    -- through stage 2/3 and finally stage 4 -- never purged without a notice.
    -- history.update_time is included because API-key users can work without
    -- ever creating a session row or a job (metadata-only edits): without it
    -- they would be notified while actively working. A false "recent activity"
    -- is harmless (notification is skipped one month longer); a false "no
    -- activity" would email a working user. Deliberately NOT added to
    -- PURGE_CANDIDATES_SQL: our own stage-3 purge writes bump
    -- history.update_time and would reset the stage-4 window.
"""

UNPURGED_HISTORY_SUBQUERY = """
    SELECT 1 FROM history h
    WHERE h.user_id = u.id
      AND (h.purged IS NOT TRUE
           OR EXISTS (SELECT 1 FROM history_dataset_association hda
                      WHERE hda.history_id = h.id AND hda.purged IS NOT TRUE))
"""

DEACTIVATED_CANDIDATES_SQL = f"""
    -- Fetches pending history/dataset and credential counts for the final
    -- LIMIT rows in one query, avoiding N+1 round-trips in Pass 2.
    WITH limited AS (
        SELECT u.id, u.email,
               COALESCE(u.update_time, u.create_time, '1970-01-01'::timestamp) AS deactivated_at,
               (u.activation_token IS NOT NULL)::int AS n_act_tokens
        FROM galaxy_user u
        WHERE u.deleted = TRUE
          AND u.purged  = FALSE
          AND lower(u.email) != ALL(%(admin_emails)s)
          AND COALESCE(u.update_time, u.create_time, '1970-01-01'::timestamp)
                  < (now() AT TIME ZONE 'utc') - %(window)s
          AND (
              EXISTS ({UNPURGED_HISTORY_SUBQUERY})
              OR EXISTS (SELECT 1 FROM galaxy_session s WHERE s.user_id = u.id)
              OR EXISTS (SELECT 1 FROM api_keys k WHERE k.user_id = u.id)
              OR EXISTS (SELECT 1 FROM oidc_user_authnz_tokens o WHERE o.user_id = u.id)
              OR EXISTS (SELECT 1 FROM password_reset_token p WHERE p.user_id = u.id)
              OR u.activation_token IS NOT NULL
          )
        ORDER BY deactivated_at, u.id
        LIMIT %(limit)s
    )
    SELECT l.id, l.email, l.deactivated_at,
           COALESCE(hd.n_hist, 0) AS n_hist,
           COALESCE(hd.n_datasets, 0) AS n_datasets,
           (SELECT COUNT(*) FROM galaxy_session s WHERE s.user_id = l.id) AS n_sessions,
           (SELECT COUNT(*) FROM api_keys k WHERE k.user_id = l.id) AS n_api_keys,
           (SELECT COUNT(*) FROM oidc_user_authnz_tokens o WHERE o.user_id = l.id) AS n_oidc,
           (SELECT COUNT(*) FROM password_reset_token p WHERE p.user_id = l.id) AS n_resets,
           l.n_act_tokens
    FROM limited l
    LEFT JOIN LATERAL (
        SELECT COUNT(DISTINCT h.id) AS n_hist, COUNT(hda.id) AS n_datasets
        FROM history h
        LEFT JOIN history_dataset_association hda
               ON hda.history_id = h.id AND hda.purged IS NOT TRUE
        WHERE h.user_id = l.id
          AND (h.purged IS NOT TRUE OR hda.id IS NOT NULL)
    ) hd ON TRUE
    ORDER BY l.deactivated_at, l.id
"""

PURGE_CANDIDATES_SQL = f"""
    -- Stage 4 anchors on the deactivation marker (u.update_time): stage 3
    -- deletes the user's session rows (IP minimisation), so the session-based
    -- last_action signal is gone by then, and falling back to create_time
    -- would fire stage 4 EARLY for old accounts. u.update_time is bumped by
    -- the stage-2 API DELETE and stays untouched afterwards (stage-3 disk
    -- recalculation is raw SQL, the history purge passes
    -- preserve_owner_update_time=True). Job rows that finish after
    -- deactivation can still extend the window via GREATEST.
    -- Stage 4 also requires that stage 3 has already purged all histories/HDAs,
    -- so --limit can never let stage 4 overtake stage 3 and orphan dataset files.
    WITH candidates AS (
        SELECT u.id, u.email, u.deleted,
               GREATEST(
                   COALESCE(u.update_time, u.create_time, '1970-01-01'::timestamp),
                   (SELECT MAX(COALESCE(s.last_action, s.update_time))
                      FROM galaxy_session s WHERE s.user_id = u.id),
                   (SELECT MAX(j.update_time)
                      FROM job j WHERE j.user_id = u.id)
               ) AS last_activity
        FROM galaxy_user u
        WHERE u.deleted = TRUE                        -- only deactivated accounts:
          AND u.purged  = FALSE                       -- active ones first flow through
                                                        -- stage 1 (notice) -> 2 (deactivate)
                                                        -- -> 3 (data delete), never
                                                        -- pseudonymised without having
                                                        -- received a notice
          AND lower(u.email) != ALL(%(admin_emails)s)
          -- the 6-month data-retention window after deactivation must have
          -- elapsed before the account record itself is pseudonymised
          AND COALESCE(u.update_time, u.create_time, '1970-01-01'::timestamp)
                  < (now() AT TIME ZONE 'utc') - %(stage3_window)s
          AND COALESCE(u.update_time, u.create_time, '1970-01-01'::timestamp)
                  < (now() AT TIME ZONE 'utc') - %(window)s
          AND NOT EXISTS ({UNPURGED_HISTORY_SUBQUERY})
          AND NOT EXISTS (
              SELECT 1 FROM galaxy_session s
              WHERE s.user_id = u.id
                AND COALESCE(s.last_action, s.update_time)
                        >= (now() AT TIME ZONE 'utc') - %(window)s
          )
          AND NOT EXISTS (
              SELECT 1 FROM job j
              WHERE j.user_id = u.id
                AND j.update_time >= (now() AT TIME ZONE 'utc') - %(window)s
          )
    )
    SELECT id, email, deleted, last_activity
    FROM candidates
    ORDER BY last_activity, id
    LIMIT %(limit)s
"""


# --- stage actions ------------------------------------------------------------------

def deactivate_user(encoded_id):
    return api("DELETE", f"/api/users/{encoded_id}")


PURGE_TASK_NAME = "galaxy.purge_history_datasets"


def purge_history_request(history_id):
    """Message payload for galaxy.celery.tasks.purge_history_datasets.

    Galaxy's celery tasks use a JSON serializer that recognises pydantic
    models by marker dict (galaxy/celery/_serialization.py). We reproduce
    that marker so the worker decodes the payload into a
    PurgeHistoryDatasetsTaskRequest.
    """
    return {
        "__type__": "__pydantic_object__",
        "__class__": "galaxy.schema.tasks.PurgeHistoryDatasetsTaskRequest",
        "__object__": {
            "history_id": history_id,
            # Galaxy's own admin path sets this when an admin purges another
            # user's history (webapps/galaxy/services/histories.py): without
            # it the task bumps user.update_time, which would reset the
            # 6-month data-deletion window this pipeline measures against.
            "preserve_owner_update_time": True,
        },
    }


def enqueue_history_purge(history_id, user_id):
    """Queue Galaxy's own purge celery task for one history.

    The worker-side task (purge_history_datasets) marks HDAs *and* HDCAs
    deleted+purged, removes the dataset files from the object store and
    recalculates the user's quota — everything raw SQL cannot do.
    """
    global celery_app
    if celery_app is None:
        if not BROKER_URL:
            raise RuntimeError(
                "GALAXY_BROKER_URL is required for stage 3 (Galaxy's "
                "amqp_internal_connection, e.g. pyamqp://galaxy:...@mq...:5671/galaxy?ssl=1)"
            )
        from celery import Celery
        celery_app = Celery("gdpr_retention", broker=BROKER_URL)
    celery_app.send_task(
        PURGE_TASK_NAME,
        kwargs={"request": purge_history_request(history_id), "task_user_id": user_id},
        queue="galaxy.internal",
    )


def purge_user_data(db, user_id):
    """Purge all of a user's histories through Galaxy's purge machinery.

    Histories are enumerated in SQL (no API involvement: the admin histories
    index cannot list another user's histories, and the `user:` search filter
    matches usernames only). For each history not yet purged:

    1. normalize any legacy NULL `purged` flags on its HDAs/datasets to FALSE
       (Galaxy's purge_history_datasets uses `purged == false()` and
       `user_can_purge` checks `purged is False`, so NULL rows would be
       silently skipped),
    2. enqueue Galaxy's purge_history_datasets celery task (files, HDCAs,
       quota — see enqueue_history_purge), then
    3. mark the history itself deleted+purged in SQL and commit per history
       (mirrors HistoryManager.purge() and prevents partial-run drift if a
       later history fails on the broker).

    Returns the number of histories processed."""
    with db.cursor() as cur:
        cur.execute(
            """SELECT id FROM history h
               WHERE h.user_id = %s
                 AND (h.purged IS NOT TRUE
                      OR EXISTS (SELECT 1 FROM history_dataset_association hda
                                 WHERE hda.history_id = h.id AND hda.purged IS NOT TRUE))
               ORDER BY h.id""",
            (user_id,),
        )
        history_ids = [row[0] for row in cur.fetchall()]
    for history_id in history_ids:
        with db.cursor() as cur:
            cur.execute(
                """UPDATE dataset SET purged = FALSE
                    WHERE purged IS NULL
                      AND id IN (SELECT dataset_id FROM history_dataset_association
                                 WHERE history_id = %s)""",
                (history_id,),
            )
            cur.execute(
                """UPDATE history_dataset_association SET purged = FALSE
                    WHERE history_id = %s AND purged IS NULL""",
                (history_id,),
            )
        db.commit()
        enqueue_history_purge(history_id, user_id)
        with db.cursor() as cur:
            cur.execute(
                "UPDATE history SET deleted = TRUE, purged = TRUE WHERE id = %s",
                (history_id,),
            )
        db.commit()
    return len(history_ids)


def purge_user_credentials(db, user_id, counts=None):
    """Remove the user's credentials and session data (data minimisation,
    Art. 5(1)(c) GDPR): API keys, OIDC tokens, password-reset tokens,
    activation tokens and sessions — galaxy_session stores IP addresses,
    which have no purpose on a deactivated account. Galaxy's own user purge
    (stage 4) leaves all of these in place.

    Deletion order matters: job, event and user_action rows reference
    galaxy_session via NO ACTION foreign keys (the columns are nullable), and
    galaxy_session_to_history must be cleared before the sessions. Fetches
    session_ids once and skips all session statements when empty; when
    `counts` is supplied from DEACTIVATED_CANDIDATES_SQL, also skips empty
    credential tables. Idempotent: re-runs delete 0 rows."""
    sessions = keys = oidc = resets = act_tokens = 0
    with db.cursor() as cur:
        if counts is None or counts.get("sessions"):
            cur.execute("SELECT id FROM galaxy_session WHERE user_id = %s", (user_id,))
            session_ids = [r[0] for r in cur.fetchall()]
            if session_ids:
                cur.execute("UPDATE job SET session_id = NULL WHERE session_id = ANY(%s)", (session_ids,))
                cur.execute("UPDATE event SET session_id = NULL WHERE session_id = ANY(%s)", (session_ids,))
                cur.execute("UPDATE user_action SET session_id = NULL WHERE session_id = ANY(%s)", (session_ids,))
                cur.execute("DELETE FROM galaxy_session_to_history WHERE session_id = ANY(%s)", (session_ids,))
                cur.execute("DELETE FROM galaxy_session WHERE id = ANY(%s)", (session_ids,))
                sessions = cur.rowcount
        if counts is None or counts.get("api_keys"):
            cur.execute("DELETE FROM api_keys WHERE user_id = %s", (user_id,))
            keys = cur.rowcount
        if counts is None or counts.get("oidc_tokens"):
            cur.execute("DELETE FROM oidc_user_authnz_tokens WHERE user_id = %s", (user_id,))
            oidc = cur.rowcount
        if counts is None or counts.get("password_reset_tokens"):
            cur.execute("DELETE FROM password_reset_token WHERE user_id = %s", (user_id,))
            resets = cur.rowcount
        if counts is None or counts.get("activation_tokens"):
            cur.execute(
                "UPDATE galaxy_user SET activation_token = NULL WHERE id = %s AND activation_token IS NOT NULL",
                (user_id,),
            )
            act_tokens = cur.rowcount
    db.commit()
    return {"sessions": sessions, "api_keys": keys,
            "oidc_tokens": oidc, "password_reset_tokens": resets,
            "activation_tokens": act_tokens}


def purge_user_record(encoded_id, already_deleted):
    """Stage 4 via the admin API. NB: Galaxy's UserManager.purge() does NOT
    delete the row — it PSEUDONYMISES the account record (email/username
    replaced by salted hashes, roles and addresses redacted) and leaves the
    row in galaxy_user (deleted=TRUE, purged=TRUE). That is the intended
    end state: the pseudonymised shell is the German 'Sperrsatz', and the
    pipeline's SQL keys (deleted/purged flags) exclude it from all further
    runs. The API purge also leaves the PBKDF2 password hash in place;
    the caller clears it right after."""
    if not already_deleted:
        api("DELETE", f"/api/users/{encoded_id}")
    return api("DELETE", f"/api/users/{encoded_id}", params={"purge": True})


# --- main -----------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="read-only preview: classify users and print a plan; "
                         "no notifications, no emails, no DB writes, no ledger")
    ap.add_argument("--limit", type=int, default=500)
    ap.add_argument("--stages", default="1,2,3,4",
                    help="comma-separated subset of pipeline stages to run: "
                         "1=send notices, 2=deactivate after grace, "
                         "3=delete data, 4=pseudonymise records (default: all). "
                         "First production wave: --stages 1 --limit 100")
    args = ap.parse_args()

    if args.limit <= 0:
        ap.error("--limit must be positive")
    stages = {int(s) for s in args.stages.split(",") if s.strip()}
    if not stages or not stages <= {1, 2, 3, 4}:
        ap.error(f"invalid --stages: {args.stages!r} (expected subset of 1,2,3,4)")
    if not args.dry_run and (stages & {1, 2, 4}):
        if not API_URL or not API_KEY:
            ap.error("GALAXY_API_URL and GALAXY_ADMIN_API_KEY are required for stages 1, 2, 4")

    db = psycopg2.connect(DB_DSN)
    if args.dry_run:
        # hard guarantee: the dry run cannot write anything, even by accident
        # (any DML would fail with ReadOnlySQLTransaction instead of applying)
        db.set_session(readonly=True)
    with db.cursor() as cur:
        cur.execute("SET statement_timeout = %s", (STATEMENT_TIMEOUT,))

    # dry-run must not even create the ledger file
    ledger = ledger_fh = None
    if not args.dry_run:
        ledger_dir = os.path.dirname(os.path.abspath(LEDGER))
        if ledger_dir:
            os.makedirs(ledger_dir, exist_ok=True)
        ledger_exists = os.path.exists(LEDGER)
        ledger_fh = open(LEDGER, "a")
        ledger = csv.writer(ledger_fh)
        if not ledger_exists:
            ledger.writerow(["user_id", "action", "timestamp"])
        ledger_fh.flush()

    def act(uid, action):
        if ledger is None:
            return  # dry-run must not pollute the audit ledger
        ledger.writerow([uid, action, utcnow().isoformat()])
        ledger_fh.flush()

    # planned-action counters for the dry-run summary
    planned = {"notified": 0, "deactivated": 0, "data_deleted": 0,
               "purged": 0, "skipped": 0, "errors": 0}

    try:
        # Pass 1 — active users: notify (stage 1) or deactivate (stage 2)
        if stages & {1, 2}:
            if stages == {1}:
                notice_filter = f"AND NOT EXISTS ({ACTIVE_NOTICE_SUBQUERY})"
            elif stages == {2}:
                notice_filter = f"AND EXISTS ({ACTIVE_NOTICE_SUBQUERY})"
            else:
                notice_filter = ""
            with db.cursor() as cur:
                cur.execute(ACTIVE_USERS_SQL.format(notice_filter=notice_filter), {
                    "admin_emails": ADMIN_EMAILS,
                    "inactivity": STAGE1_INACTIVITY,
                    "notice_source": NOTICE_SOURCE,
                    "limit": args.limit,
                })
                rows = cur.fetchall()
            for uid, email, username, last_activity, notice_id, notice_time, una_deleted in rows:
                try:
                    notice_via = f"notification {notice_id} (una_deleted={una_deleted})" if notice_id else None
                    came_back = notice_time and last_activity > notice_time

                    if notice_time is None:
                        if 1 not in stages:
                            print(f"SKIP   user {uid} ({email}) stage 1 disabled")
                            planned["skipped"] += 1
                            continue
                        print(f"STAGE1 notify    user {uid} ({email}) last_activity={last_activity}")
                        if not args.dry_run:
                            enc = lookup_encoded_id(email, deleted=False)
                            if not enc:
                                raise RuntimeError(f"no encoded id for {email}")
                            send_notice(enc)
                        act(uid, "notified")
                        planned["notified"] += 1
                    elif came_back:
                        # notice spent by a later login -> no action; the spent
                        # notice row expires (TTL < 12 months) long before the
                        # user can become a stage-1 candidate again, so this
                        # branch is unreachable in practice. Kept as a guard so
                        # a misconfigured TTL can never deactivate such a user.
                        print(f"SKIP   user {uid} ({email}) notice {notice_time} spent by later login")
                        planned["skipped"] += 1
                    elif utcnow() - notice_time >= STAGE2_GRACE:
                        if 2 not in stages:
                            print(f"SKIP   user {uid} ({email}) stage 2 disabled")
                            planned["skipped"] += 1
                            continue
                        print(f"STAGE2 deactivate user {uid} ({email}) notice={notice_time} via={notice_via}")
                        if not args.dry_run:
                            enc = lookup_encoded_id(email, deleted=False)
                            if not enc:
                                raise RuntimeError(f"no encoded id for {email}")
                            deactivate_user(enc)               # DELETE -> HTTP 204
                        act(uid, "deactivated")
                        planned["deactivated"] += 1
                        if not args.dry_run:
                            # email the user immediately: they can no longer
                            # log in, so this is the only channel that reaches
                            # them; a failure here is logged as a warning but
                            # the deactivation itself is already done & recorded
                            try:
                                send_deactivation_notice(enc)
                            except Exception as mail_err:
                                print(f"WARN   user {uid} ({email}) deactivated, "
                                      f"deactivation email failed: {mail_err}", file=sys.stderr)
                                act(uid, f"warn_deactivation_email: {type(mail_err).__name__}")
                    else:
                        print(f"SKIP   user {uid} ({email}) notice {notice_time} within grace")
                        planned["skipped"] += 1
                except Exception as e:
                    # one failing user must not abort the whole run or poison
                    # the psycopg2 transaction for subsequent users
                    db.rollback()
                    print(f"ERROR  user {uid} ({email}): {e}", file=sys.stderr)
                    act(uid, f"error: {type(e).__name__}")
                    planned["errors"] += 1

        # Pass 2 — deactivated accounts: purge their data through Galaxy's own
        # purge machinery (purge_history_datasets celery task), keep the account
        # shell (stage 3)
        if 3 in stages:
            with db.cursor() as cur:
                cur.execute(DEACTIVATED_CANDIDATES_SQL, {
                    "admin_emails": ADMIN_EMAILS,
                    "window": STAGE3_DATA_DELETE,
                    "limit": args.limit,
                })
                rows = cur.fetchall()
            for uid, email, deactivated_at, n_hist, n_datasets, n_sess, n_keys, n_oidc, n_resets, n_act in rows:
                try:
                    if n_hist == 0:
                        print(f"SKIP   user {uid} ({email}) no unpurged histories")
                        planned["skipped"] += 1
                    else:
                        print(f"STAGE3 data-delete user {uid} ({email}) deactivated {deactivated_at} "
                              f"({n_hist} histories, {n_datasets} datasets)")
                        if not args.dry_run:
                            n_purged = purge_user_data(db, uid)
                            print(f"       -> {n_purged} histories purged: "
                                  f"purge_history_datasets queued (HDAs/HDCAs deleted+purged, "
                                  f"files removed from the object store, quota recalculated)")
                        act(uid, "data_deleted")
                        planned["data_deleted"] += 1
                    # credential + session cleanup runs for every candidate,
                    # also when the histories were already purged by an
                    # earlier run (idempotent; closes Galaxy's own gap — its
                    # user purge keeps api keys, tokens and sessions/IPs)
                    cred = {"sessions": n_sess, "api_keys": n_keys,
                            "oidc_tokens": n_oidc, "password_reset_tokens": n_resets,
                            "activation_tokens": n_act}
                    if not args.dry_run:
                        cred = purge_user_credentials(db, uid, counts=cred)
                    cred_str = ", ".join(f"{k}={v}" for k, v in cred.items() if v)
                    if cred_str:
                        print(f"       -> credentials removed: {cred_str}")
                except Exception as e:
                    db.rollback()
                    print(f"ERROR  user {uid} ({email}): {e}", file=sys.stderr)
                    act(uid, f"error: {type(e).__name__}")
                    planned["errors"] += 1

        # Pass 3 — account record pseudonymisation after 10 years (stage 4)
        if 4 in stages:
            with db.cursor() as cur:
                cur.execute(PURGE_CANDIDATES_SQL, {
                    "admin_emails": ADMIN_EMAILS,
                    "window": STAGE4_PURGE,
                    "stage3_window": STAGE3_DATA_DELETE,
                    "limit": args.limit,
                })
                rows = cur.fetchall()
            for uid, email, deleted, last_activity in rows:
                try:
                    print(f"STAGE4 pseudonymise user {uid} ({email}) last_activity={last_activity}")
                    if not args.dry_run:
                        enc = lookup_encoded_id(email, deleted=deleted)
                        if not enc:
                            raise RuntimeError(f"no encoded id for {email}")
                        purge_user_record(enc, deleted)
                        # Galaxy's purge leaves the PBKDF2 password hash on
                        # the pseudonymised row (verified against 26.1): it
                        # serves no purpose — the account can never log in
                        # again — and is pure liability. Clear it; the
                        # column is NOT NULL, '' is the minimal placeholder.
                        with db.cursor() as cur:
                            cur.execute("UPDATE galaxy_user SET password = '' WHERE id = %s", (uid,))
                        purge_user_credentials(db, uid)
                    act(uid, "pseudonymised")
                    planned["purged"] += 1
                except Exception as e:
                    db.rollback()
                    print(f"ERROR  user {uid} ({email}): {e}", file=sys.stderr)
                    act(uid, f"error: {type(e).__name__}")
                    planned["errors"] += 1

        db.commit()
    finally:
        if ledger_fh is not None:
            ledger_fh.close()
        http.close()
        db.close()

    if args.dry_run:
        est = dt.timedelta(seconds=planned["notified"] * BULK_RATE_DELAY)
        print(f"\n--- dry run summary (stages {sorted(stages)}, no actions taken) ---")
        print(f"  notices to send          : {planned['notified']} "
              f"(postfix bulk pacing ~{BULK_RATE_DELAY}s each -> campaign email "
              f"window ~{est})")
        print(f"  deactivations            : {planned['deactivated']}")
        print(f"  data deletions           : {planned['data_deleted']}")
        print(f"  record pseudonymisations : {planned['purged']}")
        print(f"  skipped                  : {planned['skipped']}")
        print(f"  errors                   : {planned['errors']}")
        print("  no notifications, emails, DB writes or ledger rows were produced")
    return 0


if __name__ == "__main__":
    sys.exit(main())
