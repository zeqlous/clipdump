"""clipdump's desktop GUI (PySide6). Install with `pip install -e ".[gui]"`, start with
`clipdump-gui` or `python -m clipdump.gui`.

The GUI holds no business logic: every decision is made by `clipdump.core`, exactly as for
the CLI. Pages only collect choices, run core functions on worker threads (`tasks.py`), and
show the results.
"""
