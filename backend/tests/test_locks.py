"""Advisory locks use the two-key form with a namespace per purpose, so the keys of
different features (segments, event ordering, checkpointer setup) can never collide."""

import uuid

from sqlalchemy import text

from app import locks
from app.db import sync_session


def test_namespaces_are_distinct_32_bit_integers():
    namespaces = [locks.TASK_SEGMENT, locks.TASK_EVENTS, locks.CHECKPOINTER_SETUP]

    assert len(set(namespaces)) == len(namespaces)
    assert all(isinstance(n, int) and -(2**31) <= n < 2**31 for n in namespaces)


def held_advisory_locks(session) -> set[tuple[int, int]]:
    """(namespace, key) of every two-key advisory lock held right now."""
    rows = session.execute(
        text(
            "SELECT classid::int, objid::bigint FROM pg_locks "
            "WHERE locktype = 'advisory' AND objsubid = 2 AND granted"
        )
    ).all()
    # objid is the key's bit pattern as an unsigned oid; turn it back into an int4.
    return {(ns, key - 2**32 if key >= 2**31 else key) for ns, key in rows}


def hashtext(session, value: str) -> int:
    return session.scalar(text("SELECT hashtext(:v)"), {"v": value})


def test_a_segment_holds_the_task_segment_namespace(db):
    from app.workflow.runner import task_lock

    task_id = uuid.uuid4()
    with task_lock(task_id) as acquired, sync_session() as observer:
        assert acquired
        held = held_advisory_locks(observer)
        assert (locks.TASK_SEGMENT, hashtext(observer, str(task_id))) in held


def test_emitting_an_event_takes_the_task_events_namespace(db, monkeypatch):
    from app import events

    seen: list = []
    task_id = uuid.uuid4()
    original = db.execute

    def spy(statement, *args, **kwargs):
        result = original(statement, *args, **kwargs)
        if "pg_advisory_xact_lock" in str(statement):
            with sync_session() as observer:
                seen.append(
                    (
                        held_advisory_locks(observer),
                        hashtext(observer, f"events:{task_id}"),
                    )
                )
        return result

    monkeypatch.setattr(db, "execute", spy)
    statement, params = events._task_lock(task_id)
    db.execute(statement, params)
    db.rollback()

    [(held, key)] = seen
    assert (locks.TASK_EVENTS, key) in held
