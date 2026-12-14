"""``python -m kodo.llms.cloud_catalog``: regenerate the shipped snapshots (CLOUD_CATALOG.md §6)."""

from __future__ import annotations

import sys

from kodo.llms.cloud_catalog import run_snapshot_cli

sys.exit(run_snapshot_cli())
