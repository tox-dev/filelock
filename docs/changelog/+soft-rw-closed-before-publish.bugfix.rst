:meth:`SoftReadWriteLock.acquire_read <filelock.SoftReadWriteLock.acquire_read>` and
:meth:`SoftReadWriteLock.acquire_write <filelock.SoftReadWriteLock.acquire_write>` now re-check ``_closed`` after
acquiring the internal transaction lock so an acquire racing with :meth:`~filelock.SoftReadWriteLock.close` fails
immediately instead of publishing a participant and advancing the generation log on disk.
