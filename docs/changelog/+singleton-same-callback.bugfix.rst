Singleton locks and :class:`~filelock.SoftFileLease` now accept repeated uses of a built-in method such as
``records.append`` on the same object. :class:`~filelock.SoftReadWriteLock` rejects distinct callable
instances passed as ``on_compromise`` even if they compare equal.
