:class:`~filelock.StrictSoftFileLock` applies an explicit ``mode`` past the umask, as :class:`~filelock.SoftFileLock`
already did: its coordination directories keep the requested permissions, and its sentinel and claim records are readable
by the group. The records still drop the group and other write bits, as they always have.
