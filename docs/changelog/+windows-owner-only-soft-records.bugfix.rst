On Windows, a ``mode`` that denies group and other access, such as ``0o600``, now gives a
:class:`~filelock.SoftFileLock` marker and a :class:`~filelock.StrictSoftFileLock` sentinel and claims the owner-only
permission list that :class:`~filelock.WindowsFileLock` already gives its lock file. They inherited the directory's
list, so where another account can write the directory it could also write the records that tell contenders who holds
the lock, even though the caller asked for a mode that denies it. A wider ``mode`` still inherits, as on a native lock
file.
