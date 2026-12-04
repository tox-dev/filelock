Importing filelock no longer slows every audited call in the process, such as ``id()``: the fork-safety audit hook is
installed on first lock use instead of at import.
