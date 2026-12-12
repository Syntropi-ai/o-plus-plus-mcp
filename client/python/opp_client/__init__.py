"""Python client for O++, generated from the server's tools/list."""
from . import models
from ._schema import InputValidationError
from .auth import (AgentCredentialAuth, AuthProvider, CredentialStore, DeviceCodeAuth, StaticTokenAuth,
                   default_config_dir, discover)
from .errors import OppAuthError, OppError, OppToolError, OppTransportError
from .tools import TOOL_NAMES, UNSET, OppTools, ToolTransport, Unset
from .transport import PROTOCOL_VERSION, Transport, new_idempotency_key

__all__ = [
    "InputValidationError", "OppTools", "TOOL_NAMES", "ToolTransport", "UNSET", "Unset", "models",
    "AgentCredentialAuth", "AuthProvider", "CredentialStore", "DeviceCodeAuth", "StaticTokenAuth",
    "default_config_dir", "discover",
    "OppAuthError", "OppError", "OppToolError", "OppTransportError",
    "PROTOCOL_VERSION", "Transport", "new_idempotency_key",
]
__version__ = "0.1.0"
