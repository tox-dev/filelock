Reset live lock instances and singleton registries when ``ensure_current_process`` detects a C-level ``fork()`` that
bypassed ``os.register_at_fork`` hooks - by :user:`arod19`.
