Add ``wait_strategy``. ``"pipe"`` on Linux and macOS and ``"semaphore"`` on Linux wake a waiting
:class:`~filelock.FileLock` as soon as the holder releases the lock or dies. The default ``"poll"`` keeps retrying every
``poll_interval``.
