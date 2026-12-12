:class:`~filelock.SoftFileLease` and :class:`~filelock.AsyncSoftFileLease` no longer let a late heartbeat from an
earlier claim overwrite a newer claim's ``compromise`` state, which could mark a healthy hold compromised, suppress
release-time loss detection, or allow reentry into a lost claim.
