:class:`~filelock.ReadWriteLock` and :class:`~filelock.AsyncReadWriteLock` create a missing parent directory of the
lock database at construction and at the start of each new hold, as :class:`~filelock.FileLock` and
:class:`~filelock.SoftReadWriteLock` already do when they acquire. Construction, or an acquire after the directory was
removed, used to raise :class:`FileNotFoundError`.
