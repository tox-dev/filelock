Validate ``lease_duration`` and ``heartbeat_interval`` on :class:`SoftFileLease` singleton cache hits and report the
resolved default ``heartbeat_interval`` instead of ``None`` when an omitted heartbeat conflicts with the cached lock.
