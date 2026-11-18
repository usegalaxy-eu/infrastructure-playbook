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

API_URL = os.environ["GALAXY_API_URL"]
API_KEY = os.environ["GALAXY_ADMIN_API_KEY"]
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
    e for e in os.environ.get("GDPR_ADMIN_EMAILS", "").split(",") if e.strip()
)

# NB: the [Galaxy bulk] tag routes this email through the paced 'bulk'
# transport on the maintenance relay (postfix_bulk_subject_regex); regular
# Galaxy email never carries it.
NOTICE_SUBJECT = "[Galaxy bulk] European Galaxy - Updated Terms of Service and Privacy Policy (2026)"
NOTICE_BODY = "Dear Galaxy community, ... (template from issue #1126)"

celery_app = None  # initialised lazily by enqueue_history_purge (stage 3 only)

utcnow = lambda: dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# --- API --------------------------------------------------------------------------

def api(method, path, **kwargs):
    kwargs.setdefault("params", {})["key"] = API_KEY
    r = requests.request(method, f"{API_URL}{path}", timeout=60, **kwargs)
    r.raise_for_status()
    return r.json() if r.content else None


def build_email_id_map():
    """API paths and payloads require Galaxy *encoded* ids, while our SQL yields
    numeric ones. Resolve the mapping via the admin users index (paginated).
    NB: the default index excludes deleted users; stage 4 can target them
    (deactivated shells), so the deleted index is merged in as well."""
    out, offset = {}, 0
    while True:
        page = api("GET", "/api/users", params={"limit": 1000, "offset": offset})
        if not page:
            break
        for u in page:
            out[u["email"].lower()] = u["id"]
        if len(page) < 1000:
            break
        offset += 1000
    offset = 0
    while True:
        page = api("GET", "/api/users/deleted", params={"limit": 1000, "offset": offset})
        if not page:
            break
        for u in page:
            out[u["email"].lower()] = u["id"]
        if len(page) < 1000:
            break
        offset += 1000
    return out


def send_notice(db, encoded_id, user_id):
    expires = utcnow() + NOTICE_EXPIRATION
    resp = api("POST", "/api/notifications", json={
        "recipients": {"user_ids": [encoded_id]},
        "notification": {
            "source": NOTICE_SOURCE,
            "category": NOTICE_CATEGORY,
            "variant": NOTICE_VARIANT,
            "publication_time": utcnow().isoformat(),
            "expiration_time": expires.isoformat(),
            "content": {
                "category": NOTICE_CATEGORY,
                "subject": NOTICE_SUBJECT,
                "message": NOTICE_BODY,
            },
        },
    })
    return resp


def send_deactivation_notice(db, encoded_id):
    """Immediate follow-up to a successful DELETE /api/users (HTTP 204)."""
    expires = utcnow() + NOTICE_EXPIRATION
    return api("POST", "/api/notifications", json={
        "recipients": {"user_ids": [encoded_id]},
        "notification": {
            "source": DEACTIVATION_SOURCE,
            "category": NOTICE_CATEGORY,
            "variant": NOTICE_VARIANT,
            "publication_time": utcnow().isoformat(),
            "expiration_time": expires.isoformat(),
            "content": {
                "category": NOTICE_CATEGORY,
                "subject": DEACTIVATION_SUBJECT,
                "message": DEACTIVATION_BODY,
            },
        },
    })


# --- SQL --------------------------------------------------------------------------

ACTIVE_USERS_SQL = """
    WITH activity AS (
        SELECT u.id, u.email, u.username, u.create_time,
               COALESCE(MAX(s.last_action), u.create_time) AS last_session,
               MAX(j.update_time) AS last_job,
               MAX(h.update_time) AS last_history
        FROM galaxy_user u
        LEFT JOIN galaxy_session s ON s.user_id = u.id
        LEFT JOIN job j ON j.user_id = u.id          -- ix_job_user_id
        LEFT JOIN history h ON h.user_id = u.id      -- ix_history_user_id
        WHERE u.deleted = FALSE
          AND u.purged  = FALSE
          AND u.active = TRUE       -- activated accounts only; 'active' is the
                                    -- email-confirmation flag, NOT a "deleted"
                                    -- marker (API DELETE does not touch it).
                                    -- Never-activated ghost registrations are
                                    -- excluded here (no data, likely invalid
                                    -- addresses) and need a separate policy.
          AND u.email != ALL(%(admin_emails)s)
        GROUP BY u.id
    )
    SELECT id, email, username,
           GREATEST(last_session, COALESCE(last_job, last_session),
                    last_history) AS last_activity
    FROM activity
    WHERE GREATEST(last_session, COALESCE(last_job, last_session),
                   last_history)
              < (now() AT TIME ZONE 'utc') - %(inactivity)s
    ORDER BY last_activity
    LIMIT %(limit)s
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

LATEST_NOTICE_SQL = """
    SELECT n.id, n.create_time, una.seen_time, una.deleted
    FROM user_notification_association una
    JOIN notification n ON n.id = una.notification_id
    WHERE una.user_id = %(user_id)s
      AND n.source = %(source)s
    ORDER BY n.create_time DESC
    LIMIT 1
