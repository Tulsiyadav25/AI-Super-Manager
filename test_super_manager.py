
import os
import tempfile
import unittest
from datetime import datetime, timedelta

from super_manager import AISuperManager, SuperManagerDB


class SimulatedCrashError(RuntimeError):
    """Raised to simulate an unexpected agent crash mid-execution."""


class TestSuperManagerRetest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_super_manager.db")
        self.db = SuperManagerDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp_dir.cleanup()

    def _seed_job(self, job_id: str, supervisor: str = "Floor Lead", expected_qty: int = 100):
        now = datetime.now()
        created_at = now.isoformat(timespec="microseconds")
        deadline_at = (now + timedelta(hours=2)).isoformat(timespec="microseconds")
        self.db.conn.execute(
            """
            INSERT INTO jobs (job_id, supervisor, expected_qty, status, created_at, deadline_at)
            VALUES (?, ?, ?, 'Open', ?, ?)
            """,
            (job_id, supervisor, expected_qty, created_at, deadline_at),
        )
        self.db.conn.commit()

    def test_1_ambiguous_update_flags_review_without_changing_either_job(self):
        """Requirement 1: Two possible jobs -> flag for review without changing either job."""
        self._seed_job("JOB-201", expected_qty=100)
        self._seed_job("JOB-202", expected_qty=100)

        agent = AISuperManager(self.db, tracker_available=True)
        agent.process_message({
            "msg_id": "MSG-AMB-1",
            "sender": "Vikas",
            "text": "Finished JOB-201 or JOB-202, please check"
        })

        job_201 = self.db.conn.execute("SELECT * FROM jobs WHERE job_id = 'JOB-201'").fetchone()
        job_202 = self.db.conn.execute("SELECT * FROM jobs WHERE job_id = 'JOB-202'").fetchone()
        review_rows = self.db.conn.execute("SELECT * FROM review_queue").fetchall()

        self.assertEqual(job_201["status"], "Open")
        self.assertIsNone(job_201["notes"])
        self.assertEqual(job_202["status"], "Open")
        self.assertIsNone(job_202["notes"])
        self.assertEqual(len(review_rows), 1)
        self.assertEqual(review_rows[0]["candidate_job_ids"], "JOB-201,JOB-202")

    def test_2_old_record_and_wrong_qty_keep_job_open_until_current_exact_record(self):
        """Requirement 2: Old record or wrong quantity keeps job Open; current matching record closes it."""
        self._seed_job("JOB-301", expected_qty=80)

        # Old record saved 1 day before job creation
        old_ts = (datetime.now() - timedelta(days=1)).isoformat(timespec="microseconds")
        self.db.conn.execute(
            "INSERT INTO production_tracker (job_id, saved_qty, saved_at) VALUES (?, ?, ?)",
            ("JOB-301", 80, old_ts),
        )
        self.db.conn.commit()

        agent = AISuperManager(self.db, tracker_available=True)
        agent.process_message({
            "msg_id": "MSG-OLD-1",
            "sender": "Suresh",
            "text": "JOB-301 is done"
        })

        job = self.db.conn.execute("SELECT * FROM jobs WHERE job_id = 'JOB-301'").fetchone()
        self.assertEqual(job["status"], "Open", "Old production record should NOT close the job.")

        # Current record with wrong quantity (75 != 80)
        now_ts = datetime.now().isoformat(timespec="microseconds")
        self.db.conn.execute(
            "INSERT INTO production_tracker (job_id, saved_qty, saved_at) VALUES (?, ?, ?)",
            ("JOB-301", 75, now_ts),
        )
        self.db.conn.commit()

        agent.process_message({
            "msg_id": "MSG-WRONG-QTY",
            "sender": "Suresh",
            "text": "JOB-301 is done"
        })
        job = self.db.conn.execute("SELECT * FROM jobs WHERE job_id = 'JOB-301'").fetchone()
        self.assertEqual(job["status"], "Open", "Wrong quantity should NOT close the job.")

        # Current record with exact quantity (80 == 80)
        self.db.conn.execute(
            "INSERT INTO production_tracker (job_id, saved_qty, saved_at) VALUES (?, ?, ?)",
            ("JOB-301", 80, now_ts),
        )
        self.db.conn.commit()

        agent.process_message({
            "msg_id": "MSG-VALID-NOW",
            "sender": "Suresh",
            "text": "Saved JOB-301 with 80 pcs, done"
        })
        job = self.db.conn.execute("SELECT * FROM jobs WHERE job_id = 'JOB-301'").fetchone()
        self.assertEqual(job["status"], "Closed")

    def _simulate_crash_and_replay(self, job_id: str, msg_id: str, duplicate_protection: bool) -> int:
        self._seed_job(job_id, supervisor="Amit", expected_qty=150)

        def crash_hook():
            raise SimulatedCrashError("Simulated crash right after outbox save!")

        crashing_agent = AISuperManager(
            self.db,
            tracker_available=True,
            duplicate_protection=duplicate_protection,
            after_followup_hook=crash_hook,
        )

        msg = {"msg_id": msg_id, "sender": "Amit", "text": f"{job_id} is completed"}

        with self.assertRaises(SimulatedCrashError):
            crashing_agent.process_message(msg)

        # Restart agent and replay the exact same input
        restarted_agent = AISuperManager(
            self.db,
            tracker_available=True,
            duplicate_protection=duplicate_protection,
        )
        restarted_agent.process_message(msg)

        return self.db.conn.execute(
            "SELECT COUNT(*) FROM mock_teams_outbox WHERE job_id = ?", (job_id,)
        ).fetchone()[0]

    def test_3_crash_recovery_prevents_duplicate_followup(self):
        """
        Requirement 3: Crash after mock messaging saves follow-up & before recording success;
        restart + replay keeps only 1 follow-up (fails when DISABLE_DUPLICATE_PROTECTION=1).
        """
        protection_on = os.getenv("DISABLE_DUPLICATE_PROTECTION", "0") != "1"
        count = self._simulate_crash_and_replay(
            job_id="JOB-901",
            msg_id="MSG-901",
            duplicate_protection=protection_on,
        )
        self.assertEqual(count, 1, f"Expected 1 follow-up after crash replay, got {count}.")

    def test_4_disabling_protection_causes_duplicate_and_fails_assertion(self):
        """Proves the assertion fails when duplicate protection is turned off."""
        count = self._simulate_crash_and_replay(
            job_id="JOB-902",
            msg_id="MSG-902",
            duplicate_protection=False,
        )
        with self.assertRaises(AssertionError):
            self.assertEqual(count, 1)
        self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)