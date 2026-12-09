:class:`~filelock.ReadWriteLock` clamps a finite timeout too large to express in milliseconds, such as
``sys.float_info.max``, to SQLite's longest busy timeout instead of raising :class:`OverflowError`.
