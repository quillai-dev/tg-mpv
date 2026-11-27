"""Allow ``python -m tg_mpv`` (handy on Windows, where the ``tg-mpv``
script may not be on PATH)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
