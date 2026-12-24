"""Which order is open in RIS, is it mammography, and has it just changed?

Everything here is pure: rows come in as the bridge's read_worklist_row reply, time as a number.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

from app.config import BLANK_HOSPITAL_EXAM_CODES
from bridge.mammo_ris_inject import normalize_ris_date, same_accession
from workstation.search_packet import valid_identifier, valid_study_date

# ---------------------------------------------------------------- classification
# Names are compared in lower case and half width. An order may list several items.

_ITEM_SEPARATORS = re.compile(r"[、,;\n]+")
# Names the examination itself
_MAMMOGRAPHY = re.compile(r"乳房攝影|乳攝|乳房斷層|乳房x光|mammo|tomosynthesis")
# Screening programmes: mammography unless the item names another examination
_SCREENING = re.compile(r"乳癌防治|乳癌篩檢|乳房篩檢|乳篩|高風險|巡迴")
# Done with mammography equipment, but there is no screening or diagnostic study to open
_PROCEDURE = re.compile(
    r"切片|穿刺|定位|導引|引導|抽吸|標本|乳管攝影|biops|aspirat|locali[sz]|wire|guid|specimen|"
    r"ductogra|galactogra|(?<![a-z])(?:fna|vab)(?![a-z])"
)
_CROSS_SECTIONAL = re.compile(r"磁振|核磁|電腦斷層|(?<![a-z])(?:mri?|ct|ldct)(?![a-z])")
_OTHER_EXAM = re.compile(r"超音波|ultraso|sono|echo|肺|胸|骨密|bmd|大腸|子宮|口腔|胃|肝|心電")
# Only codes confirmed by the hospital. They decide when the name is missing or says nothing known
_MAMMOGRAPHY_CODES = frozenset(BLANK_HOSPITAL_EXAM_CODES)


def is_mammography_order(order_name: str, exam_code: str = "") -> bool:
    """True when the order has a mammography study to open. Unknown names are not mammography."""
    text = unicodedata.normalize("NFKC", str(order_name or "")).casefold()
    items = [item for item in _ITEM_SEPARATORS.split(text) if item.strip()]
    named_otherwise = False
    for item in items:
        if _PROCEDURE.search(item) or _CROSS_SECTIONAL.search(item):
            named_otherwise = True
        elif _MAMMOGRAPHY.search(item):
            return True
        elif _OTHER_EXAM.search(item):
            named_otherwise = True
        elif _SCREENING.search(item):
            return True
    return not named_otherwise and str(exam_code or "").strip().upper() in _MAMMOGRAPHY_CODES


# ---------------------------------------------------------------- one reading


@dataclass(frozen=True)
class RisOrder:
    """The open order as read once. Two readings are the same only if every field is."""

    patient_id: str
    accession: str  # the PACS image accession
    study_date: str
    order_name: str
    exam_code: str
    session: str  # bridge token: a restarted RIS is a different session
    # The order's own accession on the report screen; `accession` may be its PACS form
    screen_accession: str = field(default="", compare=False)

    @property
    def key(self) -> tuple[str, str]:
        return self.patient_id, self.accession

    @property
    def is_mammography(self) -> bool:
        return is_mammography_order(self.order_name, self.exam_code)


def confirm_row(row: Mapping[str, Any], session: str = "") -> RisOrder | None:
    """The order, or None while the selected worklist row and the opened report disagree.

    While RIS loads the next order, one of the two still shows the previous patient. The chart
    number must match exactly, not only after dropping leading zeros.
    """

    def text(name: str) -> str:
        value = row.get(name)
        return value.strip() if isinstance(value, str) else ""

    if not all(row.get(flag) is True for flag in ("ok", "rowFound", "rowMatchesVisible")):
        return None
    patient, accession = text("patientId"), text("accessionNo")
    visible_accession = text("visibleAccessionNo")
    study_date = normalize_ris_date(text("examDate"))
    if not (
        valid_identifier(patient)
        and patient == text("visiblePatientId")
        and valid_identifier(accession)
        and valid_identifier(visible_accession)
        and same_accession(accession, visible_accession)
        and valid_study_date(study_date)
    ):
        return None
    return RisOrder(patient, accession, study_date, text("orderName"), text("examCode"), session,
                    visible_accession)


def nothing_open(row: Mapping[str, Any]) -> bool:
    """RIS answered and shows no order: neither a worklist row nor numbers on a report."""
    return (
        row.get("ok") is True
        and row.get("rowFound") is False
        and not row.get("reflectError")
        and not any(str(row.get(name) or "").strip() for name in ("visiblePatientId", "visibleAccessionNo"))
    )


# ---------------------------------------------------------------- changes


class OrderWatcher:
    """Turns repeated readings into "this mammography order was just opened", once per opening.

    A new order counts after identical readings over `settle_s`. The order name comes from a
    separate table that RIS may fill later than the row, so when the row's exam code changed but
    the name is still the previous order's, the readings must stay the same for `stale_name_s`.
    Any other reading in between starts the confirmation again, also for the order that is current.
    That RIS shows no order at all is confirmed in the same way; `current` is None from then on.
    """

    def __init__(self, settle_s: float = 0.25, stale_name_s: float = 1.0) -> None:
        self._settle_s = settle_s
        self._stale_name_s = stale_name_s
        self._candidate: RisOrder | None = None
        self._since = 0.0
        self._confirmed = False  # the candidate has been read the same for long enough
        self._empty_since: float | None = None  # RIS has certainly shown no order since then
        self._empty = False  # and that has been so for long enough
        self._previous: RisOrder | None = None  # the last confirmed one, also after RIS closed it
        self._first_reading = True
        self._undecided = False  # the open order has neither been sent nor ruled out
        self._on_screen_at_start: tuple[str, str] | None = None
        self._last_sent: tuple[str, str] | None = None
        self.current: RisOrder | None = None

    @property
    def settling(self) -> bool:
        """A reading is being confirmed; read again soon."""
        if self._candidate is not None:
            return not self._confirmed
        return self._empty_since is not None and self.current is not None

    @property
    def showing(self) -> RisOrder | None:
        """The order RIS shows now, confirmed since the last reading that said anything else."""
        return self.current if self._confirmed else None

    @property
    def nothing_open(self) -> bool:
        """RIS shows no order now, confirmed in the same way. Neither this nor `showing`: nobody can tell."""
        return self._empty

    def observe(
        self, order: RisOrder | None, asked: float, answered: float | None = None, *, known: bool = True
    ) -> RisOrder | None:
        """Take one reading, asked for and answered at these times. Returns the order to open.

        None is a reading without an order. With known=False nobody can tell (RIS did not answer or
        is changing orders), so the next order may have been open all along. Two readings count as
        far apart as the answer to the first and the question for the second, however slow RIS is.
        """
        answered = asked if answered is None else answered
        if order is None:
            self._candidate, self._confirmed = None, False
            if not known:
                self._empty_since, self._empty = None, False
                return None
            self._first_reading = False
            if self._empty_since is None:
                self._empty_since = answered
            elif asked - self._empty_since >= self._settle_s:
                self.current = self._on_screen_at_start = None  # whatever opens next was opened just then
                self._empty = True
            return None
        self._empty_since, self._empty = None, False
        if self._first_reading:
            # Already open before anyone asked for automatic retrieval
            self._on_screen_at_start = order.key
            self._first_reading = False
        if order != self._candidate:
            self._candidate, self._since, self._confirmed = order, answered, False
            return None
        if asked - self._since < self._needed(order):
            return None

        if self.current is None or self.current.key != order.key:
            self._undecided = order.key != self._on_screen_at_start
            self._on_screen_at_start = None
        self.current = self._previous = order
        self._confirmed = True
        # Not mammography stays undecided: RIS may still complete the order name
        if not self._undecided or not order.is_mammography:
            return None
        self._undecided = False
        # The workstation still shows the last order sent, also after a look at a non-mammography one
        if order.key == self._last_sent:
            return None
        self._last_sent = order.key
        return order

    def _needed(self, order: RisOrder) -> float:
        previous = self._previous
        if (
            previous is not None
            and previous.key != order.key
            and previous.order_name == order.order_name
            and (previous.exam_code != order.exam_code or not order.exam_code)
        ):
            return self._stale_name_s
        return self._settle_s

    def send_again(self) -> None:
        """Send the open order at its next reading even though it was sent or skipped before."""
        self._on_screen_at_start = None
        self._last_sent = None
        self._undecided = True

    def not_delivered(self) -> None:
        """The last order returned never reached the workstation: send it if it is opened again."""
        self._last_sent = None