"""

DEACTIVATED_CANDIDATES_SQL = """
    SELECT u.id, u.email, u.update_time AS deactivated_at
    FROM galaxy_user u
    WHERE u.deleted = TRUE
      AND u.purged  = FALSE
      AND u.update_time < (now() AT TIME ZONE 'utc') - %(window)s
    LIMIT %(limit)s
"""

PURGE_CANDIDATES_SQL = """
    -- Stage 4 anchors on the deactivation marker (u.update_time): stage 3
    -- deletes the user's session rows (IP minimisation), so the session-based
    -- last_action signal is gone by then, and falling back to create_time
    -- would fire stage 4 EARLY for old accounts. u.update_time is bumped by
    -- the stage-2 API DELETE and stays untouched afterwards (stage-3 disk
    -- recalculation is raw SQL, the history purge passes
    -- preserve_owner_update_time=True). Job rows that finish after
    -- deactivation can still extend the window via GREATEST.
    WITH activity AS (
        SELECT u.id, u.email, u.deleted, u.update_time AS deactivated_at,
               MAX(s.last_action) AS last_session,
               MAX(j.update_time) AS last_job
        FROM galaxy_user u
        LEFT JOIN galaxy_session s ON s.user_id = u.id
        LEFT JOIN job j ON j.user_id = u.id          -- ix_job_user_id
        WHERE u.deleted = TRUE                        -- only deactivated accounts:
          AND u.purged  = FALSE                       -- active ones first flow through
                                                        -- stage 1 (notice) -> 2 (deactivate)
                                                        -- -> 3 (data delete), never
                                                        -- pseudonymised without having
                                                        -- received a notice
          -- the 6-month data-retention window after deactivation must have
          -- elapsed before the account record itself is pseudonymised
          AND u.update_time < (now() AT TIME ZONE 'utc') - %(stage3_window)s
          AND u.email != ALL(%(admin_emails)s)
        GROUP BY u.id
    )
    SELECT id, email, deleted,
           GREATEST(last_session, last_job, deactivated_at) AS last_activity
    FROM activity
    WHERE GREATEST(last_session, last_job, deactivated_at)
              < (now() AT TIME ZONE 'utc') - %(window)s
    LIMIT %(limit)s
"""


def latest_notice_time(db, user_id):
    """Latest gdpr notice row for the user, or None. Expired rows are removed
    by Galaxy's daily cleanup task; a missing row deliberately means "notify
    (again)" — see the NOTICE_EXPIRATION comment."""
    with db.cursor() as cur:
        cur.execute(LATEST_NOTICE_SQL, {"user_id": user_id, "source": NOTICE_SOURCE})
        row = cur.fetchone()  # (id, create_time, seen_time, una_deleted)
        if row:
            return row[1], f"notification {row[0]} (una_deleted={row[3]})"
    return None, None


# --- stage actions ------------------------------------------------------------------

def deactivate_user(encoded_id):
    return api("DELETE", f"/api/users/{encoded_id}")


PURGE_TASK_NAME = "galaxy.purge_history_datasets"


