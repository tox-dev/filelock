Reset inherited locks and clear the singleton cache when filelock detects a changed process ID after a native ``fork()``
bypasses Python's fork hooks.
