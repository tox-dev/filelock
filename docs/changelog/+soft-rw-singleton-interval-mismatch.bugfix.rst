When you reuse a :class:`~filelock.SoftReadWriteLock` or :class:`~filelock.AsyncSoftReadWriteLock` singleton with a
different interval, the error now shows the original and requested values even if the new interval conflicts with
another setting on the lock.
