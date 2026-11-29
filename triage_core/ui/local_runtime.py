"""Bound model connections used by the TriageDesk desktop."""

from dataclasses import dataclass
from typing import Any

from requests.exceptions import RequestException

from ..backends import BackendResponse, OllamaBackend, OpenAICompatibleBackend, create_legacy_local_backend
from ..destination_policy import (
    AUTO_MODEL_SENTINELS,
    LOCAL_ROUTES,
    DestinationPolicyError,
    GuardedTransport,
)


@dataclass(frozen=True)
class LocalModelAttempt:
    backend: OllamaBackend | OpenAICompatibleBackend
    transport: GuardedTransport

    def generate(self, *args: Any, **kwargs: Any) -> BackendResponse:
        if self.backend.transport is not self.transport:
            raise DestinationPolicyError("destination_binding_mismatch")
        self.transport.verify_integrity()
        return self.backend.generate(*args, _verified_transport=self.transport, **kwargs)


def capture_local_model(backend: Any) -> LocalModelAttempt | None:
    if type(backend) not in (OllamaBackend, OpenAICompatibleBackend):
        return None
    transport = backend.transport
    if (
        type(transport) is not GuardedTransport
        or transport.route not in LOCAL_ROUTES
        or transport.owner is not backend
    ):
        return None
    try:
        transport.verify_integrity()
    except DestinationPolicyError:
        return None
    return LocalModelAttempt(backend, transport)


def probe_local_model(
    backend_type: str, model: str, base_url: str | None = None, *, timeout: float = 0.75
) -> tuple[LocalModelAttempt | None, dict[str, Any]]:
    """Bind once and query only the selected protocol's permitted inventory."""
    label = "Local model"
    if isinstance(backend_type, str):
        label = {"lmstudio": "LM Studio", "ollama": "Ollama"}.get(backend_type, label)
    offline = {"online": False, "models": [], "display": f"{label} offline"}
    try:
        if base_url == "":
            raise DestinationPolicyError("endpoint_malformed")
        backend = create_legacy_local_backend(backend_type, model, base_url)
        attempt = capture_local_model(backend)
        if attempt is None:
            raise DestinationPolicyError("transport_not_guarded")
        ollama = type(backend) is OllamaBackend
        suffix = "api/tags" if ollama else "models"
        response = attempt.transport.get(f"{backend.base_url}/{suffix}", timeout=timeout)
        if response.status_code != 200:
            response.close()
            return None, offline
        payload = response.json()
    except DestinationPolicyError as error:
        return None, {**offline, "display": f"{label} refused ({error.code})"}
    except (RequestException, ValueError):
        return None, offline

    items = payload.get("models" if ollama else "data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None, offline
    models = []
    for item in items:
        if isinstance(item, dict):
            key = "name" if ollama else "id"
            item = item.get(key) or item.get("model") or item.get("name")
        if isinstance(item, str) and item:
            models.append(item)

    if backend.model in AUTO_MODEL_SENTINELS and models:
        backend.model = models[0]
    if ollama:
        display = f"Ollama online, {len(models)} model(s)"
    else:
        shown = ", ".join(models[:2])
        if len(models) > 2:
            shown += f", +{len(models) - 2} more"
        display = f"{label} inventory: {shown}" if shown else f"{label} online, no models listed"
    return attempt, {"online": True, "models": models, "display": display}


def connect_local_worker(backend_type: str, model: str) -> LocalModelAttempt | None:
    attempt, _ = probe_local_model(backend_type, model)
    return attempt
