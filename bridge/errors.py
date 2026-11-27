"""Expected errors shared by the bridge's transports and T3 adapters."""


class StaleApproval(RuntimeError):
    """The reviewed approval is no longer pending in that form."""


class UnsupportedDecision(ValueError):
    """The provider does not offer this decision for the request."""


class UnknownThread(LookupError):
    """The selected thread is missing or no longer active."""


class InvalidPermissionMode(ValueError):
    """The thread ID or requested permission mode is invalid."""


class InvalidModelSelection(ValueError):
    """The thread ID, provider, model, or thinking option is invalid."""
