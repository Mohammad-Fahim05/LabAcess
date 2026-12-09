# LabAccess · Campus equipment booking

Book an individually tagged campus asset and see the rule behind each decision. Students can describe a loan in everyday language. Staff review requests, and the desk checks training, policy, and availability again before issuing a receipt.

![LabAccess walkthrough showing the sunlit lab homepage, student booking desk, staff review, and confirmed receipt](demo.gif)

[Run on Windows](#run-on-windows) · [Try a booking](#try-a-booking) · [How confirmation works](#how-confirmation-works) · [Roadmap](#roadmap)

## Run on Windows

Install Python 3.13, open the project folder, and double-click **start.cmd**. The first launch installs dependencies and prepares the SQLite database. Keep the terminal open while using the desk. The demo works offline after setup. [Open the local desk](http://127.0.0.1:8000)

| Local demo account | Username | Password |
|---|---|---|
| Student | student | student-demo |
| Second student | student2 | student2-demo |
| Staff reviewer | staff | staff-demo |

## Create an account

Select **Create an account** on the sign-in page to register as a student and enter the booking desk immediately. Use a username of 3–30 lowercase letters, digits, dots or underscores. New students start without equipment certifications. Staff can grant one under **Manage inventory and students → Student certification**. Staff can also use **Create an account for someone** to provision another staff reviewer or student.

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

The suite contains 29 tests, including an upgrade from a populated v1 database. GitHub Actions runs it on SQLite and PostgreSQL, including competing confirmations, lost responses, stale approvals, and training expiry. Local PostgreSQL tests require a disposable database with a name ending in `_test`, supplied through `TEST_DATABASE_URL`. [CI workflow](.github/workflows/tests.yml)


## Staff desk and loan lifecycle

Open **Manage inventory and students**. Create a training type, then a category with its policy and training type. Add physical units with independent asset tags, names, lab locations, and status. The booking form and assistant read the catalog from the database. CSV import accepts the same field names shown on the form and rolls back the entire import if a row fails. **Current records** lists the IDs to use. For example, after creating the category `projectors`, import these units:

```csv
id,name,category,lab,status
AV-01,Projector,projectors,Media lab,available
AV-02,Projector,projectors,Media lab,available
```

Staff approve or reject. The student who owns the request confirms. A rejection permits a new application for the same slot and keeps the old history. Staff check out during the booked window and record returns. Cancellation releases the reservation. An outstanding checkout blocks the next checkout even when its scheduled end has passed. Changing a unit to maintenance, damaged or retired lists affected bookings and prevents further confirmation and checkout.

## Production and recovery

Set `APP_ENV=production` and provide `LAB_STAFF_PASSWORD` (12–256 characters) through host secrets before the first start. Optionally set `LAB_STAFF_USER` (default `staff`). A fresh production installation creates only the first staff account. Existing databases containing a stored demo password must have that credential reset before production startup. For an existing database, an operator can run `python db.py USERNAME` in the configured environment to reset a password. The prompt hides the password, and the reset invalidates the user's sessions. The web server uses secure session cookies in production and checks browser origins on writes. Five failed attempts per username or thirty per peer address block further login attempts during the 15-minute window. Configure trusted proxy forwarding on the host for accurate peer addresses.

[render.yaml](render.yaml) describes a Render web service named **labaccess** and PostgreSQL 17. The generated HTTPS hostname is used for origin checks. Health and database readiness are available at `/healthz` and `/readyz`. In the Render dashboard choose New → Blueprint, connect this repository, and enter the initial staff password. Use the HTTPS URL assigned by Render. Mail secrets belong on the separate authorized worker. The hosted configuration uses offline interpretation and lexical retrieval. The Compose configuration supports the optional local Ollama and pgvector path.

**Email.** Set a student's email in the staff desk. Approval and rejection enqueue an event in the booking transaction. Run `python notifications.py` hourly on a scheduler that can reach both the database and Resend. Configure `SMTP_HOST=smtp.resend.com`, `SMTP_PORT=587`, `SMTP_USER=resend`, the API key in `SMTP_PASSWORD`, and a verified sender in `SMTP_FROM`. The script uses STARTTLS, queues reminders for checked-out equipment due within 24 hours or already overdue, and retries unsent events. A crash after SMTP accepts a message and before its delivery record commits can cause a repeated email. Free Render web services block outbound port 587. Run the mail job on an authorized SMTP-capable host. [Render networking limits](https://render.com/docs/free)

**Backups.** For local Compose, run `python backup.py BACKUP_DIRECTORY` from the project folder. To restore to a fresh disposable database, use `pg_restore --exit-on-error -d DATABASE archive.dump`. For a hosted database, the daily GitHub Actions workflow requires an external TLS connection string in the repository secret `BACKUP_DATABASE_URL` and a separate long random `BACKUP_ENCRYPTION_KEY`. Keep a recovery copy of that key. It stores an encrypted archive for seven days. Decrypt with `gpg --output archive.dump --decrypt labaccess.dump.gpg`, then use pg_restore. [Backup workflow](.github/workflows/backup.yml)

## Verification and pilot

The SQLite and PostgreSQL suites cover duplicate and adjacent bookings, retries after a lost response, stale approval, credential checks, unit-specific conflicts, application after rejection, CSV rollback, overdue checkout, and mail failure. A local Chromium run created a projector through the staff UI, drafted and approved a loan, and obtained a receipt. A separate PostgreSQL restore recovered that receipt in a fresh database.

For the classmate pilot, use synthetic accounts. Have one reviewer create a unit and two students request overlapping times. Record whether they can explain the approval, conflict and receipt without assistance. The Blueprint is prepared for dashboard deployment. Live mail delivery on the separate SMTP host, hosted restore, and classmate feedback still require verification.
