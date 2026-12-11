import argparse
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from urllib import request


class SuperManagerDB:
    """SQLite persistence layer for jobs, tracker records, follow-ups, and tickets."""

    def __init__(self, db_path: str = "super_manager.db"):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._create_tables()

    def _create_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                supervisor TEXT NOT NULL,
                expected_qty INTEGER NOT NULL,
                status TEXT NOT NULL,
                deadline_at TEXT NOT NULL,
                followup_sent INTEGER DEFAULT 0,
                ticket_created INTEGER DEFAULT 0,
                notes TEXT
            );

            CREATE TABLE IF NOT EXISTS production_tracker (
                job_id TEXT PRIMARY KEY,
                saved_qty INTEGER NOT NULL,
                saved_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS processed_messages (
                msg_id TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mock_teams_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient TEXT NOT NULL,
                job_id TEXT NOT NULL,
                message TEXT NOT NULL,
                sent_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mock_tickets (
                ticket_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                supervisor TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        self.conn.commit()

    def load_from_json(self, json_path: str = "sample_data.json"):
        base_dir = os.path.dirname(os.path.abspath(__file__))
        full_path = json_path if os.path.isabs(json_path) else os.path.join(base_dir, json_path)

        with open(full_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        now = datetime.now()
        for job in data.get("jobs", []):
            deadline = (now + timedelta(minutes=job["deadline_offset_minutes"])).strftime("%Y-%m-%d %H:%M:%S")
            self.conn.execute("""
                INSERT OR IGNORE INTO jobs (job_id, supervisor, expected_qty, status, deadline_at)
                VALUES (?, ?, ?, 'Open', ?)
            """, (job["job_id"], job["supervisor"], job["expected_qty"], deadline))

        for rec in data.get("initial_tracker_records", []):
            self.conn.execute("""
                INSERT OR IGNORE INTO production_tracker (job_id, saved_qty, saved_at)
                VALUES (?, ?, ?)
            """, (rec["job_id"], rec["saved_qty"], now.strftime("%Y-%m-%d %H:%M:%S")))

        self.conn.commit()
        return data.get("mock_teams_inbox", [])

    def close(self):
        self.conn.close()


def interpret_message_with_ai(text: str) -> dict:
    """
    Uses AI (Google Gemini 2.5 Flash REST API if GEMINI_API_KEY is set;
    otherwise falls back to a deterministic NLP parser) to extract intent and job IDs.
    Code still enforces all deadlines, deduplication, and tracker verification.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            url = f"https://googleapis.com{api_key}"
            prompt = (
                "Extract structured intent from this factory supervisor Teams message. "
                "Return ONLY valid JSON with exact keys: "
                "job_ids (list of uppercase job codes like ['JOB-101']), "
                "intent ('DONE' if supervisor claims completion/finished/saved, else 'OTHER'), "
                "ambiguous (boolean: true if job ID is missing, multiple, or uncertain like 'or'/'maybe'). "
                f"Message: {text}"
            )
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
            req = request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            with request.urlopen(req, timeout=8) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                raw_text = body["candidates"][0]["content"]["parts"][0]["text"].strip()
                raw_text = raw_text.removeprefix("```json").removesuffix("```").strip()
                parsed = json.loads(raw_text)
                if isinstance(parsed.get("job_ids"), list) and "intent" in parsed and "ambiguous" in parsed:
                    return parsed
        except Exception:
            pass

    found_ids = re.findall(r"JOB-\d+", text.upper())
    unique_ids = list(dict.fromkeys(found_ids))
    is_done = bool(re.search(r"\b(done|completed|finished|saved|ready|closed)\b", text.lower()))
    has_uncertainty = bool(re.search(r"\b(or|maybe|either|not sure|guess|probably|\?)\b", text.lower()))
    is_ambiguous = (len(unique_ids) != 1) or has_uncertainty

    return {
        "job_ids": unique_ids,
        "intent": "DONE" if is_done else "OTHER",
        "ambiguous": is_ambiguous,
    }


class AISuperManager:
    """Deterministic rule engine enforcing verification, deduplication, and escalation."""

    def __init__(self, db: SuperManagerDB, tracker_available: bool = True):
        self.db = db
        self.tracker_available = tracker_available

    def _log(self, category: str, detail: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] [{category}] {detail}")

    def _send_mock_followup(self, job_id: str, supervisor: str, message: str):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.db.conn.execute(
            "INSERT INTO mock_teams_outbox (recipient, job_id, message, sent_at) VALUES (?, ?, ?, ?)",
            (supervisor, job_id, message, now),
        )
        self.db.conn.execute("UPDATE jobs SET followup_sent = 1 WHERE job_id = ?", (job_id,))
        self.db.conn.commit()
        self._log("FOLLOW-UP SENT", f"To {supervisor} ({job_id}): \"{message}\"")

    def _create_mock_ticket(self, job_id: str, supervisor: str, reason: str):
        ticket_id = f"TKT-{job_id}"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.db.conn.execute(
            "INSERT OR IGNORE INTO mock_tickets (ticket_id, job_id, supervisor, reason, created_at) VALUES (?, ?, ?, ?, ?)",
            (ticket_id, job_id, supervisor, reason, now),
        )
        self.db.conn.execute(
            "UPDATE jobs SET ticket_created = 1, status = 'Escalated' WHERE job_id = ?",
            (job_id,),
        )
        self.db.conn.commit()
        self._log("TICKET CREATED", f"{ticket_id} -> {supervisor} | {reason}")

    def _mark_message_processed(self, msg_id: str):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.db.conn.execute(
            "INSERT OR IGNORE INTO processed_messages (msg_id, processed_at) VALUES (?, ?)",
            (msg_id, now),
        )
        self.db.conn.commit()

    def process_message(self, msg: dict):
        msg_id = msg["msg_id"]
        sender = msg["sender"]
        text = msg["text"]

        # Rule 3: Prevent duplicate processing across retries or restarts
        seen = self.db.conn.execute(
            "SELECT 1 FROM processed_messages WHERE msg_id = ?", (msg_id,)
        ).fetchone()
        if seen:
            self._log("DUPLICATE SKIPPED", f"Message {msg_id} already processed; no duplicate action taken.")
            return

        parsed = interpret_message_with_ai(text)
        self._log("MESSAGE PARSED", f"{msg_id} ({sender}): \"{text}\" -> {parsed}")

        # Rule 4a: Ambiguous or missing job ID -> leave Pending Review instead of guessing
        if parsed["ambiguous"] or not parsed["job_ids"]:
            if parsed["job_ids"]:
                first_id = parsed["job_ids"][0]
                self.db.conn.execute(
                    "UPDATE jobs SET status = 'Pending Review', notes = ? WHERE job_id = ?",
                    (f"Ambiguous reference in {msg_id}: {text}", first_id),
                )
                self.db.conn.commit()
            self._log("PENDING REVIEW", f"Ambiguous job reference in {msg_id}. Left for manual review without guessing.")
            self._mark_message_processed(msg_id)
            return

        job_id = parsed["job_ids"][0]
        job = self.db.conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not job:
            self._log("PENDING REVIEW", f"Unknown job ID {job_id} in {msg_id}. Left for manual review.")
            self._mark_message_processed(msg_id)
            return

        # Rule 4b: Unavailable tracker -> leave Pending Review instead of guessing
        if not self.tracker_available:
            self.db.conn.execute(
                "UPDATE jobs SET status = 'Pending Review', notes = 'Tracker unavailable during check' WHERE job_id = ?",
                (job_id,),
            )
            self.db.conn.commit()
            self._log("PENDING REVIEW", f"Production tracker unavailable for {job_id}. Left Pending Review.")
            self._mark_message_processed(msg_id)
            return

        if job["status"] == "Closed":
            self._log("ALREADY CLOSED", f"{job_id} is already Closed. Ignoring extra update.")
            self._mark_message_processed(msg_id)
            return

        # Verify completion against production tracker
        tracker_row = self.db.conn.execute(
            "SELECT * FROM production_tracker WHERE job_id = ?", (job_id,)
        ).fetchone()

        if tracker_row and tracker_row["saved_qty"] >= job["expected_qty"]:
            # Rule 1: Matching saved record closes the job without a reminder
            self.db.conn.execute(
                "UPDATE jobs SET status = 'Closed', notes = 'Verified saved in production tracker' WHERE job_id = ?",
                (job_id,),
            )
            self.db.conn.commit()
            self._log(
                "JOB CLOSED",
                f"{job_id} verified in tracker ({tracker_row['saved_qty']}/{job['expected_qty']} pcs). Closed with 0 reminders."
            )
        elif parsed["intent"] == "DONE":
            # Rule 2 & 3: "Done" without saved record triggers ONE follow-up; job stays Open
            if job["followup_sent"] == 0:
                self._send_mock_followup(
                    job_id,
                    job["supervisor"],
                    f"Hi {job['supervisor']}, you marked {job_id} done, but no saved record ({job['expected_qty']} pcs) appears in the tracker yet. Please save the entry so we can close this job."
                )
            else:
                self._log(
                    "FOLLOW-UP SUPPRESSED",
                    f"{job_id} still has no saved record, but 1 follow-up was already sent. Job remains Open."
                )

        self._mark_message_processed(msg_id)

    def check_deadlines(self):
        """Creates at most ONE mock ticket per overdue job if proof is still missing."""
        if not self.tracker_available:
            self._log("DEADLINE CHECK SKIPPED", "Tracker unavailable; cannot verify overdue jobs.")
            return

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        overdue_jobs = self.db.conn.execute("""
            SELECT * FROM jobs
            WHERE status IN ('Open', 'Pending Review')
              AND deadline_at < ?
              AND ticket_created = 0
        """, (now_str,)).fetchall()

        for job in overdue_jobs:
            tracker_row = self.db.conn.execute(
                "SELECT * FROM production_tracker WHERE job_id = ?", (job["job_id"],)
            ).fetchone()

            if tracker_row and tracker_row["saved_qty"] >= job["expected_qty"]:
                self.db.conn.execute(
                    "UPDATE jobs SET status = 'Closed', notes = 'Verified during deadline sweep' WHERE job_id = ?",
                    (job["job_id"],),
                )
                self.db.conn.commit()
            else:
                self._create_mock_ticket(
                    job["job_id"],
                    job["supervisor"],
                    f"Configurable deadline passed without saved tracker proof for {job['job_id']} ({job['expected_qty']} pcs)."
                )


def run_demo():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    db_file = os.path.join(base_dir, "super_manager.db")
    if os.path.exists(db_file):
        os.remove(db_file)

    db = SuperManagerDB(db_file)
    inbox = db.load_from_json("sample_data.json")
    agent = AISuperManager(db, tracker_available=True)

    print("=================================================================")
    print("CASE 1: Matching saved record closes the job without a reminder")
    print("=================================================================")
    agent.process_message(inbox[0])

    print("\n=================================================================")
    print("CASE 2: 'Done' without saved record triggers 1 follow-up; stays Open")
    print("=================================================================")
    agent.process_message(inbox[1])

    print("\n=================================================================")
    print("CASE 3: Duplicate update or restart does NOT send 2nd follow-up/ticket")
    print("=================================================================")
    agent.process_message(inbox[2])
    agent.process_message(inbox[3])
    restarted_agent = AISuperManager(db, tracker_available=True)
    restarted_agent.check_deadlines()
    restarted_agent.check_deadlines()

    print("\n=================================================================")
    print("CASE 2 FOLLOW-UP RESOLUTION: Tracker updated -> new message closes job")
    print("=================================================================")
    db.conn.execute(
        "INSERT INTO production_tracker (job_id, saved_qty, saved_at) VALUES (?, ?, ?)",
        ("JOB-102", 80, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    db.conn.commit()
    restarted_agent.process_message({
        "msg_id": "MSG-005",
        "sender": "Suresh (Line 2)",
        "text": "Saved JOB-102 in tracker now, done"
    })

    print("\n=================================================================")
    print("CASE 4: Ambiguous job number OR unavailable tracker -> Pending Review")
    print("=================================================================")
    restarted_agent.process_message(inbox[4])
    offline_agent = AISuperManager(db, tracker_available=False)
    offline_agent.process_message({
        "msg_id": "MSG-006",
        "sender": "Vikas (Line 4)",
        "text": "JOB-104 is done"
    })

    print("\n=================================================================")
    print("FINAL DATABASE SUMMARY (Jobs, Follow-ups, Tickets)")
    print("=================================================================")
    for row in db.conn.execute("SELECT job_id, supervisor, status, followup_sent, ticket_created, notes FROM jobs"):
        print(dict(row))

    print("\nMock Teams Outbox Count:", db.conn.execute("SELECT COUNT(*) FROM mock_teams_outbox").fetchone()[0])
    print("Mock Tickets Created Count:", db.conn.execute("SELECT COUNT(*) FROM mock_tickets").fetchone()[0])
    db.close()


def run_custom_case(msg_id: str, sender: str, text: str, tracker_offline: bool):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    db_file = os.path.join(base_dir, "super_manager.db")
    db = SuperManagerDB(db_file)
    db.load_from_json("sample_data.json")
    agent = AISuperManager(db, tracker_available=not tracker_offline)
    agent.process_message({"msg_id": msg_id, "sender": sender, "text": text})
    agent.check_deadlines()
    db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AI Super Manager for Production Follow-Ups")
    parser.add_argument("--message", type=str, help="Run a single custom supervisor message against current DB")
    parser.add_argument("--msg-id", type=str, default="MSG-CUSTOM", help="Unique ID for custom message")
    parser.add_argument("--sender", type=str, default="Reviewer", help="Sender name for custom message")
    parser.add_argument("--tracker-offline", action="store_true", help="Simulate production tracker outage")
    args = parser.parse_args()

    if args.message:
        run_custom_case(args.msg_id, args.sender, args.message, args.tracker_offline)
    else:
        run_demo()

