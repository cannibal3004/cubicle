"""Server folders in a bot's computer: host directories an admin gives one bot, at /mnt/<name>.

The server's .env names the host folders that may be handed out at all (COMPUTER_MOUNT_ROOTS); an
admin then gives one of their own bots one of those, or a folder inside one, on the bot's settings
page. A folder is read-only unless the admin makes it writable. Nothing a bot or Cubie can call
sets them, and the bot's settings save (PUT /bots) ignores the field: a bind mount of the wrong
host path (/, the Docker socket) would hand the server over, so it takes an admin, and the list of
what is possible takes a shell on the server.

Docker adds mounts only when a container is created, so a change applies at the computer's next
start. They are read again then, against the roots as they are, and only for a bot whose owner is
still an admin; anything that no longer fits is left out.

Writes with write_file or edit_file into a writable folder always ask the user, whatever the bot's
trusted tools or auto-approval say. The terminal follows the bot's usual rules.
"""

from __future__ import annotations

import logging
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.config import settings

logger = logging.getLogger(__name__)

MOUNT_BASE = "/mnt"
MAX_MOUNTS = 8
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
# Docker's --mount value is comma-separated key=value pairs: none of these may be in a path.
_UNSAFE = re.compile(r'[,"\'=\\\x00-\x1f\x7f]')
WRITE_TOOLS = ("write_file", "edit_file")


class MountError(ValueError):
    pass


@dataclass(frozen=True)
class Mount:
    name: str
    host_path: str
    writable: bool = False

    @property
    def point(self) -> str:
        return f"{MOUNT_BASE}/{self.name}"

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "host_path": self.host_path, "writable": self.writable, "path": self.point}


def _normal(path: str) -> str:
    return posixpath.normpath(path) if path else ""


def roots() -> List[str]:
    """The host folders the server allows, from COMPUTER_MOUNT_ROOTS."""
    kept: List[str] = []
    for entry in (settings.COMPUTER_MOUNT_ROOTS or "").split(","):
        path = _normal(entry.strip())
        if not path.startswith("/") or path == "/" or _UNSAFE.search(path):
            if entry.strip():
                logger.warning("COMPUTER_MOUNT_ROOTS: %r is not an absolute folder other than /; left out.", entry.strip())
            continue
        if path not in kept:
            kept.append(path)
    return kept


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _one(entry: Any, allowed: List[str]) -> Mount:
    if not isinstance(entry, dict):
        raise MountError("Each server folder is {name, host_path, writable}.")
    name = str(entry.get("name") or "").strip().lower()
    if not NAME.match(name):
        raise MountError(f"{name or 'A folder'}: the name is what follows /mnt/ in the computer: lowercase letters, digits, - and _, up to 32.")
    raw = str(entry.get("host_path") or "").strip()
    if not raw.startswith("/"):
        raise MountError(f"{name}: the host folder must be an absolute path on the server.")
    if _UNSAFE.search(raw) or "/../" in f"{raw}/" or "/./" in f"{raw}/":
        raise MountError(f"{name}: the host folder {raw} has characters or parts that are not allowed (commas, quotes, = , . or ..).")
    path = _normal(raw)
    if not any(_inside(path, root) for root in allowed):
        where = ", ".join(allowed) if allowed else "none (COMPUTER_MOUNT_ROOTS in the server's .env is empty)"
        raise MountError(f"{name}: {path} is not one of the folders this server allows, or inside one: {where}.")
    writable = entry.get("writable", False)
    if not isinstance(writable, bool):
        raise MountError(f"{name}: writable is true or false.")
    return Mount(name, path, writable)


def clean(value: Any) -> List[Dict[str, Any]]:
    """The list an admin saves, checked against the roots; raises MountError."""
    if not isinstance(value, list):
        raise MountError("Server folders are a list.")
    if len(value) > MAX_MOUNTS:
        raise MountError(f"A bot can have at most {MAX_MOUNTS} server folders.")
    allowed = roots()
    mounts = [_one(entry, allowed) for entry in value]
    names = [m.name for m in mounts]
    if len(set(names)) != len(names):
        raise MountError("Each server folder needs a name of its own.")
    return [{"name": m.name, "host_path": m.host_path, "writable": m.writable} for m in mounts]


