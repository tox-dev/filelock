:class:`~filelock.StrictSoftFileLock` applies an explicit ``mode`` past the umask to the directories, sentinel and
claims it creates, as :class:`~filelock.SoftFileLock` does, so ``mode=0o660`` lets group members claim the lock. It
never widens a directory that already exists: remove one an earlier release created too narrow while no process uses
the lock.
