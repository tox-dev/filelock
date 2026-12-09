A soft lock no longer reads a marker with another hard link as its holder. :class:`~filelock.SoftFileLock`'s
:class:`~filelock.Timeout` message names no holder for it, and :class:`~filelock.StrictSoftFileLock` describes it in
``lock_path_occupant`` without its content and refuses it as it refuses a directory at the lock path. Where hard links to
other accounts' files are allowed, another account could link one of your files to the lock path and have its second
line quoted as the holder's host name.
