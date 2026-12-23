"""Keep NAS reads off the UI thread and discard late results.

A reply is applied only when it belongs to the newest load (its load number)
and to the case that load asked for. Changing the case cancels at once.
The case is the patient and accession; a later change of the exam date alone
does not cancel a load.
"""
from threading import Thread
from PySide6.QtCore import QObject, Signal, Qt
from bridge import prior_comparison
from bridge import prior_sync as sync


class ComparisonLoader(QObject):
    finished = Signal(int, str, object)

    def __init__(self, parent, apply, lookup=None):
        super().__init__(parent)
        self.apply = apply
        self.lookup = lookup or prior_comparison.lookup
        self.generation = 0
        self.expected = ""
        self.exam = ""  # the exam day the current load asked for
        self.finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def cancel(self):
        self.generation += 1
        self.expected = ""
        self.exam = ""

    def load(self, pid, acc, exam, image="", screen=False):
        """`acc` is this order's; `image` only when the RIS row gave its PACS form. `screen` when
        RIS shows `acc` itself, so that it cannot be another order's PACS form as well."""
        self.cancel()
        generation = self.generation
        try:
            case = sync.Case.identify(pid, acc, exam)
            self.expected = expected = case.key
            self.exam = case.exam
        except ValueError:
            self.expected = expected = ""

        def read():
            result = self.lookup(pid, acc, exam, *([image] if image else []), **({"screen": True} if screen else {}))
            try:
                self.finished.emit(generation, expected, result)
            except RuntimeError:  # Window closed while the share was offline.
                pass

        Thread(target=read, daemon=True).start()

    def _deliver(self, generation, expected, result):
        if generation != self.generation or expected != self.expected:
            return
        if (getattr(result, "asked_key", "") or getattr(result, "case_key", "")) not in ("", expected):
            return  # a reply for another examination
        self.apply(result)
