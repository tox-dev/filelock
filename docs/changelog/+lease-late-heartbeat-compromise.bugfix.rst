:class:`~filelock.SoftFileLease` and :class:`~filelock.AsyncSoftFileLease` keep late heartbeat failures with the claim
that lost renewal. A failed acquire restores the previous loss record if rollback succeeds. If release fails and leaves
the marker held, the lease keeps its token and resumes renewal or reports ``refresh-failed``.
