:class:`~filelock.SoftReadWriteLock` and :class:`~filelock.AsyncSoftReadWriteLock` refuse a directory renamed to
``<path>.rw`` whose generation records the lock did not write. Under a parent without the sticky bit, another account
could rename one of the locking account's directories there, and the next acquire deleted all but 64 of its files with
20-digit names. Acquisition now raises :class:`~filelock.SoftFileLockProtocolError` and leaves the directory untouched.
