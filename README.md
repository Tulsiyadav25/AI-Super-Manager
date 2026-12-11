# AI Super Manager for Production Follow-Ups

An idempotent Python + SQLite automation agent that reads supervisor updates from a mock Teams inbox, interprets intent using AI (Google Gemini 2.5 Flash API with built-in deterministic NLP fallback), verifies completion against a production tracker, enforces deadlines, and prevents duplicate follow-ups or escalation tickets.

## Architecture Overview
- **AI Interpretation (`interpret_message_with_ai`):** Extracts `job_ids`, `intent`, and `ambiguous` flags from unstructured supervisor messages. Uses Google Gemini when `GEMINI_API_KEY` is configured, and falls back to a deterministic regex/NLP parser for zero-dependency offline execution.
- **Deterministic Enforcement (`AISuperManager` + `SuperManagerDB`):** Code—not the LLM—enforces tracker verification, deadline checks, duplicate message suppression, single follow-up limits, and single ticket creation via SQLite persistence.

## Setup & Run Instructions
1. Ensure Python 3.9+ is installed (uses Python standard library only; zero `pip` packages required).
2. (Optional) Enable live Google Gemini interpretation:
   - Windows CMD: `set GEMINI_API_KEY=your_api_key`
   - Linux/Mac: `export GEMINI_API_KEY=your_api_key`
3. Run the 4-case demonstration suite:
   `python super_manager.py`
4. Run a custom review test case against the persisted SQLite database:
   `python super_manager.py --msg-id MSG-99 --sender "Floor Lead" --message "JOB-104 is completed"`
   *(Add `--tracker-offline` to simulate an unavailable production tracker.)*

## Four Verification Cases Demonstrated
1. **Valid Completion (`JOB-101`):** Supervisor says "done" and production tracker has a matching saved record -> Closes immediately with 0 reminders.
2. **Missing Proof (`JOB-102`):** Supervisor says "done" without a saved record -> Sends 1 follow-up in mock Teams outbox and keeps job `Open` until the record is saved.
3. **Deduplication & Restart Safety (`JOB-102` & `JOB-103`):** Duplicate message IDs, repeated "done" claims, or process restarts never send a 2nd follow-up or create a 2nd ticket.
4. **Ambiguity & Tracker Outage (`JOB-104`):** Ambiguous job numbers or an unavailable tracker move the job to `Pending Review` instead of guessing.

