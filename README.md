# AI Super Manager for Production Follow-Ups

An idempotent Python + SQLite automation agent that reads supervisor updates from a mock Teams inbox, interprets intent using AI (Google Gemini 2.5 Flash API with built-in deterministic NLP fallback), verifies completion against a production tracker, enforces deadlines, and prevents duplicate follow-ups or escalation tickets.

## Retest Safeguards Enforced
1. **Ambiguous Multi-Job Protection:** If an update could refer to two or more jobs, it is logged in `review_queue` without modifying either job.
2. **Current Record & Exact Quantity Verification:** Jobs stay `Open` until a current production record (`saved_at >= job.created_at`) is saved with the exact `job_id` and `expected_qty`. Historical/stale records never close a job.
3. **Crash-Recovery Idempotency:** Outbox persistence is checked before sending follow-ups so even if the agent crashes right after saving an outbox message and before recording completion, replaying the input never sends a second follow-up.

## Setup & Automated Test Commands
1. **Run all automated unit tests (Pass mode):**
   ```bash
   python -m unittest test_super_manager.py -v

