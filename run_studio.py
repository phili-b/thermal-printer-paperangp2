# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "PySide6>=6.7",
#   "bleak>=0.22",
#   "numpy>=1.26",
#   "pillow>=10.0",
#   "scipy>=1.13",
# ]
# ///
"""Launch Paperang P2 Studio desktop GUI.

Usage:
    uv run paperang-studio [optional_image_path]
    uv run run_studio.py [optional_image_path]
"""

import sys
from pathlib import Path

from gui import launch


def main() -> None:
    img = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    launch(initial_image=img)


if __name__ == "__main__":
    main()
