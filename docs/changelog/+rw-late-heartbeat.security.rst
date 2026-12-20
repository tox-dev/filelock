:class:`~filelock.SoftReadWriteLock` and :class:`~filelock.AsyncSoftReadWriteLock` give up a hold whose heartbeat
renewed the holder record later than ``stale_threshold`` after the previous renewal, instead of keeping it on the
strength of that write. A host suspended or a process stalled past the threshold resumed, rewrote the record and
carried on holding, while a peer was already entitled to evict it, so the holder and the writer that replaced it could
both believe they held the lock. Such a renewal now reports the hold lost through ``on_compromise``.
