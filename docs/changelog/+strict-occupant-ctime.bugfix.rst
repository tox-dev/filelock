When :class:`~filelock.StrictSoftFileLock` cannot parse a lock file, it now restarts its two-second wait if the file's
change time advances, even if the writer preserves its size and modification time.
