Reject coroutine ``on_acquired`` callbacks when constructing a native sync or async lock instead of acquiring the
lock without running the callback. This includes async callable objects and callbacks wrapped in ``functools.partial``.
