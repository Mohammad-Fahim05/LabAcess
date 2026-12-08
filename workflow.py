"""A small LangGraph approval interrupt, persisted atomically with each decision."""

import sqlite3
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from db import one, run


class Review(TypedDict, total=False):
    version: int
    decision: str


def await_staff(state):
    return {"decision": interrupt({"policy_version": state["version"]})}


review = StateGraph(Review)
review.add_node("staff_review", await_staff)
review.add_edge(START, "staff_review")
review.add_edge("staff_review", END)


def checkpoint_review(c, rid, version, vote=None):
    # Each immutable request needs only one small graph. Keeping its checkpoint
    # in the booking transaction avoids a second durable store or a dual write.
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        row = one(c, "SELECT snapshot FROM review_checkpoints WHERE req=:id", id=rid)
        if row and vote is not None:
            conn.deserialize(bytes(row["snapshot"]))
        saver = SqliteSaver(conn)
        graph = review.compile(checkpointer=saver)
        config = {"configurable": {"thread_id": rid}}
        state = graph.get_state(config)
        if not state.next or state.values.get("version") != version:
            graph.invoke({"version": version}, config)
        if vote is not None:
            graph.invoke(Command(resume=vote), config)
        run(
            c,
            """INSERT INTO review_checkpoints VALUES (:id,:snapshot)
            ON CONFLICT(req) DO UPDATE SET snapshot=excluded.snapshot""",
            id=rid,
            snapshot=conn.serialize(),
        )
    finally:
        conn.close()
