# Night Watch — Byte City Bank Real-Time Fraud Decision Engine

RUET CSE Fest 2K27 AI Hackathon (Mission 01) submission. Night Watch evaluates live banking events against dynamically compiled natural-English fraud rules while maintaining per-session balances, holds, freezes, out-of-order event sequencing, and idempotency.

## Project Structure

```text
app/
  main.py            # FastAPI application (GET /health, POST /decide)
  models.py          # Pydantic schemas for events, responses, and errors
  validation.py      # Envelope, field, type, and account validation
  sessions.py        # Isolated per-session state store
  sequencing.py      # Out-of-order holdback buffer with gap_timeout_ms
  pipeline.py        # Decision pipeline (credits, freeze, funds, rules, capacity, ledger)
  ledger.py          # Balance reservations, captures, releases, and freezes
  features.py        # Point-in-time historical feature computation
  rules/
    compiler.py      # Deterministic English ruleset compiler
    evaluator.py     # Condition tree and operator evaluator
tests/
  conftest.py                        # Test client & event builder fixtures
  test_health_and_validation.py      # /health & HTTP 400/409 validation checks
  test_night_0_fixture.py            # End-to-end replay of Night_Watch_Night_0.json
  test_bank_mechanics_and_ooo.py     # Duplicates, holds, verdicts, freezes, isolation
requirements.txt
Dockerfile
README.md