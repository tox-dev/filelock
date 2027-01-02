Correct the ``on_acquired`` holder metadata example. Windows denies other handles the locked first byte, so the example
now starts the file with a filler byte that readers skip.
