"""Checks for the repository address and ref of a hosted app before they reach the git command line."""
import os
import re

_REMOTE = re.compile(r"(?:https?|ssh|git)://[A-Za-z0-9\[][^\s\x00-\x1f]*|[A-Za-z0-9_][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*:[^\s\x00-\x1f]+")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/@+#-]*")


def local_git_allowed() -> bool:
    return os.getenv("FERELD_ALLOW_LOCAL_GIT", "").strip() == "1"


def checked_git_url(value: str) -> str:
    """Allow http, ssh and git remotes. A path on the server needs FERELD_ALLOW_LOCAL_GIT=1."""
    if isinstance(value, str) and (_REMOTE.fullmatch(value) or (local_git_allowed() and value.startswith(("/", "file:///")))):
        return value
    raise ValueError("Invalid git address. Use https://, ssh:// or git@host:path.")


def checked_git_ref(value: str) -> str:
    """Refuse a branch or commit that git could read as an option, such as `--upload-pack=...`."""
    if isinstance(value, str) and len(value) <= 255 and ".." not in value and _REF.fullmatch(value):
        return value
    raise ValueError("Invalid git branch or commit.")


def git_protocols() -> str:
    """The value for GIT_ALLOW_PROTOCOL, so git itself refuses every other transport."""
    return "http:https:ssh:git" + (":file" if local_git_allowed() else "")
