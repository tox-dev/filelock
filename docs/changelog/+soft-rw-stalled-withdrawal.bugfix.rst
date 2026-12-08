Releasing a :class:`~filelock.SoftReadWriteLock` or :class:`~filelock.AsyncSoftReadWriteLock` no longer raises
:class:`~filelock.SoftFileLockProtocolError` after one withdrawal attempt stalls past ``stale_threshold`` while a peer
wins, or when a peer has already evicted the holder; it raises only when peers keep winning. Acquiring retries the same
way.
