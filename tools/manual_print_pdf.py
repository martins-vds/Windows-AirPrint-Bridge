"""Print to real hardware only when explicitly invoked: python -m tools.manual_print_pdf."""

from airprint.diagnostics import manual_print_main as main

if __name__ == "__main__":
    raise SystemExit(main())
