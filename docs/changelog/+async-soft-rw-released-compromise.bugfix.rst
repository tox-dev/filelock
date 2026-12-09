After a compromised hold of :class:`~filelock.AsyncSoftReadWriteLock` is released or closed through the shared
:class:`~filelock.SoftReadWriteLock` singleton, the next async acquire takes a fresh hold, or reports the lock closed,
instead of reporting the released hold as lost every time.
