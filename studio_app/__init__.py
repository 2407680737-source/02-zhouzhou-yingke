"""Cross-platform multi-channel recording workspace."""

import sys

MACOS_VERSION = "0.2.1"
VERSION = MACOS_VERSION if sys.platform == "darwin" else "0.2.3"
PRODUCT_NAME = "舟舟映刻"
