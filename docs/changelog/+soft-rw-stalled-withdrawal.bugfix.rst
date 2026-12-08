Releasing a :class:`~filelock.SoftReadWriteLock` no longer raises :class:`~filelock.SoftFileLockProtocolError` when a
single withdrawal attempt stalls past ``stale_threshold`` and a peer wins that generation, such as on a loaded machine.
The release now retries, and raises only when an attempt that starts after the threshold still loses, as documented for
peers that keep winning generation updates. Acquiring could raise the same error when a waiting contender started
over; it now retries the same way.
