:class:`~filelock.StrictSoftFileLock` honors explicit group permissions on new lock directories, sentinels and claims
even when the umask removes group access. Only the owner can write the sentinel and claims.
