On Unix, when creating the lock file is denied, :class:`~filelock.FileLock` no longer follows a symlink at the lock path
to decide whether the file exists. Another account that swaps one in can no longer learn from how ``acquire()`` fails
whether the symlink's target exists for the locking account. Such a symlink now fails with ``ELOOP`` whatever it points
to.
