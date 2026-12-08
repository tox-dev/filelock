Releasing a :class:`~filelock.SoftReadWriteLock` no longer raises :class:`~filelock.SoftFileLockProtocolError` after
one withdrawal attempt stalls past ``stale_threshold`` while a peer wins; it retries and raises only when peers keep
winning. Acquiring had the same flaw and now retries too.