def for_bot(bot: Optional[Dict[str, Any]]) -> List[Mount]:
    """The bot's folders that still fit the server's roots (a root taken out of .env drops its folders)."""
    allowed = roots()
    kept: List[Mount] = []
    for entry in (bot or {}).get("mounts") or []:
        try:
            mount = _one(entry, allowed)
        except MountError as exc:
            logger.warning("Bot %s: server folder left out: %s", (bot or {}).get("id"), exc)
            continue
        if all(m.name != mount.name for m in kept):
            kept.append(mount)
    return kept[:MAX_MOUNTS]


def owner_is_admin() -> bool:
    """Whether the account whose data is in use is an admin: only an admin's bots get server folders."""
    from app.services.auth_service import auth_service
    from app.services.identity import get_current_owner, is_admin

    try:
        return is_admin(auth_service.accounts.get_user(get_current_owner()))
    except Exception as exc:  # the account store is unavailable: no folders rather than a failed start
        logger.warning("Could not check the bot owner's role for server folders: %s", exc)
        return False


def mounts_for(bot_id: str) -> List[Mount]:
    """What a bot's computer gets at its start: its folders, if its owner is an admin."""
    from app.services.storage_service import current_storage

    try:
        bot = next((b for b in current_storage().get_bots() if b.get("id") == bot_id), None)
    except Exception as exc:
        logger.warning("Could not read bot %s for its server folders: %s", bot_id, exc)
        return []
    if not bot or not bot.get("mounts") or not owner_is_admin():
        return []
    return for_bot(bot)


def docker_args(mounts: List[Mount]) -> List[str]:
    args: List[str] = []
    for mount in mounts:
        args += ["--mount", f"type=bind,src={mount.host_path},dst={mount.point}{'' if mount.writable else ',readonly'}"]
    if mounts:
        args += ["--env", f"CUBICLE_MOUNTS={env_value(mounts)}"]
    return args


def env_value(mounts: List[Mount]) -> str:
    """What the driver reads to let its file tools into the folders: /mnt/media:ro,/mnt/drop:rw."""
    return ",".join(f"{m.point}:{'rw' if m.writable else 'ro'}" for m in mounts)


def parse_env(value: str) -> List[Dict[str, Any]]:
    """A container's CUBICLE_MOUNTS back as [{path, writable}] (for one adopted after an API restart)."""
    kept = []
    for item in (value or "").split(","):
        path, _, mode = item.strip().rpartition(":")
        if path.startswith(MOUNT_BASE + "/"):
            kept.append({"path": path, "writable": mode == "rw"})
    return kept


def status_entries(mounts: List[Mount]) -> List[Dict[str, Any]]:
    return [{"path": m.point, "writable": m.writable} for m in mounts]


def describe(mounts: List[Mount]) -> str:
    """The line in the bot's tools paragraph that names its folders."""
    if not mounts:
        return ""
    listed = "; ".join(f"{m.point} ({'read and write' if m.writable else 'read-only'})" for m in mounts)
    text = (
        f"- Server folders: {listed}. These are folders on the server the user gave your computer; the file tools and the "
        "terminal both reach them. Read-only ones cannot be changed by any means"
    )
    if any(m.writable for m in mounts):
        text += "; a write_file or edit_file into a writable one always asks the user first, so change only what the task needs there"
    return text + ". They are the user's real files, not copies: work on copies in /workspace when in doubt."


def write_target(bot: Optional[Dict[str, Any]], call_name: Optional[str], arguments: Dict[str, Any]) -> Optional[Mount]:
    """The writable folder a file-tool write lands in, if it does: such a call always gets a card."""
    if call_name not in WRITE_TOOLS or not bot or not bot.get("mounts"):
        return None
    path = str((arguments or {}).get("path") or "").strip()
    if not path.startswith("/"):
        return None  # a relative path is under /workspace
    path = _normal(path)
    return next((m for m in for_bot(bot) if m.writable and _inside(path, m.point)), None)
