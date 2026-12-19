"""Chat commands (!review, !file, !diff, !last) and local title interception."""

import io
import os
import re
import shlex
import subprocess
import zipfile
from pathlib import Path

from wrapper.config import (
    IGNORED_DIRS,
    MAX_DIFF_CHARS,
    MAX_SINGLE_FILE_COMMAND_BYTES,
    MAX_ZIP_FILE_BYTES,
    MAX_ZIP_TOTAL_BYTES,
    SKIP_BINARY_SUFFIXES,
    is_sensitive_file,
)
from wrapper.formatting import extract_pdf_text, get_pdf_page_count


def maybe_local_title_reply(prompt: str) -> str | None:
    """Intercept OpenCode's background title-generation prompts locally."""
    if (
        "Reply with only the title." in prompt
        or "Here is the first message of the conversation:" in prompt
    ):
        match = re.search(r"<message>(.*?)</message>", prompt, re.DOTALL)
        raw = match.group(1) if match else ""
        cleaned = " ".join(raw.split()).strip()
        if not cleaned:
            return "New Chat"
        return cleaned[:40].rstrip()
    return None


def parse_review_command(prompt: str) -> tuple[bool, str]:
    """Detect /review or !review commands and extract optional focus notes."""
    match = re.match(
        r"^[/!]review(?:\s+(.*))?$", prompt.strip(), re.IGNORECASE | re.DOTALL
    )
    if not match:
        return (False, "")
    return (True, (match.group(1) or "").strip())


def parse_last_command(prompt: str) -> bool:
    """Detect /last or !last commands to fetch the latest bot turn."""
    return bool(re.match(r"^[/!]last$", prompt.strip(), re.IGNORECASE))


def parse_file_command(prompt: str) -> tuple[bool, str]:
    """Detect /file or !file commands and return raw arguments."""
    match = re.match(
        r"^[/!]file(?:\s+(.*))?$", prompt.strip(), re.IGNORECASE | re.DOTALL
    )
    if not match:
        return (False, "")
    return (True, (match.group(1) or "").strip())


def parse_diff_command(prompt: str) -> tuple[bool, str]:
    """Detect /diff or !diff commands and extract optional focus notes."""
    match = re.match(
        r"^[/!]diff(?:\s+(.*))?$", prompt.strip(), re.IGNORECASE | re.DOTALL
    )
    if not match:
        return (False, "")
    return (True, (match.group(1) or "").strip())


def parse_pdf_command(prompt: str) -> tuple[bool, str]:
    """Detect /pdf or !pdf commands with optional page number or range."""
    match = re.match(r"^[/!]pdf(?:\s+(.*))?$", prompt.strip(), re.IGNORECASE)
    if not match:
        return (False, "")
    return (True, (match.group(1) or "").strip())


