"""Prompt and OpenCode workspace context extraction utilities."""

import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from wrapper.config import IGNORED_DIRS
from wrapper.models import ChatMessage


def _extract_text_from_content(content: Any) -> str:
    """Extract plain text from string or OpenAI multipart list content."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.append(text)
            elif isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text", "")).strip()
                if text:
                    parts.append(text)
        return "\n".join(parts).strip()
    return ""


def extract_prompt(messages: list[ChatMessage]) -> str:
    """Extract a plain text prompt from the last message in OpenAI format."""
    if not messages:
        raise HTTPException(status_code=400, detail="messages list cannot be empty")

    prompt = _extract_text_from_content(messages[-1].content)
    if not prompt:
        raise HTTPException(
            status_code=400, detail="Last message contains no text prompt"
        )

    return prompt


def is_new_conversation(messages: list[ChatMessage]) -> bool:
    """Return True if the request represents the first user turn in a chat."""
    return len([m for m in messages if m.role == "user"]) == 1


def extract_project_path(messages: list[ChatMessage]) -> Path | None:
    """Extract the active OpenCode workspace directory from system/developer messages."""
    pattern = re.compile(
        r"(?:Working directory|Current working directory|Workspace|Directory)\s*:\s*([A-Za-z]:\\[^\r\n<>\"']+|/[^\r\n<>\"']+)",
        re.IGNORECASE,
    )
    for msg in messages:
        if msg.role not in ("system", "developer"):
            continue
        text = _extract_text_from_content(msg.content)
        if not text:
            continue
        match = pattern.search(text)
        if not match:
            continue
        raw_path = match.group(1).strip().rstrip(".,;)")
        try:
            candidate = Path(raw_path).resolve()
            if candidate.exists() and candidate.is_dir():
                return candidate
        except (OSError, ValueError):
            continue
    return None


def extract_project_context(messages: list[ChatMessage]) -> str | None:
    """Extract active project workspace summary from system/developer messages."""
    project_path = extract_project_path(messages)
    if project_path is None:
        return None

    tree_lines: list[str] = []
    try:
        entries = sorted(
            (e for e in project_path.iterdir() if e.name not in IGNORED_DIRS),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )[:30]
        for entry in entries:
            if entry.is_dir():
                try:
                    children = sorted(
                        (c.name for c in entry.iterdir() if c.name not in IGNORED_DIRS),
                        key=str.lower,
                    )[:5]
                    suffix = f" ({', '.join(children)})" if children else ""
                except OSError:
                    suffix = ""
                tree_lines.append(f"- {entry.name}/{suffix}")
            else:
                tree_lines.append(f"- {entry.name}")
    except OSError:
        return None

    sections = [
        "[OpenCode Project Context]",
        f"Project Name: {project_path.name}",
        f"Workspace Path: {project_path}",
    ]
    if tree_lines:
        sections.append("Files:\n" + "\n".join(tree_lines))

    readme_path = project_path / "README.md"
    if readme_path.is_file():
        try:
            readme_text = readme_path.read_text(encoding="utf-8", errors="replace")[
                :1000
            ].strip()
            if readme_text:
                sections.append(f"README.md:\n{readme_text}")
        except OSError:
            pass

    for manifest_name in ("package.json", "pyproject.toml", "requirements.txt"):
        manifest_path = project_path / manifest_name
        if manifest_path.is_file():
            try:
                manifest_text = manifest_path.read_text(
                    encoding="utf-8", errors="replace"
                )[:500].strip()
                if manifest_text:
                    sections.append(f"{manifest_name}:\n{manifest_text}")
                break
            except OSError:
                pass

    return "\n\n".join(sections)
