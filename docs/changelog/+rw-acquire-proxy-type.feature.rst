Entering the result of ``acquire_read()`` or ``acquire_write()`` on :class:`~filelock.ReadWriteLock` and
:class:`~filelock.SoftReadWriteLock`, and that result's ``lock`` attribute, are now typed as the lock's own class
instead of ``Any``/``Unknown``, matching :class:`~filelock.BaseFileLock` and :class:`~filelock.BaseAsyncFileLock`.
