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
    uv run run_studio.py [optional_image_path]
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gui import launch  # noqa: E402

if __name__ == "__main__":
    img = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    launch(initial_image=img)