def user_pending_data_counts(db, user_id):
    """Dry-run preview: how many of the user's histories are not yet purged
    (`purged IS NOT TRUE` covers legacy rows where purged is NULL), and how
    many datasets inside them still hold files."""
    with db.cursor() as cur:
        cur.execute(
            """SELECT COUNT(DISTINCT h.id), COUNT(hda.id)
               FROM history h
               LEFT JOIN history_dataset_association hda
                      ON hda.history_id = h.id AND hda.purged IS NOT TRUE
               WHERE h.user_id = %s AND h.purged IS NOT TRUE""",
            (user_id,),
        )
        return cur.fetchone()  # (n_histories, n_datasets)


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

    1. enqueue Galaxy's purge_history_datasets celery task (files, HDCAs,
       quota — see enqueue_history_purge), then
    2. mark the history itself deleted+purged in SQL, exactly what
       HistoryManager.purge() does synchronously before dispatching the task.

    Returns the number of histories processed."""
    with db.cursor() as cur:
        cur.execute(
            """SELECT id FROM history
               WHERE user_id = %s AND purged IS NOT TRUE
               ORDER BY id""",
            (user_id,),
        )
        history_ids = [row[0] for row in cur.fetchall()]
    for history_id in history_ids:
        enqueue_history_purge(history_id, user_id)
        with db.cursor() as cur:
            cur.execute(
                "UPDATE history SET deleted = TRUE, purged = TRUE WHERE id = %s",
                (history_id,),
            )
    db.commit()
    return len(history_ids)


CREDENTIAL_COUNT_SQL = """
    SELECT (SELECT COUNT(*) FROM galaxy_session WHERE user_id = %(uid)s),
           (SELECT COUNT(*) FROM api_keys WHERE user_id = %(uid)s),
           (SELECT COUNT(*) FROM oidc_user_authnz_tokens WHERE user_id = %(uid)s),
           (SELECT COUNT(*) FROM password_reset_token WHERE user_id = %(uid)s)
