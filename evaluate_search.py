"""Optional retrieval experiment. Uses local Ollama embeddings and PostgreSQL pgvector."""

import os
import argparse
import json
import time
from statistics import quantiles
from urllib.request import Request, urlopen

from sqlalchemy import create_engine, text

# Synthetic evaluation corpus. It is independent of published booking rules.
PASSAGES = {
    "training": "Camera safety training must remain valid until the end of the loan.",
    "approval": "A staff member must approve camera requests under the current policy.",
    "duration": "A camera kit may be borrowed for a maximum of eight hours.",
    "availability": "Only a confirmed reservation holds the equipment.",
    "receipt": "Repeated confirmation returns the original booking receipt.",
    "handover": "Two loans can meet at the same return and pickup time.",
    "effective": "The requested pickup selects the effective published policy version.",
    "scope": "An approval applies only to its original request and time interval.",
}
QUESTIONS = [
    (
        "My certification expires halfway through filming. Can I keep the kit?",
        "training",
    ),
    ("Whose permission do I need before collection?", "approval"),
    ("How long can I borrow the camera?", "duration"),
    ("Does waiting for a reviewer reserve my camera?", "availability"),
    ("I lost the response. What reference will I get if I try again?", "receipt"),
    ("Can I collect the unit the moment another student gives it back?", "handover"),
    ("Which rules apply when I schedule a loan for next week?", "effective"),
    ("Can I reuse a sign-off if I change my dates?", "scope"),
]


def embeddings(model, strings):
    body = json.dumps({"model": model, "input": strings}).encode()
    request = Request(
        os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        + "/api/embed",
        body,
        {"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=120) as res:
        return json.load(res)["embeddings"]


def main():

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        help="Installed Ollama embedding-capable model tag. Enables the hybrid comparison.",
    )
    args = parser.parse_args()
    db = create_engine(os.environ["DATABASE_URL"])
    if db.dialect.name != "postgresql":
        parser.error("Set DATABASE_URL to PostgreSQL.")
    with db.begin() as c:
        c.execute(
            text(
                "CREATE TEMP TABLE evidence_eval(id text PRIMARY KEY, passage text) ON COMMIT DROP"
            )
        )
        for key, passage in PASSAGES.items():
            c.execute(
                text("INSERT INTO evidence_eval VALUES (:id,:p)"),
                {"id": key, "p": passage},
            )
        vectors = []
        if args.model:
            has_vector = bool(
                c.execute(
                    text("SELECT 1 FROM pg_extension WHERE extname='vector'")
                ).scalar()
            )
            column_type = "vector" if has_vector else "double precision[]"
            c.execute(
                text(f"ALTER TABLE evidence_eval ADD COLUMN embedding {column_type}")
            )
            vectors = embeddings(
                args.model, list(PASSAGES.values()) + [q for q, _ in QUESTIONS]
            )
            for key, vector in zip(PASSAGES, vectors):
                c.execute(
                    text(
                        f"UPDATE evidence_eval SET embedding=CAST(:v AS {column_type}) WHERE id=:id"
                    ),
                    {"v": json.dumps(vector) if has_vector else vector, "id": key},
                )
        # OR matching makes partial phrase matches count in the lexical baseline.
        lexical = "ts_rank_cd(to_tsvector('english',passage),to_tsquery('english',:q))"
        import re

        for method in ["lexical", "hybrid"] if vectors else ["lexical"]:
            hits = 0
            timings = []
            for i, (question, label) in enumerate(QUESTIONS):
                params = {"q": " | ".join(re.findall(r"[a-z]+", question.lower()))}
                score = lexical
                if method == "hybrid":
                    vector = vectors[len(PASSAGES) + i]
                    params["v"] = json.dumps(vector) if has_vector else vector
                    semantic = (
                        "1 - (embedding <=> CAST(:v AS vector))"
                        if has_vector
                        else "(SELECT sum(a*b)/nullif(sqrt(sum(a*a)*sum(b*b)),0) FROM unnest(embedding,CAST(:v AS double precision[])) AS dims(a,b))"
                    )
                    score = f"({lexical}) + ({semantic})"
                start = time.perf_counter()
                rows = list(
                    c.execute(
                        text(
                            f"SELECT id FROM (SELECT id,{score} score FROM evidence_eval) x WHERE score>0 ORDER BY score DESC,id LIMIT 5"
                        ),
                        params,
                    ).scalars()
                )
                timings.append((time.perf_counter() - start) * 1000)
                hits += label in rows
            print(
                f"{method}: Recall@5 {hits}/{len(QUESTIONS)}. Database search P95 {quantiles(timings, n=20, method='inclusive')[18]:.2f} ms."
            )
    db.dispose()


if __name__ == "__main__":
    main()
