"""Record physician progress for the assistant's view, off the UI thread.

Only on a PC set to the physician role, and only for cases with a published
draft. Progress never moves backwards: once sent or completed, reopening does
not write "reading" again. Failures are silent; the board shows what is stored.
"""
from __future__ import annotations

import threading

from bridge import handoff_role
from bridge import handoff_store as store
from bridge import prior_sync as sync

ORDER = {"reading": 0, "sent": 1, "done_ris": 2, "done_manual": 2}


def record(case: sync.Case, draft_revision: int, state: str, folder=None) -> store.Progress | None:
    if handoff_role.role() != "doctor":
        return None
    folder = folder or sync.configured_folder()
    if not folder:
        return None
    known = store.listing(folder)
    current = store.latest(folder, "read", case, known)
    if current is not None and (ORDER[current.state] > ORDER[state] or
                                (current.state == state and current.draft_revision == draft_revision)):
        return current
    return store.add_progress(folder, case, draft_revision, state, base=known.revision("read", case.key))


class Recorder:
    def __init__(self, run=None):
        self.run = run or (lambda job: threading.Thread(target=job, daemon=True).start())
        self.done: set[tuple[str, int, str]] = set()

    def mark(self, case_key: str, exam: str, draft_revision: int, state: str) -> None:
        try:
            case = sync.Case(case_key, exam)
        except ValueError:
            return
        token = (case.key, draft_revision, state)
        if token in self.done:
            return
        self.done.add(token)

        def job():
            try:
                record(case, draft_revision, state)
            except (OSError, ValueError):
                self.done.discard(token)

        self.run(job)
