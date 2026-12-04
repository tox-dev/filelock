On POSIX, if an exhausted disk quota prevents :class:`~filelock.SoftFileLock` from removing a failed marker, cleanup
tries to leave a one-byte record, as it already does for a full filesystem. On filesystems with atomic exchange, a later
caller can reclaim it once space is available.
