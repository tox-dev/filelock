Reject a :class:`~filelock.SoftReadWriteLock` singleton reused with a different ``heartbeat_interval``,
``stale_threshold`` or ``poll_interval`` instead of silently keeping the cached intervals.
