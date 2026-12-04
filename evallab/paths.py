"""Where the checkout is. The code reads `schemas/`, `prompts/`, `pins/`, `target/` and the compose files from it, so the
package is installed editable (`pip install -e .`) and never copied elsewhere."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
