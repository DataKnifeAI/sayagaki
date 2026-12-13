"""python -m sayagaki."""

from __future__ import annotations

import sys

# github-install runs before pip has the package dependencies (dotenv, httpx).
if len(sys.argv) > 1 and sys.argv[1] == "github-install":
    from sayagaki.github_ci import github_install

    raise SystemExit(github_install())

from sayagaki.cli import main

raise SystemExit(main())
