:class:`~filelock.SoftReadWriteLock` and :class:`~filelock.AsyncSoftReadWriteLock` now report ``evicted`` through
``on_compromise`` when at least ``stale_threshold`` seconds pass between renewals. A peer may already
have decided to evict the holder even if the renewal succeeds.
