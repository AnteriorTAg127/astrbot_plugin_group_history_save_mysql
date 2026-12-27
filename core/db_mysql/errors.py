"""Shared MySQL error classification for idempotent writes.

``INSERT IGNORE`` downgrades strict-mode data errors (truncation / out-of-range /
illegal value) and non-duplicate constraint violations into warnings, so relying
on ``cur.rowcount`` alone cannot distinguish an ignored duplicate from a row
that failed to insert for another reason.  Query ``SHOW WARNINGS`` after every
insert and treat only duplicate-key errors as idempotent successes.
"""

from pymysql.err import MySQLError

# MySQL error codes that represent a duplicate-key conflict on a UNIQUE index.
_DUPLICATE_ERRNOS = frozenset({1022, 1062, 1586})

# Error codes produced by ``INSERT IGNORE`` when a value cannot be stored as is.
_DATA_ERRNOS = frozenset(
    {
        1048,  # BAD_NULL_ERROR
        1264,  # WARN_DATA_OUT_OF_RANGE
        1265,  # WARN_DATA_TRUNCATED
        1366,  # TRUNCATED_WRONG_VALUE_FOR_FIELD
        1406,  # DATA_TOO_LONG
        1452,  # NO_REFERENCED_ROW
    }
)


def _errno(exc: BaseException) -> int | None:
    """Return the MySQL error number carried by ``exc``, if any."""
    args = getattr(exc, "args", None)
    if args and isinstance(args[0], int) and not isinstance(args[0], bool):
        return args[0]
    return None


def is_duplicate_key_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a MySQL duplicate-key violation."""
    return _errno(exc) in _DUPLICATE_ERRNOS


async def check_insert_warnings(cur, table: str) -> bool:
    """Raise on warnings emitted by ``INSERT IGNORE`` other than duplicate keys.

    A duplicate-key warning means the row is already stored and is reported as
    ``0`` affected rows; any data/constraint warning means the row was silently
    dropped and must be surfaced to the caller instead of returning ``True``.

    Args:
        cur: aiomysql cursor just used for ``INSERT IGNORE``.
        table: Table name for the error message.

    Returns:
        bool: False if a duplicate key was ignored, True if the row was inserted.

    Raises:
        MySQLError: If ``INSERT IGNORE`` reported a non-duplicate error.
        Exception: Any error raised by ``SHOW WARNINGS`` itself.
    """
    try:
        await cur.execute("SHOW WARNINGS")
    except Exception:
        # If the driver cannot report warnings, do not mask a possible
        # truncation/overlength error behind a True return value.
        raise MySQLError(0, f"{table} INSERT IGNORE warnings unavailable")
    warnings = await cur.fetchall()
    duplicate = False
    for warning in warnings or ():
        code = warning[1] if len(warning) > 1 else None
        message = str(warning[2]) if len(warning) > 2 else str(warning)
        if isinstance(code, int) and code in _DUPLICATE_ERRNOS:
            duplicate = True
            continue
        if isinstance(code, int) and code in _DATA_ERRNOS:
            raise MySQLError(code, f"{table} INSERT IGNORE failed: {message}")
        raise MySQLError(
            code if isinstance(code, int) else 0,
            f"{table} INSERT IGNORE warning ({code}): {message}",
        )
    return not duplicate
