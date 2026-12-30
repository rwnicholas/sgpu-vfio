"""Module entrypoint for `python3 -m sgpu_vfio`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
