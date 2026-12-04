"""Persistent one-minute job closure email batches."""

import html
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from pymongo import UpdateOne


# Allow writes that began at the end of a clock minute to finish.
SETTLE_SECONDS = 5
CLAIM_SECONDS = 15 * 60
RETRY_SECONDS = 5 * 60


def closure_message(jobs):
    subject = f"Job Closed: {jobs[0]['job_title']}" if len(jobs) == 1 else f"{len(jobs)} Jobs Closed"
    rows = "".join(
        f"<tr><td>{html.escape(job['job_title'])}</td><td>{html.escape(job['job_id'])}</td></tr>"
        for job in jobs
    )
    intro = "These jobs are closed to submissions." if len(jobs) > 1 else "This job is closed to submissions."
    body = (f"<h2>{html.escape(subject)}</h2><p>{intro}</p>"
            f"<table cellpadding='8'><tr><th>Job title</th><th>Job ID</th></tr>{rows}</table>")
    plain = intro + "\n\n" + "\n".join(f"{job['job_title']} ({job['job_id']})" for job in jobs)
    return subject, body, plain


class MongoClosureQueue:
    """Each bell notification is also its recipient's durable email queue entry."""

    def __init__(self, notifications, acquire_lease, release_lease):
        self.notifications = notifications
        self.acquire_lease = acquire_lease
        self.release_lease = release_lease

    def enqueue(self, jobs, recipients, minute, created_at):
        writes = []
        for job in jobs:
            for email in recipients:
                key = {"type": "job_closed", "user_email": email, "job_id": job["job_id"]}
                # Match pre-digest notifications too. A deterministic _id also
                # prevents concurrent inserts of two alerts for the same job.
                doc_id = str(uuid5(NAMESPACE_URL, f"vms:closure:{email}:{job['job_id']}"))
                writes.append(UpdateOne(key, {"$setOnInsert": {
                    "_id": doc_id, "id": doc_id, "job_title": job["title"],
                    "email_sent": False, "read": False, "created_at": created_at,
                    "closure_minute": minute, "closure_due": minute + 60 + SETTLE_SECONDS,
                }}, upsert=True))
        if writes:
            self.notifications.bulk_write(writes, ordered=False)

    def claim(self, now):
        due = {"closure_due": {"$lte": now}}
        if self.notifications.find_one(due, {"_id": 1}) is None:
            return None
        lock = "closure_digest_claim"
        if not self.acquire_lease(lock, 60):
            return None
        try:
            first = self.notifications.find_one(due, sort=[("closure_due", 1)])
            if first is None:
                return None
            group = {**due, "user_email": first["user_email"], "closure_minute": first["closure_minute"]}
            jobs = list(self.notifications.find(group, {"job_id": 1, "job_title": 1}).sort("job_id", 1))
            claim_id = uuid4().hex
            ids = [job["_id"] for job in jobs]
            self.notifications.update_many({"_id": {"$in": ids}, **due}, {"$set": {
                "closure_due": now + CLAIM_SECONDS, "closure_claim": claim_id,
            }})
            return first["user_email"], jobs, claim_id
        finally:
            self.release_lease(lock)

    def finish(self, claim_id, sent, now):
        changes = {"$unset": {"closure_claim": ""}}
        if sent:
            changes["$unset"]["closure_due"] = ""
            changes["$set"] = {"email_sent": True}
        else:
            changes["$set"] = {"closure_due": now + RETRY_SECONDS}
        self.notifications.update_many({"closure_claim": claim_id}, changes)


class LocalClosureQueue:
    """The file-storage deployment shares this queue across its API workers."""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / "closure_emails.sqlite3"

    def enqueue(self, jobs, recipients, minute, created_at):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS closures (
                email TEXT, minute INTEGER, job_id TEXT, job_title TEXT, due INTEGER, claim TEXT,
                PRIMARY KEY (email, minute, job_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS closures_due ON closures(due)")
            db.executemany("INSERT OR IGNORE INTO closures VALUES (?, ?, ?, ?, ?, NULL)", (
                (email, minute, job["job_id"], job["title"], minute + 60 + SETTLE_SECONDS)
                for job in jobs for email in recipients
            ))

    def claim(self, now):
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            first = db.execute("SELECT email, minute FROM closures WHERE due <= ? ORDER BY due LIMIT 1",
                               (now,)).fetchone()
            if not first:
                return None
            claim_id = uuid4().hex
            db.execute("UPDATE closures SET due = ?, claim = ? WHERE email = ? AND minute = ? AND due <= ?",
                       (now + CLAIM_SECONDS, claim_id, *first, now))
            jobs = [{"job_id": job_id, "job_title": title} for job_id, title in db.execute(
                "SELECT job_id, job_title FROM closures WHERE claim = ? ORDER BY job_id", (claim_id,)
            )]
            return first[0], jobs, claim_id

    def finish(self, claim_id, sent, now):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            if sent:
                db.execute("DELETE FROM closures WHERE claim = ?", (claim_id,))
            else:
                db.execute("UPDATE closures SET due = ?, claim = NULL WHERE claim = ?",
                           (now + RETRY_SECONDS, claim_id))


def deliver_closure_emails(queue, send):
    while batch := queue.claim(int(time())):
        email, jobs, claim_id = batch
        subject, body, plain = closure_message(jobs)
        sent = send(email, subject, body, plain)
        queue.finish(claim_id, sent, int(time()))
