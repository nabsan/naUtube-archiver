import sys

# Keep subsequent package imports from writing bytecode during CLI use.
sys.dont_write_bytecode = True

from .cli import main

raise SystemExit(main())
