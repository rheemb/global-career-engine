"""UI entry-point package for global-career-engine.

This is a thin launcher around the real HTTP adapter at
:mod:`workflow.ui_server` (the Legora-style grid + drawer API and the runtime UI
assets under ``src/workflow/ui/``). It contains no server logic of its own.

Run with ``python -m src.ui`` (or ``python -m src.ui.server``).
"""

__all__: list[str] = []
