Calling ``release(force=True)`` on :class:`~filelock.AsyncReadWriteLock` or
:class:`~filelock.AsyncSoftReadWriteLock` now returns cleanly after the shared synchronous singleton has already
released or closed the backend hold, matching its documented contract instead of raising :class:`RuntimeError`.
