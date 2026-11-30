"""FastAPI dependencies shared by the routes.

Accounts are descoped (RP-17 and RP-24 canceled): the app runs as one built-in local user, so the
current user is a fixed id. Routes still take it as a dependency and every query on user data
filters by it (Contract 3), so bringing accounts back only replaces `current_user_id`.

The `users` row for this id is not created here. RP-21 (reports API) must create it before the
first report is inserted.
"""

import uuid

LOCAL_USER_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")


def current_user_id() -> uuid.UUID:
    """The built-in local user. Replace with session-based auth if accounts return."""
    return LOCAL_USER_ID
