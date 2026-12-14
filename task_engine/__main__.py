"""`python -m task_engine` runs the same CLI as the console script."""

from task_engine.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
