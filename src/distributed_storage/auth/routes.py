from fastapi import APIRouter, Response

from distributed_storage.api.types import encode_base64
from distributed_storage.auth.dependencies import AuthServiceDep, PrincipalDep
from distributed_storage.auth.schemas import (
    ChangePasswordRequest,
    KdfParametersOut,
    KdfParametersRequest,
    LoginRequest,
    RegisterRequest,
    RegisterResponse,
    TokenResponse,
)
from distributed_storage.formats import AUTH_SCHEME

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/kdf-params")
async def kdf_params(body: KdfParametersRequest, service: AuthServiceDep) -> KdfParametersOut:
    """Key-derivation parameters the client needs before it can log in.

    POST rather than GET so the email stays out of URLs and access logs. Unknown accounts get
    a deterministic fake answer, so the response does not reveal whether an account exists.
    """
    parameters = await service.kdf_parameters(body.email)
    return KdfParametersOut(
        scheme=AUTH_SCHEME,
        salt=encode_base64(parameters.salt),
        time_cost=parameters.time_cost,
        memory_kib=parameters.memory_kib,
        parallelism=parameters.parallelism,
    )


@router.post("/register", status_code=201)
async def register(body: RegisterRequest, service: AuthServiceDep) -> RegisterResponse:
    user_id = await service.register(
        email=body.email,
        auth_secret=body.auth_secret,
        kdf=body.kdf,
        wrapped_account_key=body.wrapped_account_key,
    )
    return RegisterResponse(user_id=user_id)


@router.post("/login")
async def login(body: LoginRequest, service: AuthServiceDep) -> TokenResponse:
    result = await service.login(
        email=body.email,
        auth_secret=body.auth_secret,
        device_name=body.device_name,
        ed25519_public_key=body.ed25519_public_key,
        x25519_public_key=body.x25519_public_key,
    )
    return TokenResponse(
        access_token=result.access_token,
        expires_at=result.expires_at,
        device_id=result.device_id,
        wrapped_account_key=encode_base64(result.wrapped_account_key),
        kdf=KdfParametersOut(
            scheme=AUTH_SCHEME,
            salt=encode_base64(result.kdf.salt),
            time_cost=result.kdf.time_cost,
            memory_kib=result.kdf.memory_kib,
            parallelism=result.kdf.parallelism,
        ),
    )


@router.post("/change-password", status_code=204)
async def change_password(
    body: ChangePasswordRequest, principal: PrincipalDep, service: AuthServiceDep
) -> Response:
    await service.change_password(
        principal,
        current_auth_secret=body.current_auth_secret,
        new_auth_secret=body.new_auth_secret,
        kdf=body.kdf,
        wrapped_account_key=body.wrapped_account_key,
    )
    return Response(status_code=204)


@router.post("/logout", status_code=204)
async def logout(principal: PrincipalDep, service: AuthServiceDep) -> Response:
    await service.logout(principal)
    return Response(status_code=204)
