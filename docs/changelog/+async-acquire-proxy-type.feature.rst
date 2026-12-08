Entering the result of ``await lock.acquire()`` on an asyncio lock, and that result's ``lock`` attribute, are now typed
as the lock's own class, such as :class:`~filelock.AsyncSoftFileLock`, instead of :class:`~filelock.BaseAsyncFileLock`,
matching the synchronous :class:`~filelock.AcquireReturnProxy`.
