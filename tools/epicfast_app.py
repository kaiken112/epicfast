"""Entry point for the packaged Windows app (epicfast.exe): double-click opens the GUI window."""
import multiprocessing
import os
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    for name in ("stdout", "stderr"):                    # a windowed exe has no console: keep print() harmless
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w"))
    from epicfast.cli import main
    main(sys.argv[1:] or ["gui"])
