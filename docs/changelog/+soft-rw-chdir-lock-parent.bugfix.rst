:class:`~filelock.SoftReadWriteLock` and :class:`~filelock.AsyncSoftReadWriteLock` now canonicalize the parent directory
stored by ``OsFiles`` at construction time so changing the working directory with :func:`os.chdir` no longer causes
:meth:`~filelock.SoftReadWriteLock.release` to leave holds stranded on disk or subsequent acquires to fail with
:class:`FileNotFoundError`.
