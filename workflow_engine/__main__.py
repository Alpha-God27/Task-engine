"""`python -m workflow_engine` runs the same CLI as the console script."""

from workflow_engine.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
