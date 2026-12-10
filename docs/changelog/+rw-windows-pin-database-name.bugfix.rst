On Windows, :class:`~filelock.ReadWriteLock` no longer lets its database be deleted or renamed while a lock is held in a
directory other accounts can write. Before, a deleted database let the next writer create a fresh file and acquire
while the first writer still held its lock.
