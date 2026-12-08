# LabAccess · Campus equipment booking

Book a campus camera, tripod, or oscilloscope and see the rule behind each decision. Students can describe a loan in everyday language. Staff review requests, and the desk checks training, policy, and availability again before issuing a receipt.

![LabAccess walkthrough showing the sunlit lab homepage, student booking desk, staff review, and confirmed receipt](demo.gif)

[Run on Windows](#run-on-windows) · [Try a booking](#try-a-booking) · [How confirmation works](#how-confirmation-works) · [Roadmap](#roadmap)

## Run on Windows

Install Python 3.13, open the project folder, and double-click **start.cmd**. The first launch installs dependencies and prepares the SQLite database. Keep the terminal open while using the desk. The demo works offline after setup. [Open the local desk](http://127.0.0.1:8000)

| Local demo account | Username | Password |
|---|---|---|
| Student | student | student-demo |
| Second student | student2 | student2-demo |
| Staff reviewer | staff | staff-demo |

## Try a booking

1. Sign in as **student** and enter **Camera tomorrow from 10:00 to 12:00** in the booking assistant. Review the dates in India Standard Time, check availability, then select **Request kit**.
2. Open a private window and sign in as **staff**. Read the cited policy and approve the request.
3. Return to the student window, refresh, and select **Recheck and confirm**. The receipt and audit history remain available after restarting the server.

| Equipment in the demo | Maximum loan | Eligibility at confirmation |
|---|---:|---|
| Camera kit | 8 hours | Valid camera training and staff approval |
| Tripod | 24 hours | Direct confirmation |
| Oscilloscope | 2 hours | Valid oscilloscope training and staff approval |

## How confirmation works

**Approval does not reserve a slot.** To see why the final check matters, approve a camera request and publish a newer policy effective before pickup. Keep staff approval required. Confirming the request now records a stale approval. The reviewer can inspect the new version and approve again.

| When something changes | What the desk does |
|---|---|
| Training expires during the requested loan | Blocks confirmation and records the reason. |
| Two students confirm overlapping slots | Commits one booking. PostgreSQL enforces the overlap rule per equipment ID. Adjacent slots can both be booked. |
| The connection drops after the booking commits | Returns the original receipt when the client retries. |
| The server restarts during staff review | Restores the pending request and its LangGraph review checkpoint. |

## Project guide

| File | Responsibility |
|---|---|
| [index.html](index.html) | Student and staff screens, booking assistant, receipts, and audit history |
| [app.py](app.py) | FastAPI endpoints for sign-in, requests, review, policy publication, and confirmation |
| [policy.py](policy.py) | Eligibility rules for time, training, and approval versions |
| [db.py](db.py) and [migrations](migrations/) | Persistent records, transactions, constraints, and schema upgrades |
| [assistant.py](assistant.py) | Natural-language drafts and answers with policy-version and section citations |
| [workflow.py](workflow.py) | Durable pause and resume for staff review |

<details>
<summary>Architecture and optional integrations</summary>

```mermaid
flowchart LR
    Student[Student desk] --> API[FastAPI]
    Staff[Staff desk] --> API
    API --> Assistant[Draft and policy lookup]
    API --> Review[LangGraph review]
    Review --> Check[Recheck policy and training]
    Check --> DB[(Booking, receipt and audit)]
```

**PostgreSQL.** With Docker Desktop running, start the web app and PostgreSQL together. This example leaves port 8000 available for the Windows demo.

```powershell
$env:LAB_PORT = "18080"
docker compose up --build -d
```

Open [the Docker desk](http://127.0.0.1:18080). Run `docker compose down` to stop the containers and retain the database volume.

**Local AI.** The default assistant uses an offline parser and lexical policy search. For the Windows launcher, set `LAB_MODEL` to an installed Ollama model tag for freer phrasing. Set `LAB_EMBED_MODEL` to an installed embedding model for hybrid retrieval. When PostgreSQL has the vector extension enabled, pgvector computes similarity at query time. The eligible policy is selected using the equipment and pickup date.

</details>

## Verification

Run the suite after the Windows launcher has installed dependencies.

```powershell
.\.venv\Scripts\python -m unittest -v
```

The suite contains 20 tests. GitHub Actions runs it on SQLite and PostgreSQL, including competing confirmations, lost responses, stale approvals, and training expiry. Local PostgreSQL tests require a disposable database with a name ending in `_test`, supplied through `TEST_DATABASE_URL`. [CI workflow](.github/workflows/tests.yml)

## Roadmap

The current release is a local demonstration with three predefined equipment types and demo accounts. The next milestones are production credential checks and login throttling, followed by staff-managed equipment categories and individually tagged units. Cancellation, checkout, returns, maintenance, notifications, and a hosted pilot are planned.
