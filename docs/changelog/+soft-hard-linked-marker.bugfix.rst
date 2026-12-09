A soft lock no longer names a holder for a marker with another hard link. The :class:`~filelock.Timeout` message and
``pid`` of :class:`~filelock.SoftFileLock`, :class:`~filelock.MarkerSoftFileLock` and :class:`~filelock.SoftFileLease`
leave such a marker out, and :class:`~filelock.StrictSoftFileLock` describes it in ``lock_path_occupant`` without its
content and raises :class:`~filelock.SoftFileLockProtocolError` for it instead of waiting, as it does for a directory at
the lock path. Where hard links to other accounts' files are allowed, another account could link one of your files to
the lock path and have its second line quoted as the holder's host name.
