"""FastAPI dependencies shared by the routes.

Accounts are descoped (RP-17 and RP-24 canceled): the app runs as one built-in local user, so the
current user is a fixed id. Routes still take it as a dependency and every query on user data
filters by it (Contract 3), so bringing accounts back only replaces `current_user_id`.

The `users` row for this id is created on first use: `POST /api/reports` (RP-21) inserts it,
idempotently, in the same transaction as the user's first report. Every other table that points
at `users` hangs off a report.
"""

import uuid

LOCAL_USER_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
# Synthetic, not anyone's address (`.localhost` never resolves outside this machine).
LOCAL_USER_EMAIL = "local-user@researchpilot.localhost"
# Not a valid hash of any password, so the built-in user can never log in if accounts return.
LOCAL_USER_PASSWORD_HASH = "!"  # noqa: S105 (a marker, not a secret)


def current_user_id() -> uuid.UUID:
    """The built-in local user. Replace with session-based auth if accounts return."""
    return LOCAL_USER_ID
