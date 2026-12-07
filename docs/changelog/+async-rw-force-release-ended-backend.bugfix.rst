``release(force=True)`` on :class:`~filelock.AsyncReadWriteLock` or :class:`~filelock.AsyncSoftReadWriteLock` now
returns, as documented, after the shared synchronous singleton released or closed the hold, instead of raising
:class:`RuntimeError`.
