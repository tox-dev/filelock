On Python 3.15, importing :class:`~filelock.AsyncReadWriteLock` or :class:`~filelock.AsyncSoftReadWriteLock` and using
only a synchronous lock no longer prints a ``RuntimeError`` at exit.
