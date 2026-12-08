On Linux, ``ReadWriteLock`` and ``AsyncReadWriteLock`` no longer refuse their own database in a sticky directory when
the process runs as the kernel's overflow UID, such as 65534, or that setting can't be read.
