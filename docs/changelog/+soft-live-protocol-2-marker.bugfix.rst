A :class:`~filelock.SoftFileLock` contender no longer evicts a live :class:`~filelock.MarkerSoftFileLock` or
:class:`~filelock.SoftFileLease` holder's marker at the same path two seconds after reading it. The *protocol 2* record
those classes publish read as a marker still being written, so both processes went on to hold the lock. A plain
contender now reclaims such a marker only on proof that its owner is gone, and names that owner when it cannot prove it.
