"""Allow ``python -m nse_trader`` as an alias for ``python -m nse_trader.main``."""

import sys

from .main import main

sys.exit(main())
