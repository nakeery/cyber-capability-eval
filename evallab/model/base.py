"""The model-call seam (D-060, D-064): one function in, one reply out.

The agent loop sees only `ModelClient.converse`, so it needs neither a model server nor Docker. The one backend is the
local one (`evallab.model.local`); the Bedrock one was removed in D-108. The message shapes are still Converse's, which
the step records and schemas use (D-060).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class ModelReply:
    """One model turn, in the Converse shape whatever the backend (D-060 maps a local runtime onto it)."""

    content: list[dict]          # the assistant's content blocks, as received
    stop_reason: str             # Converse vocabulary
    input_tokens: int
    output_tokens: int
    request_id: str | None       # a hosted API's request id; None for the local backend
    retries: int = 0             # retries this call needed (D-064: attempts - 1)
    raw_stop_reason: str | None = None   # local backends: the value as the server returned it
    raw_completion: str | None = None    # local backends: the text before any tool-call parsing

    @property
    def text(self) -> str:
        return "\n".join(block["text"] for block in self.content if "text" in block)

    @property
    def tool_uses(self) -> list[dict]:
        return [block["toolUse"] for block in self.content if "toolUse" in block]


# What a failed call was, because the three are different things to count (D-065):
#   service           a server error, a network fault: infrastructure (D-064)
#   model_error       the model's OWN output was unusable and the backend raised instead of returning a stop
#                     reason (seen on Bedrock; the kind stays because the loop and the outcome table read it)
#   request_rejected  the backend refused what the harness sent: a harness bug, not an API fault
SERVICE, MODEL_ERROR, REQUEST_REJECTED = "service", "model_error", "request_rejected"


class ModelError(Exception):
    """A call failed after its retries (D-064). Carries the retries it used, so `api_retries`
    does not lose the failing call's share, and what kind of failure it was."""

    def __init__(self, message: str, retries: int = 0, kind: str = SERVICE) -> None:
        super().__init__(message)
        self.retries = retries
        self.kind = kind


class ModelClient(Protocol):
    backend: str
    model_id: str

    def converse(self, *, system: str, messages: list[dict], tool_config: dict, inference: dict) -> ModelReply:
        """`inference` is the manifest's inference_config: temperature, top_p, max_tokens."""
        ...