"""


def user_credential_counts(db, user_id):
    """Dry-run preview of purge_user_credentials."""
    with db.cursor() as cur:
        cur.execute(CREDENTIAL_COUNT_SQL, {"uid": user_id})
        sessions, keys, oidc, resets = cur.fetchone()
    return {"sessions": sessions, "api_keys": keys,
            "oidc_tokens": oidc, "password_reset_tokens": resets}


def purge_user_credentials(db, user_id):
    """Remove the user's credentials and session data (data minimisation,
    Art. 5(1)(c) GDPR): API keys, OIDC tokens, password-reset tokens and
    sessions — galaxy_session stores IP addresses, which have no purpose on a
    deactivated account. Galaxy's own user purge (stage 4) leaves all of
    these in place.

    Deletion order matters: job, event and user_action rows reference
    galaxy_session via NO ACTION foreign keys (the columns are nullable), and
    galaxy_session_to_history must be cleared before the sessions (its
    .session_id FK cascades, but a bare session delete can still be blocked
    by rows referencing the session from elsewhere). So: null the
    referencing session_id columns, drop the history links, then delete the
    sessions and the credentials. Idempotent: re-runs delete 0 rows."""
    with db.cursor() as cur:
        cur.execute(
            """UPDATE job SET session_id = NULL
                WHERE session_id IN (SELECT id FROM galaxy_session WHERE user_id = %s)""",
            (user_id,),
        )
        cur.execute(
            """UPDATE event SET session_id = NULL
                WHERE session_id IN (SELECT id FROM galaxy_session WHERE user_id = %s)""",
            (user_id,),
        )
        cur.execute(
            """UPDATE user_action SET session_id = NULL
                WHERE session_id IN (SELECT id FROM galaxy_session WHERE user_id = %s)""",
            (user_id,),
        )
        cur.execute(
            """DELETE FROM galaxy_session_to_history
                WHERE session_id IN (SELECT id FROM galaxy_session WHERE user_id = %s)""",
            (user_id,),
        )
        cur.execute("DELETE FROM galaxy_session WHERE user_id = %s", (user_id,))
        sessions = cur.rowcount
        cur.execute("DELETE FROM api_keys WHERE user_id = %s", (user_id,))
        keys = cur.rowcount
        cur.execute("DELETE FROM oidc_user_authnz_tokens WHERE user_id = %s", (user_id,))
        oidc = cur.rowcount
        cur.execute("DELETE FROM password_reset_token WHERE user_id = %s", (user_id,))
        resets = cur.rowcount
    db.commit()
    return {"sessions": sessions, "api_keys": keys,
            "oidc_tokens": oidc, "password_reset_tokens": resets}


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

    stages = {int(s) for s in args.stages.split(",") if s.strip()}
    if not stages <= {1, 2, 3, 4}:
        ap.error(f"unknown stages in --stages: {sorted(stages - {1, 2, 3, 4})}")

    db = psycopg2.connect(DB_DSN)
    if args.dry_run:
        # hard guarantee: the dry run cannot write anything, even by accident
        # (any DML would fail with ReadOnlySQLTransaction instead of applying)
        db.set_session(readonly=True)
    with db.cursor() as cur:
        cur.execute("SET statement_timeout = %s", (STATEMENT_TIMEOUT,))
    idmap = {} if args.dry_run else build_email_id_map()

    # dry-run must not even create the ledger file
    ledger = ledger_fh = None
    if not args.dry_run:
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

    # Pass 1 — active users: notify (stage 1) or deactivate (stage 2)
    if stages & {1, 2}:
        with db.cursor() as cur:
            cur.execute(ACTIVE_USERS_SQL, {
                "admin_emails": ADMIN_EMAILS,
                "inactivity": STAGE1_INACTIVITY,
                "limit": args.limit,
            })
            for uid, email, username, last_activity in cur.fetchall():
                notice_time, notice_via = latest_notice_time(db, uid)
                came_back = notice_time and last_activity > notice_time

                try:
                    enc = idmap.get(email.lower())
                    if not args.dry_run and not enc:
                        raise RuntimeError(f"no encoded id for {email}")
                    if notice_time is None:
                        if 1 not in stages:
                            print(f"SKIP   user {uid} ({email}) stage 1 disabled")
                            planned["skipped"] += 1
                            continue
                        print(f"STAGE1 notify    user {uid} ({email}) last_activity={last_activity}")
                        if not args.dry_run:
                            send_notice(db, enc, uid)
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
                            deactivate_user(enc)               # DELETE -> HTTP 204
                            # email the user immediately: they can no longer
                            # log in, so this is the only channel that reaches
                            # them; a failure here is logged but the
                            # deactivation itself is already done
                            send_deactivation_notice(db, enc)
                        act(uid, "deactivated")
                        planned["deactivated"] += 1
                    else:
                        print(f"SKIP   user {uid} ({email}) notice {notice_time} within grace")
                        planned["skipped"] += 1
                except Exception as e:
                    # one failing user must not abort the whole run
                    print(f"ERROR  user {uid} ({email}): {e}", file=sys.stderr)
                    act(uid, f"error: {type(e).__name__}")
                    planned["errors"] += 1

    # Pass 2 — deactivated accounts: purge their data through Galaxy's own
    # purge machinery (purge_history_datasets celery task), keep the account
    # shell (stage 3)
    if 3 in stages:
        with db.cursor() as cur:
            cur.execute(DEACTIVATED_CANDIDATES_SQL, {"window": STAGE3_DATA_DELETE, "limit": args.limit})
            for uid, email, deactivated_at in cur.fetchall():
                try:
                    n_hist, n_datasets = user_pending_data_counts(db, uid)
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
                    if args.dry_run:
                        cred = user_credential_counts(db, uid)
                    else:
                        cred = purge_user_credentials(db, uid)
                    cred_str = ", ".join(f"{k}={v}" for k, v in cred.items() if v)
                    if cred_str:
                        print(f"       -> credentials removed: {cred_str}")
                except Exception as e:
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
            for uid, email, deleted, last_activity in cur.fetchall():
                try:
                    print(f"STAGE4 pseudonymise user {uid} ({email}) last_activity={last_activity}")
                    enc = idmap.get(email.lower())
                    if not args.dry_run and not enc:
                        raise RuntimeError(f"no encoded id for {email}")
                    if not args.dry_run:
                        purge_user_record(enc, deleted)
                        # Galaxy's purge leaves the PBKDF2 password hash on
                        # the pseudonymised row (verified against 26.1): it
                        # serves no purpose — the account can never log in
                        # again — and is pure liability. Clear it; the
                        # column is NOT NULL, '' is the minimal placeholder.
                        with db.cursor() as cur:
                            cur.execute("UPDATE galaxy_user SET password = '' WHERE id = %s", (uid,))
                    act(uid, "pseudonymised")
                    planned["purged"] += 1
                except Exception as e:
                    print(f"ERROR  user {uid} ({email}): {e}", file=sys.stderr)
                    act(uid, f"error: {type(e).__name__}")
                    planned["errors"] += 1

    db.commit()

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
