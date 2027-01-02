Reclaim a :class:`~filelock.SoftFileLock` or :class:`~filelock.SoftFileLease` marker left by a crashed or expired
holder when the lock's file name is longer than about 210 bytes. Waiters used to block until ``timeout``, or forever
without one, because the temporary name used to replace the marker passed the filesystem's 255-byte limit.
