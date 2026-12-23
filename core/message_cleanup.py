"""Stored-message text cleanup helpers.

The angel_eye plugin may append a machine-generated rich-content block to a
message event:

    [消息自带内容补充]
    [图片]
    摘要：[惬意]
    资源链接：https://...

Such blocks repeat content that this plugin already stores separately (for
example image URLs in ``image_records``).  They are not human text and should
not be persisted in ``chat_history.content``.
"""

# Block prefixes that are generated from other message segments and are safe
# to discard as a whole.  The closing bracket is part of the marker.
SUPPLEMENT_BLOCK_MARKERS = (
    "[消息自带内容补充]",
    "[引用消息自带内容补充]",
)

# Independent helper blocks that must be preserved when they follow a
# supplement block.  These carry information that is not duplicated by the
# native message content (voice transcripts / quoted-message metadata).
PRESERVED_BLOCK_MARKERS = (
    "[语音转写（已成功识别）]",
    "[引用消息正文]",
    "[引用目标]",
)


def strip_supplement_blocks(text: str) -> str:
    """Remove generated rich-content supplement blocks from message text.

    A supplement block starts on a line whose trimmed content equals one of
    :data:`SUPPLEMENT_BLOCK_MARKERS`.  Everything from that line up to the
    next preserved helper block marker, or the end of the text, is dropped.
    Lines outside such blocks are left untouched, and text without any
    supplement marker is returned verbatim.

    Args:
        text: Raw message content assembled from ``Comp.Plain`` parts or from
            a stored ``chat_history.content`` value.

    Returns:
        The cleaned text, or the original value when it contains no
        supplement marker.  The return value has surrounding whitespace
        trimmed only when a block was actually removed.
    """
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""

    if not any(marker in text for marker in SUPPLEMENT_BLOCK_MARKERS):
        return text

    preserved: list[str] = []
    removed = False
    skipping = False
    for line in text.split("\n"):
        marker = line.strip()
        if not skipping:
            if marker in SUPPLEMENT_BLOCK_MARKERS:
                removed = True
                skipping = True
                continue
            preserved.append(line)
            continue
        if marker in PRESERVED_BLOCK_MARKERS:
            skipping = False
            preserved.append(line)

    if not removed:
        return text
    return "\n".join(preserved).strip()
