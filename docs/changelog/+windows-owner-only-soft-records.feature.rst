On Windows, ``mode=0o600`` now limits access to new :class:`~filelock.SoftFileLock` markers and
:class:`~filelock.StrictSoftFileLock` sentinels and claims to the owner, ``SYSTEM`` and ``Administrators``. These files
previously inherited the directory's permissions regardless of ``mode``.
