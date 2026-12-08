"""Interpret a draft in campus time and attach the effective policy evidence."""

import json
import math
import os
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from db import PG, now, one, run, stamp, transaction

CAMPUS = timezone(timedelta(hours=5, minutes=30))
HINT = "Try ‘camera tomorrow from 10:00 to 12:00’ or use YYYY-MM-DD. Times are India Standard Time."


class Draft(TypedDict, total=False):
    message: str
    equipment: str
    start: str
    end: str
    clarification: str
    evidence: dict


def embeddings(model, strings):
    """Get vectors for the given strings from the local Ollama server."""
    request = urllib.request.Request(
        os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        + "/api/embed",
        json.dumps({"model": model, "input": strings}).encode(),
        {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)["embeddings"]


def interpret(state):
    message = state["message"].strip().lower()
    with transaction() as c:
        units = (
            run(
                c,
                "SELECT id,name FROM equipment_units WHERE status='available' ORDER BY id",
            )
            .mappings()
            .all()
        )
    aliases = {row["id"].lower(): row["id"] for row in units}
    for row in units:
        name = row["name"].lower()
        if sum(other["name"].lower() == name for other in units) == 1:
            aliases.setdefault(name, row["id"])
    if not aliases:
        return {"clarification": "No equipment is currently available."}
    pattern = "|".join(
        re.escape(alias) for alias in sorted(aliases, key=len, reverse=True)
    )
    if os.getenv("LAB_MODEL"):
        body = {
            "model": os.environ["LAB_MODEL"],
            "stream": False,
            "format": {
                "type": "object",
                "properties": {
                    field: {"type": "string"}
                    for field in ("equipment", "date", "pickup", "return")
                },
                "required": ["equipment", "date", "pickup", "return"],
            },
            "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 128},
            "prompt": "Extract this booking as JSON. equipment must be an asset from "
            + ", ".join(aliases)
            + ". date must be YYYY-MM-DD. pickup and return must each be HH:MM in 24-hour time. Use an empty string for any unknown field. Today in India is "
            + str(now().astimezone(CAMPUS).date())
            + ". User: "
            + message,
        }
        req = urllib.request.Request(
            os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
            + "/api/generate",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as response:
                fields = json.loads(json.load(response)["response"])
                message = "{equipment} {date} from {pickup} to {return}".format_map(
                    fields
                ).lower()
        except (OSError, ValueError, KeyError, TypeError):
            return {
                "clarification": "Local model unavailable. Retry or enter dates in the form."
            }
    match = re.fullmatch(
        r"(?:.*?\b)?("
        + pattern
        + r")\s+(?:on )?(today|tomorrow|\d{4}-\d\d-\d\d)\s+(?:from\s+)?(\d{1,2}:\d\d)\s*(?:to|until|-)\s*(\d{1,2}:\d\d)[.!?]?",
        message if isinstance(message, str) else "",
        re.I,
    )
    if not match:
        return {"clarification": HINT}
    unit, day, start, end = match.groups()
    try:
        today = now().astimezone(CAMPUS).date()
        date = (
            today
            if day == "today"
            else today + timedelta(days=1)
            if day == "tomorrow"
            else datetime.fromisoformat(day).date()
        )

        def at(clock):
            return stamp(
                datetime.combine(date, datetime.strptime(clock, "%H:%M").time(), CAMPUS)
            )

        return {"equipment": aliases[unit.lower()], "start": at(start), "end": at(end)}
    except ValueError:
        return {"clarification": HINT}


def applicable(c, start, equipment="camera"):
    return one(
        c,
        "SELECT * FROM policies WHERE equipment=(SELECT category FROM equipment_units WHERE id=:eq) AND effective<=:s ORDER BY effective DESC,version DESC LIMIT 1",
        s=start,
        eq=equipment,
    )


def evidence(state):
    if "start" not in state:
        return {}
    with transaction() as c:
        result = search(c, state["equipment"], state["start"], state["equipment"])
        return (
            {"evidence": result["passages"][0]}
            if result["passages"]
            else {"clarification": result["clarification"]}
        )


graph = StateGraph(Draft)
graph.add_sequence([interpret, evidence])
graph.add_edge(START, "interpret")
graph.add_edge("evidence", END)
assistant = graph.compile()


def search(c, question, start, equipment="camera"):
    p = applicable(c, start, equipment)
    if not p:
        return {
            "passages": [],
            "clarification": "No effective policy covers that time.",
        }
    terms = set(re.findall(r"[a-z]+", question.lower())) - set(
        "a an the and do does is are can how i for of on to in does it my what where which".split()
    )
    synonyms = {
        "permission": "approval",
        "approve": "approval",
        "certification": "training",
        "duration": "hours",
        "long": "hours",
        "borrow": "loans",
        "camera": "camera",
    }
    terms.update(synonyms[t] for t in list(terms) if t in synonyms)
    # Restrict by version first so superseded policies can never supply evidence.
    if PG:
        matches = (
            one(
                c,
                "SELECT version FROM policies WHERE version=:v AND to_tsvector('english',citation) @@ to_tsquery('english',:q)",
                v=p["version"],
                q=" | ".join(sorted(terms)),
            )
            if terms
            else None
        )
    else:
        matches = terms.intersection(re.findall(r"[a-z]+", p["citation"].lower()))
    return (
        {"passages": [dict(p)]}
        if matches
        else {
            "passages": [],
            "clarification": "The applicable policy contains no matching evidence.",
        }
    )


def policy_answer(c, question, start, equipment="camera"):
    """Answer against passages from the published policy effective at pickup."""
    policy = applicable(c, start, equipment)
    if not policy:
        return {"answer": "No published policy covers that pickup.", "citations": []}
    clauses = [s.strip() + "." for s in policy["citation"].split(".") if s.strip()]
    aliases = {
        "long": "hours",
        "duration": "hours",
        "certification": "training",
        "permission": "approval",
        "approve": "approval",
        "trained": "training",
    }
    stop = set(
        "a an the and do does is are can how i for of on to in it my what where which camera kit need borrow loan".split()
    )

    def terms(value):
        return {
            aliases.get(t, t)
            for t in re.findall("[a-z]+", value.lower())
            if t not in stop
        }

    scores = [float(len(terms(question) & terms(clause))) for clause in clauses]
    method = "lexical"
    model = os.environ.get("LAB_EMBED_MODEL")
    if model:
        try:
            query, *vectors = embeddings(model, [question, *clauses])
            use_pgvector = PG and one(
                c, "SELECT 1 FROM pg_extension WHERE extname='vector'"
            )
            for index, vector in enumerate(vectors):
                if use_pgvector:
                    similarity = one(
                        c,
                        "SELECT 1-(CAST(:a AS vector) <=> CAST(:b AS vector)) AS score",
                        a=json.dumps(query),
                        b=json.dumps(vector),
                    )["score"]
                else:
                    similarity = sum(
                        a * b for a, b in zip(query, vector, strict=True)
                    ) / (math.hypot(*query) * math.hypot(*vector))
                if similarity >= 0.45:
                    scores[index] += similarity
            method = "hybrid-pgvector" if use_pgvector else "hybrid-cosine"
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            method = "lexical (embedding service unavailable)"
    if not scores or max(scores) <= 0:
        return {
            "answer": "The published policy does not answer this question.",
            "citations": [],
            "method": method,
        }
    best = scores.index(max(scores))
    return {
        "answer": clauses[best],
        "citations": [
            {
                "version": policy["version"],
                "section": best + 1,
                "text": clauses[best],
                "effective": policy["effective"],
            }
        ],
        "method": method,
    }
