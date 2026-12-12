"""`python -m musekit` 的入口。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.
"""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
