``ReadWriteLock`` and ``AsyncReadWriteLock`` on Linux now verify ownership through the open database descriptor in
sticky directories when the account's UID matches the kernel's overflow UID or that setting is unreadable. This
allows locks on the account's own database when the kernel or mount mapping can confirm ownership.
