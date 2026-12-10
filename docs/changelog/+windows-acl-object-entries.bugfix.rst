On Windows, :class:`~filelock.ReadWriteLock` no longer treats the database directory as private when another account
gets write access through an ACL entry other than a plain allow entry, such as an object entry. Every entry that does
not deny access now counts, so the lock opens the database through its private link in that case. A directory whose
entries for trusted accounts use such a kind now also gets the private link.
