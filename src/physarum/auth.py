from collections.abc import Callable
from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


def bearer_owner(tokens: dict[str, str]) -> Callable[..., str]:
    bearer = HTTPBearer(auto_error=False)

    def get_owner(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
        if credentials is not None and credentials.credentials.isascii():
            for owner, token in tokens.items():
                if compare_digest(credentials.credentials, token):
                    return owner
        raise HTTPException(status_code=401, detail="Invalid bearer token", headers={"WWW-Authenticate": "Bearer"})

    return get_owner
