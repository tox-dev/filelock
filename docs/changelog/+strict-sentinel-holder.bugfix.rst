:class:`~filelock.Timeout` from a :class:`~filelock.SoftFileLock` or :class:`~filelock.SoftFileLease` no longer names a
made-up holder, ``pid 1 on filelock-strict-v1?00``, when :class:`~filelock.StrictSoftFileLock` uses the path.
