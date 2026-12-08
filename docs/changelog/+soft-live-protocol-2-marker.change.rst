A :class:`~filelock.SoftFileLock` and a :class:`~filelock.MarkerSoftFileLock` or :class:`~filelock.SoftFileLease` can
now share a path: a plain contender treats their *protocol 2* marker as a live holder, waits for it, even on another
host, and reclaims it only on proof that its owner is gone, naming that owner when it cannot prove it. Before, it read
the marker as one still being written, evicted it two seconds later, and both processes held the lock.
