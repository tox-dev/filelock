A :class:`~filelock.SoftReadWriteLock` dropped while held is released when it is garbage collected, as every other lock
is. Its heartbeat thread kept the lock alive and the record fresh, so the hold lasted until the process exited and no
peer could evict it. An :class:`~filelock.AsyncReadWriteLock` or :class:`~filelock.AsyncSoftReadWriteLock` is now also
released when the task that acquired it has finished, such as with ``asyncio.run(lock.acquire_write())``.
