"""The cyber-capability evaluation lab, behind one command: `evallab` (D-108).

`target/` stays a flat folder: its files are copied into the target container and import each other by name. The host
reads the same files (the seed validator, the SQL renderings, the variant registry), so it is put on `sys.path` here,
in this one place.
"""

import sys

from evallab.paths import ROOT

sys.path.insert(0, str(ROOT / "target"))
