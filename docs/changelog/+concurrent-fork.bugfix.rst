``os.fork()`` no longer raises ``RuntimeError`` on Python 3.12 and later when another thread is in the middle of its own
fork, even if the process never used a lock.
