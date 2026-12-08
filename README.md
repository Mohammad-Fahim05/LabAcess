# LabAccess

A local campus equipment desk for a camera kit, tripod and oscilloscope. Students request a slot, staff review it, and the server rechecks the effective policy, training and availability when issuing a receipt.

![LabAccess student and staff booking walkthrough](demo.gif)

## Inventory and design decisions

| Equipment | Initial policy | Maximum duration |
|---|---|---|
| Camera kit | Camera training and staff approval | 8 hours |
| Tripod | Direct confirmation | 24 hours |
| Oscilloscope | Separate oscilloscope training and staff approval | 2 hours |

The synthetic students start with camera training. Staff can grant instrument-specific training through the training endpoint in /docs. Each unit owns its own availability calendar.

```mermaid
flowchart LR
    UI[Student or staff desk] --> API[FastAPI]
    API --> Draft[LangGraph draft and policy lookup]
    API --> Review[Staff review checkpoint]
    Review --> Confirm[Transactional policy recheck]
    Confirm --> DB[(Booking, receipt and audit history)]
    Draft --> Policies[(Effective policy clauses)]
```

An approval records what staff reviewed. Training can expire or a policy can change before pickup. Confirmation therefore selects the effective policy again while holding the same database lock used for publication. PostgreSQL enforces a half-open range exclusion per equipment ID. Two conflicting inserts cannot both commit, while an 11:00 return and an 11:00 pickup can coexist.

**Policy questions.** Open *Ask about the policy* in the booking assistant. Answers reproduce the selected clause and cite its policy version and section. Pickup and the selected instrument restrict the search. With LAB_EMBED_MODEL=all-minilm and Ollama running, the service ranks clauses with lexical and embedding scores. PostgreSQL uses pgvector when its vector extension is enabled. The offline default uses lexical retrieval. The demo policy corpus is synthetic.

**Docker.** Set LAB_PORT=18080 to run Compose beside the Desktop application. The Compose database image includes pgvector. Enable it in an existing database with `docker compose exec db psql -U lab -d labaccess -c "CREATE EXTENSION IF NOT EXISTS vector"`. Set LAB_EMBED_MODEL before starting Compose to enable semantic policy answers. On Windows, the container connects to Ollama through host.docker.internal.

## Start on Windows

Double-click **start.cmd**, keep its terminal open, and visit **http://127.0.0.1:8000**. Stop the server with Ctrl+C. A clean installation needs Python 3.13 with pip and internet access once. The launcher creates a virtual environment, installs free dependencies and applies migrations. Subsequent launches work offline. SQLite stores the local desk in labaccess.db beside the code. Keep that file to retain history. Campus time is India Standard Time.

| Role | Username | Initial local password |
|---|---|---|
| Student | student | student-demo |
| Second student | student2 | student2-demo |
| Staff | staff | staff-demo |

## Walk through a booking

1. Sign in as student. Ask for **Camera tomorrow from 10:00 to 12:00**. Review the draft, check availability and select **Request kit**.
2. Open a private browser window as staff. Read the policy citation and approve the request. A rejection is final for that immutable request.
3. To demonstrate stale approval, publish a new policy with an effective time before pickup. Keep approval required. Click **Recheck and confirm**. The history records **approval_stale**. Approve under the new version.
4. Return to the student window, refresh and confirm. Save the receipt. Restart the server and sign back in to retrieve it. Repeating confirmation through the API returns the same receipt.
5. Try the same slot as student2. Approval can succeed, but confirmation reports **slot_taken**. The availability check shows the conflicting return time. A booking may start exactly when the previous one ends.

The initial training credentials cover one year from database creation. Staff can update training through the interactive API at **/docs**. Entering new times creates a new request. Repeating the same student, equipment and times retrieves its original history.

## Implementation

