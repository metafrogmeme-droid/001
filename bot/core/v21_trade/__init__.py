"""Admin-only v2.1 trading: one confirmed ticket at a time, on the admin's own key.

Signals come from ``bot.core.v21`` (which places nothing). This package turns
one signal row into one ticket, asks the admin for an OK, and places the
entry, its stop and its take-profit on the admin's own Bitget account. It is
off unless ``ADMIN_V21_TRADE_ENABLED`` is set, and paper until a second flag
says otherwise (``flags.resolve_mode``).

The order maths and the Bitget UTA v3 hedge-mode payloads are ported from
``runeclaw-bitget-bot`` @ ``93d6c5dd`` (proprietary, same owner): its
``orders.py``, ``safety.py`` and the request rules of ``bitget_client.py``.
The confluence ``live_executor`` is not used here.
"""
