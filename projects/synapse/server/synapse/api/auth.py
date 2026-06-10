"""Bearer-token auth dependency for the REST API."""

from __future__ import annotations

from fastapi import Header, HTTPException, Query, Request, status


def _expected_token(request: Request) -> str | None:
    cfg = getattr(request.app.state, "cfg", None)
    return cfg.server.auth_token if cfg else None


def require_token(
    request: Request,
    authorization: str | None = Header(default=None),
    x_synapse_token: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> None:
    """Authorize via ``Authorization: Bearer *** (preferred), an
    ``X-Synapse-Token`` header, or a ``?token=`` query param.

    If the server is configured with no auth_token, this passes through.
    """
    expected = _expected_token(request)
    if expected is None or expected == "":
        return  # auth disabled

    presented: str | None = None
    if authorization:
        a = authorization.strip()
        presented = a[7:].strip() if a.lower().startswith("bearer ") else a
    elif x_synapse_token:
        presented = x_synapse_token.strip()
    elif token:
        presented = token.strip()

    if not presented:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing credentials")
    if presented != expected:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")
