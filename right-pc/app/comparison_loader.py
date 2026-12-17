"""Keep NAS reads off the UI thread and discard late results."""
from threading import Thread
from PySide6.QtCore import QObject, Signal, Qt
from bridge.prior_comparison import lookup


class ComparisonLoader(QObject):
    finished = Signal(int, object)

    def __init__(self, parent, apply):
        super().__init__(parent)
        self.apply = apply
        self.generation = 0
        self.finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def cancel(self):
        self.generation += 1

    def load(self, pid, acc, exam):
        self.cancel()
        generation = self.generation

        def read():
            result = lookup(pid, acc, exam)
            try:
                self.finished.emit(generation, result)
            except RuntimeError:  # Window closed while the share was offline.
                pass

        Thread(target=read, daemon=True).start()

    def _deliver(self, generation, result):
        if generation == self.generation:
            self.apply(result)
