:class:`~filelock.StrictSoftFileLock` now restarts the two-second window it watches an unparsable node at the lock path
for when that node's change time moves, so a rewrite that keeps the modification time, inode number and size no longer
inherits the time spent watching the previous node.
