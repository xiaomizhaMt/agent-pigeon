"""Narrow conversion of native hook locators, never configuration or generic read roots."""

import ntpath
import os
import re
import stat

from agent_context_hub.domain.errors import ErrorCode, HubError


def transcript_locator(locator: str) -> str:
    if os.name != "nt" or not locator.startswith("\\\\?\\"):
        return locator
    plain = locator[4:]
    # Extended paths bypass Win32 normalization. Only admit spellings for which
    # removing the prefix requires no lexical normalization at all.
    if (
        re.match(r"[A-Za-z]:\\", plain) is None
        or "/" in plain
        or any(part in ("", ".", "..") for part in plain[3:].split("\\"))
        or ntpath.isreserved(plain)
        or any(0xD800 <= ord(c) <= 0xDFFF for c in plain)
        or ntpath.normpath(plain) != plain
    ):
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    try:
        extended_info = os.stat(locator)
        plain_info = os.stat(plain)
    except (OSError, ValueError) as exc:
        # Includes absent/inaccessible files and plain paths exceeding OS limits.
        raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc
    if (
        not stat.S_ISREG(extended_info.st_mode)
        or not stat.S_ISREG(plain_info.st_mode)
        or not extended_info.st_ino
        or not plain_info.st_ino
        or not os.path.samestat(extended_info, plain_info)
    ):
        raise HubError(ErrorCode.PATH_UNAVAILABLE)
    # The caller must still resolve and check forbidden paths, roots and suffix.
    return plain
