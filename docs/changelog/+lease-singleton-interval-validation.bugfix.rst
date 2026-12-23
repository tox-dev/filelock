When you reuse a :class:`~filelock.SoftFileLease` or :class:`~filelock.AsyncSoftFileLease` singleton, invalid intervals
now raise the same errors as on first use. If you omit ``heartbeat_interval``, a mismatch shows the default for the
requested lease duration.
