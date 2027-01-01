Evict closed ``ReadWriteLock`` and ``SoftReadWriteLock`` instances from the singleton cache so subsequent calls create a fresh lock instead of returning a closed one.
