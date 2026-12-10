Acquiring a closed or fork-invalidated :class:`~filelock.ReadWriteLock` leaves a missing parent directory absent. If
a file replaces the parent directory, acquisition still raises :exc:`sqlite3.ProgrammingError` for a closed lock or
:exc:`RuntimeError` for a fork-invalidated lock.
