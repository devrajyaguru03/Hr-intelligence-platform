"""Independent, content-free lease renewal during bounded external operations."""

from threading import Event, Thread
from types import TracebackType

from .ports import JobStore
from ..domain.errors import LeaseLost, ProviderUnavailable
from ..domain.indexing import Lease


class LeaseHeartbeat:
    """Renew authority independently; expose renewal failure to the processing thread."""

    def __init__(self, jobs: JobStore, lease: Lease, *, interval: float = 20.0) -> None:
        """Inject the lease/store; raise ValueError unless the interval is within 20 seconds."""
        if type(interval) not in (int, float) or not 0 < interval <= 20:
            raise ValueError('Heartbeat interval must be within 20 seconds')
        self._jobs, self._lease, self._interval = jobs, lease, interval
        self._stop = Event()
        self._failed = Event()
        self._error: type[LeaseLost] | type[ProviderUnavailable] = ProviderUnavailable
        self._thread = Thread(target=self._renew, name='ingestion-lease-heartbeat')

    def __enter__(self) -> 'LeaseHeartbeat':
        """Confirm authority before starting the background renewal thread."""
        self._jobs.renew(self._lease)
        self._thread.start()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        """Stop and join the bounded renewer, including after graph failures."""
        self._stop.set()
        self._thread.join(timeout=15)
        if self._thread.is_alive():
            raise ProviderUnavailable()

    def check(self) -> None:
        """Raise a safe LeaseLost/ProviderUnavailable if renewal failed."""
        if self._failed.is_set():
            raise self._error()

    def _renew(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._jobs.renew(self._lease)
            except LeaseLost:
                self._error = LeaseLost
                self._failed.set()
                return
            except Exception:
                # Fail closed even for an unexpected adapter failure. Never let a
                # background thread print a traceback containing provider data.
                self._error = ProviderUnavailable
                self._failed.set()
                return
