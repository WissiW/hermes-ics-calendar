"""Hermes ICS Calendar plugin entry point."""

if __package__:  # Hermes loads the plugin root as a package.
    from .ics_calendar.plugin import register
else:  # Pytest may collect a root __init__.py as a top-level module.
    from ics_calendar.plugin import register

__all__ = ["register"]
