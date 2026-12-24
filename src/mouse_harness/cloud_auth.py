from functools import lru_cache
import google.auth.compute_engine
import google.auth.transport.requests
from google.auth.exceptions import GoogleAuthError
from .domain import DomainError

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


@lru_cache(maxsize=1)
def _metadata_credentials():
    return google.auth.compute_engine.Credentials(scopes=[CLOUD_PLATFORM_SCOPE])


def access_token() -> str:
    creds = _metadata_credentials()
    try:
        if not creds.valid:
            request = google.auth.transport.requests.Request()
            creds.refresh(request)
        if not creds.token:
            raise GoogleAuthError("No token returned from compute metadata")
        return creds.token
    except GoogleAuthError:
        raise DomainError("云端元数据授权不可用，请检查实例服务账号配置。", "AUTH_UNAVAILABLE", 503) from None
