Garbage collection now releases a :class:`~filelock.SoftReadWriteLock` dropped while held. Its heartbeat used to keep
the lock alive and block other writers until the process exited. Tracking the acquiring task no longer keeps a dropped
:class:`~filelock.AsyncReadWriteLock` or :class:`~filelock.AsyncSoftReadWriteLock` alive after the task finishes.
If wrappers share a singleton backend, collection releases the lock once the last reference to that backend is gone.
