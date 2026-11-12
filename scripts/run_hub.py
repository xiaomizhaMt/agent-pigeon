"""Source launcher: use the explicitly selected project Python; no install or activation."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_context_hub.interfaces.retired_entry import retired_hook  # noqa: E402

if retired_hook(sys.argv[1:]):
    raise SystemExit(0)

if sys.version_info < (3, 14, 7) or sys.version_info >= (3, 15):
    raise SystemExit("This baseline requires the selected Python 3.14.7+ environment.")

from agent_context_hub.interfaces.cli import main  # noqa: E402

raise SystemExit(main())
