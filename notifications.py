"""Schedule hourly. Queue one return reminder and retry outstanding email."""

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from datetime import timedelta
from db import PG, now, run, stamp, transaction


def deliver(row):
    message = EmailMessage()
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = row["recipient"]
    message["Subject"] = row["subject"]
    message.set_content(row["body"])
    with smtplib.SMTP(
        os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587")), timeout=15
    ) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(message)


def process():
    with transaction(True) as c:
        for row in run(
            c,
            "SELECT r.*,u.email FROM requests r JOIN users u ON u.id=r.owner WHERE r.status='checked_out' AND r.ends<=:due AND u.email IS NOT NULL",
            due=stamp(now() + timedelta(hours=24)),
        ).mappings():
            run(
                c,
                "INSERT INTO mail_queue VALUES (:id,:to,'LabAccess return reminder',:body,NULL) ON CONFLICT DO NOTHING",
                id=row["id"] + ":reminder",
                to=row["email"],
                body=f"Return {row['equipment']} by {row['ends']}. Request {row['id']}.",
            )
        ids = (
            run(c, "SELECT id FROM mail_queue WHERE sent IS NULL ORDER BY id")
            .scalars()
            .all()
        )
    errors = 0
    for key in ids:
        try:
            with transaction(True) as c:
                row = (
                    run(
                        c,
                        "SELECT * FROM mail_queue WHERE id=:id AND sent IS NULL"
                        + (" FOR UPDATE SKIP LOCKED" if PG else ""),
                        id=key,
                    )
                    .mappings()
                    .first()
                )
                if row:
                    deliver(row)
                    run(
                        c,
                        "UPDATE mail_queue SET sent=:t WHERE id=:id",
                        t=stamp(now()),
                        id=key,
                    )
        except (OSError, smtplib.SMTPException, KeyError):
            logging.exception("Mail delivery failed for event %s", key)
            errors += 1
    return errors


if __name__ == "__main__":
    raise SystemExit(int(bool(process())))
