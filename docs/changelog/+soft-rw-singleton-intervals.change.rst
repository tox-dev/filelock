Reusing a :class:`~filelock.SoftReadWriteLock` singleton through either the sync or async constructor now raises
``ValueError`` if you supply a different ``heartbeat_interval``, ``stale_threshold`` or ``poll_interval``.
Omit these options to keep the existing values.
