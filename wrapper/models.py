"""OpenAI-compatible Pydantic request models."""

from typing import Any, Union

from pydantic import BaseModel, ConfigDict


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Union[str, list[Any], None] = ""


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "instinct"
    messages: list[ChatMessage]
    stream: bool = False