- **app.py** contains authenticated FastAPI routes, role and ownership checks and transactional booking decisions. **policy.py** contains the pure eligibility rules.
- **db.py** and **migrations/** define storage, transaction coordination and fixtures. Local sessions use random tokens, hashed at rest. Passwords use salted scrypt.
- **assistant.py** interprets requests and retrieves cited evidence for the effective policy. The offline parser supports today, tomorrow or an ISO date, plus explicit 24-hour times. Optional Ollama accepts freer phrasing. The student reviews either draft before submission.
- **workflow.py** implements a LangGraph staff-review interrupt. Each request stores its serialized review checkpoint in the same transaction as its audit transition. That lets approval resume after a restart using either database.
- **index.html** contains both role-based views and requires no frontend build.

Policy publication, staff decisions, training changes and confirmation lock the same equipment row in PostgreSQL. SQLite uses an immediate write transaction. A unique request identity prevents duplicate submissions. A unique booking request ID and a database interval constraint prevent duplicate or overlapping reservations. Instants use UTC and microsecond precision. Audit entries identify the actor, policy version and decision.

## PostgreSQL and optional local AI

With Docker Desktop's Linux engine running, use **docker compose up --build** from this directory. Stop the local launcher first if it uses port 8000. Compose starts one web process and PostgreSQL on a named volume. Use **docker compose down** to stop them while retaining the data. A native PostgreSQL database also works via DATABASE_URL using the postgresql+psycopg driver. The migration needs permission to create btree_gist. SQLite and PostgreSQL are independent installations.

For live language interpretation, start Ollama with an installed local model and set LAB_MODEL to its tag before launching. For example, in PowerShell use **$env:LAB_MODEL='llama3.2:1b'**. The app contacts Ollama on loopback. A timeout, unclear request or unavailable model leaves the booking state untouched. No API key is needed.

The default accounts are for local demonstration. For a fresh HTTPS deployment, configure LAB_STUDENT_PASSWORD, LAB_STUDENT2_PASSWORD and LAB_STAFF_PASSWORD before the first start, set APP_ENV=production for secure session cookies, and use a persistent PostgreSQL database. Run a single application worker. Health and readiness endpoints are /healthz and /readyz.

## Verification

Run **.\.venv\Scripts\python -m unittest -v** from this folder. By default tests create a temporary SQLite database. To run against PostgreSQL, set TEST_DATABASE_URL to a dedicated disposable database ending in **_test**. The suite clears workflow data there. GitHub Actions is configured to run both variants.

All 20 tests passed on local SQLite and in the PostgreSQL 17 Compose deployment. The overlapping pair produced one success and one conflict. One simulated lost-response retry returned the original receipt with zero extra bookings. Publication ordering, training expiry, adjacent slots, rejection, privacy, model timeout and database failure are covered. A Chromium smoke test completed a real student/staff booking across two server restarts, including restoration of the pending approval and the final receipt.

To repeat the optional browser check, install Playwright into the environment, run **python -m playwright install chromium**, and run **python browser_smoke.py** with that environment active. CHROMIUM_PATH can point to an existing Chromium executable.

The synthetic fixture has one applicable policy passage per booking date. The search test verifies four labeled questions and abstention for a fifth. A meaningful hybrid Recall@5 comparison needs a larger labeled collection. There is no public deployment or hosted performance claim.
## Local measurements

A separate Windows SQLite run used 20 adjacent one-hour requests, one staff approval per request, and one confirmation retry per receipt. It produced 20 bookings from 40 confirmation calls, with zero duplicate writes. P95 was 8.78 ms for offline assistant requests and 11.24 ms for first confirmation. Timings used an in-process FastAPI client and the inclusive sample percentile, so they exclude browser and network time.

**evaluate_search.py** compares PostgreSQL full-text search and hybrid search against eight labeled questions over eight synthetic passages. Run it with DATABASE_URL set to PostgreSQL. Add **--model all-minilm** with the model installed in Ollama for the hybrid run. It uses a temporary table. An installed pgvector extension supplies cosine distance, and plain PostgreSQL can calculate the same cosine score over arrays. Embedding time is excluded from database search timing. The corpus is a small retrieval experiment and does not change the lab's booking rules.
The measured native PostgreSQL run with all-minilm and array cosine scoring returned the labeled passage in the top five for 2/8 lexical queries and 7/8 hybrid queries. Database search P95 was 20.04 ms and 22.69 ms respectively. The Compose pgvector run reproduced both scores, with search P95 of 2.58 ms lexical and 1.40 ms hybrid across eight questions.
