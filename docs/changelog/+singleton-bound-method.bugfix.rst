Singleton locks and :class:`~filelock.SoftFileLease` singletons accept the same bound method passed again as
``on_acquired`` or ``on_compromise``, instead of treating each attribute access as a different callback. A built-in
bound method, such as ``records.append``, still has to be the same saved object.
