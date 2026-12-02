"""``python -m meshy_dcc_sketchup``: the same entry point as the console script.

The package imports ``server`` on import, so ``-m meshy_dcc_sketchup.server``
would run that module a second time as ``__main__``; this entry avoids it.
"""

from .server import main

if __name__ == "__main__":
    main()