def handle_pdf_command(downloads_dir: Path, raw_args: str) -> str:
    """Read requested pages from the most recently downloaded PDF locally."""
    if not downloads_dir.exists():
        return "No downloaded PDF files found in `downloads/`."

    pdfs = sorted(
        (p for p in downloads_dir.glob("*.pdf") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not pdfs:
        return "No downloaded PDF files found in `downloads/`."

    latest = pdfs[0]
    total_pages = get_pdf_page_count(latest)
    arg = raw_args.strip()
    start_page = 1
    end_page: int | None = min(5, total_pages) if total_pages > 0 else 5

    if arg:
        range_match = re.match(r"^(\d+)(?:\s*-\s*(\d+))?$", arg)
        if not range_match:
            return "Usage: `!pdf` or `!pdf <page>` or `!pdf <start>-<end>` (e.g. `!pdf 1-3`)."
        start_page = max(1, int(range_match.group(1)))
        end_page = int(range_match.group(2)) if range_match.group(2) else start_page
        if end_page < start_page:
            start_page, end_page = end_page, start_page

    extracted = extract_pdf_text(latest, start_page=start_page, end_page=end_page)
    if not extracted:
        return f"Could not extract text for pages {start_page}-{end_page} from `{latest.name}`."

    file_uri = latest.resolve().as_uri()
    page_info = f" (total {total_pages} pages)" if total_pages > 0 else ""
    footer = ""
    if total_pages > 0 and end_page is not None and end_page < total_pages:
        next_start = end_page + 1
        next_end = min(total_pages, end_page + 5)
        footer = f"\n\n---\n> More pages available — run `!pdf {next_start}-{next_end}` to continue reading."

    return (
        f"### 📎 PDF: [{latest.name}]({file_uri}){page_info}\n"
        f"> Showing pages **{start_page}–{min(end_page, total_pages) if total_pages else end_page}**\n\n"
        f"{extracted}{footer}"
    )


def create_project_zip(project_path: Path) -> tuple[io.BytesIO, int, list[str]]:
    """Zip the project directory while excluding sensitive, ignored, and binary files."""
    project_path = project_path.resolve()
    buf = io.BytesIO()
    file_count = 0
    total_bytes = 0
    skipped_sensitive: list[str] = []

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirnames, filenames in os.walk(project_path):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            root_path = Path(root)
            for fname in sorted(filenames):
                full_path = root_path / fname
                rel_path = full_path.relative_to(project_path)
                if is_sensitive_file(fname):
                    skipped_sensitive.append(rel_path.as_posix())
                    continue
                if Path(fname).suffix.lower() in SKIP_BINARY_SUFFIXES:
                    continue
                try:
                    file_size = full_path.stat().st_size
                except OSError:
                    continue
                if (
                    file_size > MAX_ZIP_FILE_BYTES
                    or total_bytes + file_size > MAX_ZIP_TOTAL_BYTES
                ):
                    continue
                try:
                    zf.write(full_path, arcname=rel_path.as_posix())
                    total_bytes += file_size
                    file_count += 1
                except OSError:
                    continue

    buf.seek(0)
    buf.name = f"{project_path.name or 'project'}.zip"
    return buf, file_count, skipped_sensitive


def _looks_like_path_token(token: str) -> bool:
    """Heuristic check for whether a leading !file token looks like a path."""
    return (
        "/" in token
        or "\\" in token
        or token.startswith(".")
        or (len(Path(token).suffix) > 0 and " " not in token)
    )


def build_file_prompt(project_path: Path, raw_args: str) -> tuple[str | None, str | None]:
    """Read up to 5 targeted workspace files safely and build a review prompt."""
    if not raw_args.strip():
        return (
            None,
            "Usage: `!file <path1> [path2 ...] [your question]`",
        )

    try:
        tokens = shlex.split(raw_args, posix=False)
    except ValueError:
        tokens = raw_args.split()

    cleaned_tokens = [t.strip('"').strip("'") for t in tokens if t.strip()]
    resolved_root = project_path.resolve()

    file_sections: list[str] = []
    consumed = 0

    for idx, token in enumerate(cleaned_tokens):
        if len(file_sections) >= 5:
            break

        try:
            candidate = (resolved_root / token).resolve()
        except (OSError, ValueError):
            if idx == 0:
                return (None, f"Invalid file path: `{token}`")
            break

        if not candidate.is_relative_to(resolved_root):
            return (
                None,
                f"Blocked path outside the active workspace: `{token}`",
            )

        if candidate.exists() and candidate.is_file():
            if is_sensitive_file(candidate.name):
                return (
                    None,
                    f"Blocked sensitive file for security: `{token}`",
                )
            try:
                data = candidate.read_bytes()
            except OSError as exc:
                return (None, f"Failed to read `{token}`: {exc}")

            if len(data) > MAX_SINGLE_FILE_COMMAND_BYTES:
                return (
                    None,
                    f"File `{token}` exceeds the {MAX_SINGLE_FILE_COMMAND_BYTES // 1000}KB limit for `!file`.",
                )
            if b"\x00" in data:
                return (None, f"File `{token}` appears to be binary.")

            rel = candidate.relative_to(resolved_root).as_posix()
            lang = candidate.suffix.lstrip(".")
            decoded = data.decode("utf-8", errors="replace")
            file_sections.append(f"### File: `{rel}`\n```{lang}\n{decoded}\n```")
            consumed = idx + 1
        elif idx == 0 or _looks_like_path_token(token):
            if is_sensitive_file(Path(token).name):
                return (
                    None,
                    f"Blocked sensitive file for security: `{token}`",
                )
            if idx == 0:
                return (None, f"File not found in workspace: `{token}`")
            break
        else:
            break

    if not file_sections:
        return (None, "No valid files found. Usage: `!file <path> [question]`")

    question = " ".join(cleaned_tokens[consumed:]).strip()
    if not question:
        question = "Please review the attached file(s)."

    prompt_to_send = (
        f"[OpenCode File Review]\nProject: {resolved_root.name}\n\n"
        + "\n\n".join(file_sections)
        + f"\n\n[User Request]\n{question}\n"
        "Format your reply using clean Markdown (headings, bullet points, and code blocks)."
    )
    return (prompt_to_send, None)


def _run_git(project_path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a git command safely inside project_path."""
    return subprocess.run(
        ["git", *args],
        cwd=str(project_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )


def build_diff_prompt(project_path: Path, notes: str) -> tuple[str | None, str | None]:
    """Build a pre-commit review prompt from current staged and unstaged git diffs."""
    resolved_root = project_path.resolve()
    try:
        repo_check = _run_git(resolved_root, ["rev-parse", "--is-inside-work-tree"])
    except (OSError, subprocess.SubprocessError) as exc:
        return (None, f"Could not run git in `{resolved_root}`: {exc}")

    if repo_check.returncode != 0 or repo_check.stdout.strip().lower() != "true":
        return (
            None,
            f"The active workspace (`{resolved_root.name}`) is not a Git repository.",
        )

    excludes = [
        ":(exclude).env",
        ":(exclude)*.env",
        ":(exclude).env.*",
        ":(exclude)*.key",
        ":(exclude)*.pem",
        ":(exclude)*.session",
        ":(exclude)*.session-journal",
    ]

    status_out = _run_git(resolved_root, ["status", "--short"]).stdout.strip()
    unstaged_diff = _run_git(resolved_root, ["diff", "--", ".", *excludes]).stdout.strip()
    staged_diff = _run_git(
        resolved_root, ["diff", "--cached", "--", ".", *excludes]
    ).stdout.strip()

    if not status_out and not unstaged_diff and not staged_diff:
        return (None, "No uncommitted Git changes found in this workspace.")

    sections = [
        "[OpenCode Git Diff Review]",
        f"Project: {resolved_root.name}",
    ]
    if status_out:
        sections.append(f"### Git Status\n```\n{status_out}\n```")

    combined_diff_parts: list[str] = []
    if staged_diff:
        combined_diff_parts.append(f"### Staged Diff\n```diff\n{staged_diff}\n```")
    if unstaged_diff:
        combined_diff_parts.append(f"### Unstaged Diff\n```diff\n{unstaged_diff}\n```")

    combined_diff = "\n\n".join(combined_diff_parts)
    if len(combined_diff) > MAX_DIFF_CHARS:
        combined_diff = (
            combined_diff[:MAX_DIFF_CHARS]
            + f"\n\n... [Diff truncated at {MAX_DIFF_CHARS} characters]"
        )

    if combined_diff:
        sections.append(combined_diff)

    request_text = (
        notes
        if notes
        else "Please review these Git changes for bugs, security issues, edge cases, and code quality before committing."
    )
    sections.append(
        f"[User Request]\n{request_text}\n"
        "Format your reply using clean Markdown (headings, bullet points, and code blocks)."
    )
    return ("\n\n".join(sections), None)
