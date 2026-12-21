"""The CRM boundary: the adapter interface, its one error type, the budget token, and an in-memory fake."""

import copy
import os
import pkgutil
import re
import threading
import time
from dataclasses import dataclass
from typing import Literal, Protocol, get_args

# The design's closed set of error classes. Rule: if the bytes may have left, it is `unknown`.
ErrorClass = Literal["retryable", "permanent", "auth", "stale", "unknown"]


class CrmError(Exception):
    def __init__(self, error_class: ErrorClass, status: int | None = None, retry_after: float | None = None,
                 detail: str = ""):
        if error_class not in get_args(ErrorClass):
            raise ValueError(f"not an error class: {error_class!r}")
        super().__init__(f"{error_class} (status {status})" + (f": {detail}" if detail else ""))
        self.error_class = error_class
        self.status = status
        self.retry_after = retry_after

    def read_class(self) -> ErrorClass:
        """The class of this error on a read. A read changes nothing, so a timeout or a 5xx is safe to
        retry; "every 5xx is unknown" is a rule for writes (S4)."""
        if self.error_class == "unknown" or (self.status or 0) >= 500:
            return "retryable"
        return self.error_class


@dataclass
class CrmRecord:
    record_id: str
    version: int  # FakeCrm: a counter, +1 per write. HubSpot: updatedAt in epoch ms. Compare for equality only.
    fields: dict
    history: dict | None = None  # field -> [(epoch ms, value, source, source id)], from an adapter that reads history
    raw: dict | None = None  # field -> its value exactly as the CRM holds it, from an adapter that converts (HubSpot)

    def stored(self, field: str):
        """The value an undo puts back: exactly as the CRM held it (HubSpot's closedate keeps its time of day), not
        Airlock's form of it."""
        return self.fields.get(field) if self.raw is None else self.raw.get(field)

    def holds(self, field: str, value) -> bool:
        """Whether `field` holds `value`, given in Airlock's form (an agent's date) or as the CRM holds it (an undo's)."""
        return value in (self.fields.get(field), self.stored(field))

    def version_for(self, fields) -> int:
        """The version an update of `fields` depends on: what step 5, step 8, the reconciler and undo compare. With
        property history (HubSpot), the newest entry among those fields, so a change to anything else on the record
        (a note, another field) leaves it alone (ADR 0002). Without (FakeCrm, a write's answer), `version`."""
        if self.history is None:
            return self.version
        return max((entry[0] for field in fields for entry in self.history.get(field, [])), default=0)


class NoReservation(RuntimeError):
    """A call the reservation has no unit left for: it is not made (F12)."""


@dataclass
class Reservation:
    """Budget for `units` CRM calls, from budget.reserve(). Every adapter call spends one (F12); budget.release()
    gives back the rest and counts what was spent."""

    units: int  # calls left
    id: int | None = None  # its budget_reservations row (None for one a test makes by hand)
    spent: int = 0

    def spend(self) -> None:
        if self.units < 1:
            raise NoReservation("no reservation, no call")
        self.units -= 1
        self.spent += 1


class CrmAdapter(Protocol):
    name: str  # the value of actions.crm this adapter serves
    timeout: float  # hard limit on one call, enforced by the adapter's transport; the worker relies on it
    settle_delay: float  # how long after `timeout` a request may still land (F2); measured per CRM

    def read(self, record: str, reservation: Reservation) -> CrmRecord: ...

    def write(self, record: str, change: dict, expected_version: int | None,
              reservation: Reservation) -> CrmRecord: ...

    def find_marker(self, record: str, key: str, reservation: Reservation) -> dict | None: ...

    def changed_by_others(self, record: str, change: dict, since: int, ours: CrmRecord,
                          reservation: Reservation) -> bool:
        """Did a write other than ours change a field in `change` after version `since`, up to `ours.version`?
        (F5, T1; ADR 0002.) `ours` is our write's answer (the worker) or a read-back (the reconciler). After a read
        it makes no call; after a write it may make CHECK_CALLS[name] calls."""
        ...


# How many CRM calls changed_by_others() makes after a write, by adapter name. The worker reserves them for an update
# and its lease covers them. FakeCrm answers from the versions; HubSpot reads the property history (ADR 0002).
CHECK_CALLS = {"fake": 0, "hubspot": 1}

# The record ids each adapter accepts, by adapter name: POST /actions refuses any other (422 invalid_record_id) and the
# adapter sends nothing for one. HubSpot object ids are positive integers without leading zeros, so no two strings name
# one deal (F4) and none can reach another path. FakeCrm takes any id.
RECORD_IDS = {"hubspot": re.compile(r"[1-9][0-9]*")}


# The adapter for each (tenant_id, actions.crm): every tenant has its own CRM account, so two tenants
# with the same record id are two different records. register_adapters() fills it at startup (tests and
# the demo script fill it themselves).
ADAPTERS: dict[tuple[str, str], CrmAdapter] = {}


def register_adapters() -> None:
    """Fill ADAPTERS when a process starts. The API (its approval queue reads each diff's before values),
    the worker and the reconciler all call this, so every process serves the same tenants (T3).

    AIRLOCK_ADAPTERS names a function, "module:function", that returns {(tenant_id, crm): adapter}.
    Unset, nothing is added.
    """
    spec = os.environ.get("AIRLOCK_ADAPTERS")
    if spec:
        ADAPTERS.update(pkgutil.resolve_name(spec)())


