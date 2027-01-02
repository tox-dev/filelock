After :meth:`~filelock.ReadWriteLock.close` or :meth:`~filelock.SoftReadWriteLock.close`, constructing a lock for the
same path returns a new lock instead of the closed singleton.
