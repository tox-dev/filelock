Where another account can write a soft lock's directory, the :class:`~filelock.Timeout` message and
:attr:`~filelock.StrictSoftFileLock.lock_path_occupant` no longer quote the PID and host of a marker recorded on another
host. They give the marker's path and say why it is not quoted. That account could rename one of your files to the lock
path and have its second line quoted as the holder's host name. A marker recorded on this host, a lock in a directory
only you can write, ``pid`` and Windows are unchanged.