class FakeCrm:
    """In-memory CRM. Every record has a version that goes up by one on each applied write or edit.

    Fault switches are plain attributes (see docs/INTERFACES.md). `delay`, `fail_before_apply`,
    `drop_answer`, `rate_limited` and `unauthorized` stay set until changed; the others fire once.
    """

    name = "fake"

    def __init__(self, records: dict[str, dict] | None = None, *, timeout: float = 2.0,
                 settle_delay: float = 30.0, conditional_writes: bool = False):
        self._records = {rid: CrmRecord(rid, 1, dict(fields)) for rid, fields in (records or {}).items()}
        self._notes: dict[str, dict] = {}  # marker -> note
        self._late: list[tuple[str, dict, int | None]] = []  # writes that will land after the caller gave up
        self._lock = threading.Lock()  # workers call the fake from several threads at once
        self.timeout = timeout  # the adapter's hard client timeout, like an HTTP client's
        self.settle_delay = settle_delay
        self.conditional_writes = conditional_writes  # off: like a CRM with no "write only if version is X"
        self.calls: list[tuple[str, str]] = []  # every API call received: (method, record or key)
        self.applied: list[tuple[str, dict, int]] = []  # every write that changed state: (record, change, new version)

        # Fault switches.
        self.delay = 0.0
        self.fail_before_apply: ErrorClass | None = None
        self.drop_answer = False
        self.rate_limited = False
        self.unauthorized = False
        self.person_edits_on_next_write: dict | None = None  # one-shot
        self.apply_after_timeout = False  # one-shot: we time out; the write lands at land_late_writes()
        self.error_after_apply: int | None = None  # one-shot: apply, then answer with this status (e.g. 502)

    # --- CrmAdapter ---

    def read(self, record: str, reservation: Reservation | None = None) -> CrmRecord:
        if reservation is None:
            # A test looking at the CRM directly, as a person would in its UI. Not an API call.
            with self._lock:
                return copy.deepcopy(self._get(record))
        self._arrive("read", record, reservation)
        if self._wait():
            raise CrmError("retryable")  # a read that timed out changed nothing
        with self._lock:
            return copy.deepcopy(self._get(record))

    def write(self, record: str, change: dict, expected_version: int | None,
              reservation: Reservation) -> CrmRecord:
        self._arrive("write", record, reservation)
        if self.fail_before_apply:
            raise CrmError(self.fail_before_apply)
        if self.apply_after_timeout:
            self.apply_after_timeout = False
            self._late.append((record, copy.deepcopy(change), expected_version))
            raise CrmError("unknown")  # our client gave up; the CRM still has the request
        timed_out = self._wait()
        with self._lock:
            if self.person_edits_on_next_write is not None:
                edit, self.person_edits_on_next_write = self.person_edits_on_next_write, None
                self._edit(self._get(record), edit)
            answer = self._apply(record, change, expected_version)
        if self.error_after_apply:
            status, self.error_after_apply = self.error_after_apply, None
            raise CrmError("unknown", status=status)  # e.g. a gateway's 502 after the CRM applied it (F3)
        if timed_out or self.drop_answer:
            raise CrmError("unknown")  # the CRM applied it; we never heard back
        return answer

    def find_marker(self, record: str, key: str, reservation: Reservation) -> dict | None:
        self._arrive("find_marker", key, reservation)
        if self._wait():
            raise CrmError("retryable")
        with self._lock:
            note = self._notes.get(key)
            return copy.deepcopy(note) if note and note["record_id"] == record else None

    def changed_by_others(self, record: str, change: dict, since: int, ours: CrmRecord,
                          reservation: Reservation) -> bool:
        """The version is a counter, so our write alone moves it by exactly one. Record-level, and no call."""
        return ours.version != since + 1

    # --- Test helpers ---

    def person_edits(self, record: str, change: dict) -> None:
        """A person edits the record in the CRM's UI, right now."""
        with self._lock:
            self._edit(self._get(record), change)

    def delete(self, record: str) -> None:
        """A person deletes the record, right now. Every later call on it gets a 404."""
        with self._lock:
            del self._records[record]

    def land_late_writes(self) -> None:
        """The writes our client gave up on (apply_after_timeout) reach the CRM now."""
        late, self._late = self._late, []
        for record, change, expected_version in late:
            with self._lock:
                try:
                    self._apply(record, change, expected_version)
                except CrmError:
                    pass  # refused (deleted, or a conditional write on a moved version); nobody is listening

    # --- Internals ---

    def _arrive(self, method: str, key: str, reservation: Reservation) -> None:
        reservation.spend()  # no reservation, no call
        with self._lock:
            self.calls.append((method, key))
        if self.unauthorized:
            raise CrmError("auth", status=401)
        if self.rate_limited:
            raise CrmError("retryable", status=429, retry_after=1.0)

    def _wait(self) -> bool:
        """Sleep for the configured delay, capped at the timeout. True if the call timed out."""
        if self.delay:
            time.sleep(min(self.delay, self.timeout))
        return self.delay > self.timeout

    def _apply(self, record: str, change: dict, expected_version: int | None) -> CrmRecord:
        """Apply one write. Call with the lock held."""
        current = self._get(record)
        if self.conditional_writes and expected_version is not None and current.version != expected_version:
            raise CrmError("stale", status=412)
        if "note" in change:
            self._notes[change["note"]["marker"]] = {"record_id": record, **change["note"]}
        else:
            self._edit(current, change)
        self.applied.append((record, copy.deepcopy(change), current.version))
        return copy.deepcopy(current)

    def _get(self, record: str) -> CrmRecord:
        if record not in self._records:
            raise CrmError("permanent", status=404)
        return self._records[record]

    @staticmethod
    def _edit(current: CrmRecord, change: dict) -> None:
        current.fields.update(change)
        current.version += 1
