A :class:`~filelock.SoftFileLock` can now share a path with a :class:`~filelock.MarkerSoftFileLock` or
:class:`~filelock.SoftFileLease`: it waits for their live holder until the owner is proven gone or its own ``lifetime``
expires the marker, instead of evicting it after two seconds while both processes held the lock.
