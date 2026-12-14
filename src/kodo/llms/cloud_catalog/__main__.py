"""``python -m kodo.llms.cloud_catalog``: regenerate the shipped snapshots (CLOUD_CATALOG.md §6)."""

import sys

from ._cli import run_snapshot_cli

sys.exit(run_snapshot_cli())
