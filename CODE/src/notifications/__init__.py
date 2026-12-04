"""Notifications: durable Telegram adapter and progress observer (Phase 8).

- :mod:`notifications.telegram_transport` — Telegram Bot API transport + inline
  callback encoding (httpx; constructed only by an explicit operator).
- :mod:`notifications.telegram_commands` — the single bot adapter: outbound
  approvals, inbound callbacks, and ``/url`` intake.
- :mod:`notifications.telegram_ingest` — durable inbox, cursor/lease, and poller.
- :mod:`notifications.observer` — progress-event observation (separate from
  approval-callback handling).

No network happens at import time and no real token is read unless an operator
constructs an :class:`~notifications.telegram_commands.HttpTelegramTransport`.
"""

__all__: list[str] = []
