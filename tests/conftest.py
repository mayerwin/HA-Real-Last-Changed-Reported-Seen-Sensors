"""Let Home Assistant be imported on Windows, where these modules don't exist."""

import sys
from unittest.mock import MagicMock

if sys.platform == "win32":
    for name in ("fcntl", "resource"):
        sys.modules.setdefault(name, MagicMock())
