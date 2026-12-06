Exiting an :class:`~filelock.AsyncSoftReadWriteLock` context manager (via ``read_lock()``, ``write_lock()``,
``acquire_read()``, or ``acquire_write()``) or an :class:`~filelock.AsyncReadWriteLock` acquire proxy (via
``acquire_read()`` or ``acquire_write()``) now preserves an exception raised in the context body when releasing the
lock also fails with its own exception context, such as a release cancellation chained to a backend failure.
