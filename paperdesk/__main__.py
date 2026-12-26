"""`python -m paperdesk` does the same as the `paperdesk` command."""
import sys

from .cli import main

sys.exit(main())
