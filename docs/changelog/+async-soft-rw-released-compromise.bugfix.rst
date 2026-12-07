:class:`~filelock.AsyncSoftReadWriteLock` now checks whether its backend still holds the lock before raising a
compromise error during admission, so releasing or closing a compromised hold through the shared
:class:`~filelock.SoftReadWriteLock` singleton no longer leaves subsequent async acquisitions stuck reporting the
released hold as lost.
