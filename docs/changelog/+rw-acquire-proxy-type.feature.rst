Type checkers preserve the concrete :class:`~filelock.ReadWriteLock` or :class:`~filelock.SoftReadWriteLock` subclass
when constructing a lock or calling ``get_lock()``. The ``lock`` attribute and context manager returned by
``acquire_read()`` and ``acquire_write()`` expose that same type.
