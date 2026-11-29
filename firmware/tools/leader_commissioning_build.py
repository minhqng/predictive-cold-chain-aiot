"""Compatibility entrypoint for the recorded commissioning command."""

if __package__:
    from .commissioning_build import main
else:
    from commissioning_build import main


if __name__ == "__main__":
    raise SystemExit(main())
