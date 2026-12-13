On 32-bit ARMv6 Linux, such as Raspberry Pi OS on a Raspberry Pi Zero or 1, :class:`~filelock.SoftFileLock` can
now reclaim stale locks when the kernel and filesystem support atomic file exchange.
