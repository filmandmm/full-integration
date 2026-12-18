"""Optional analysis plugins (extension point for future AI-powered cinematic analysis).

Hard rules enforced in code:
  * Nothing here runs unless the plugin name is listed in ``SETTINGS.enabled_plugins``.
  * Any plugin with ``cost != "free"`` additionally refuses to run unless the caller passes
    ``approve_paid=True`` (CLI: ``--i-approve-paid-usage``). The default pipeline never does.
"""
