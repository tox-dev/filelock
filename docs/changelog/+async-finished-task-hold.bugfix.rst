An async lock acquired in a task that has since finished, such as with ``asyncio.run(lock.acquire())``, is released
again when the lock is garbage collected while held. Self-deadlock detection kept a strong reference to that task, whose
result references the lock, so the lock was never finalized and stayed held until the process exited.
