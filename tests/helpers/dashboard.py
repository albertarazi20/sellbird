"""Rows written straight into the dashboard's database (see the ``env`` fixture
in tests/conftest.py)."""

import json
import sqlite3


def run_sql(env, query, params=()):
    with sqlite3.connect(env["db"]) as db:
        db.execute(query, params)


def insert_prospect(env, pid, email, email_status="verified", status="new"):
    run_sql(
        env,
        "INSERT INTO prospects (id, first_name, last_name, email, email_status, "
        "status, company) VALUES (?, '', '', ?, ?, ?, 'Acme')",
        (pid, email, email_status, status),
    )


def insert_campaign(env, cid, prospect_ids):
    run_sql(
        env,
        "INSERT INTO campaigns (id, name, channel, sequence_json, prospect_ids_json, "
        "status) VALUES (?, ?, 'email', ?, ?, 'draft')",
        (
            cid,
            cid,
            json.dumps([{"step": 1, "subject": "hi", "body": "Hi {{company}}", "delay_days": 0}]),
            json.dumps(prospect_ids),
        ),
    )
