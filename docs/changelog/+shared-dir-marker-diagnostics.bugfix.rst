Where a soft lock's directory is not private to you, because another account owns it or its group or others can write
it, the :class:`~filelock.Timeout` message and :attr:`~filelock.StrictSoftFileLock.lock_path_occupant` no longer quote
the PID and host of a marker recorded on another host. They give the marker's path and say why it is not quoted.
Another account that can write the directory could rename one of your files to the lock path and have its second line
quoted as the holder's host name. A marker recorded on this host, a lock in a private directory, ``pid`` and Windows
are unchanged.
