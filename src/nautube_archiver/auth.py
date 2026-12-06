"""Offline authorization policy for already-observed synthetic facts."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import os
from pathlib import Path


class GateDecision(StrEnum):
    ALLOWED = "allowed"
    TOKEN_EXPIRED = "token_expired"
    CHANNEL_MISMATCH = "channel_mismatch"
    PRIVACY_MISMATCH = "privacy_mismatch"


def require_aware(value: datetime) -> None:
    if value.utcoffset() is None:
        raise ValueError("An offset-aware datetime is required")


@dataclass(frozen=True)
class AuthPolicy:
    channel_id: str

    def __post_init__(self) -> None:
        if not self.channel_id.strip():
            raise ValueError("Expected channel is required")

    def authorize(
        self, *, now: datetime, expires_at: datetime, observed_channel: str, privacy: str
    ) -> GateDecision:
        require_aware(now)
        require_aware(expires_at)
        # Use timestamps so repeated local times during a clock change compare correctly.
        if now.timestamp() >= expires_at.timestamp():
            return GateDecision.TOKEN_EXPIRED
        return self.check_resource(observed_channel, privacy)

    def check_resource(self, owner_channel: str, privacy: str) -> GateDecision:
        if owner_channel != self.channel_id:
            return GateDecision.CHANNEL_MISMATCH
        if privacy != "private":
            return GateDecision.PRIVACY_MISMATCH
        return GateDecision.ALLOWED

# Private-resource verification requires a read grant in addition to upload.
YOUTUBE_UPLOAD_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)


class OAuthUnavailable(Exception):
    """The existing OAuth grant could not be used."""


class GoogleOAuth:
    """Use an existing authorized-user file, with refresh in memory only."""

    @classmethod
    def from_token_file(cls, path, *, load=None, refresh_request=None, session_factory=None):
        try:
            if load is None:
                from google.oauth2.credentials import Credentials
                load = lambda filename, **_: Credentials.from_authorized_user_file(filename)
            if refresh_request is None:
                from google.auth.transport.requests import Request
                refresh_request = Request
            if session_factory is None:
                from requests import Session
                session_factory = Session
            credentials = load(str(path), scopes=YOUTUBE_UPLOAD_SCOPES)
            if set(credentials.scopes or ()) != set(YOUTUBE_UPLOAD_SCOPES):
                raise OAuthUnavailable
            return cls(credentials, refresh_request(), session_factory())
        except Exception:
            raise OAuthUnavailable("Existing Google authorization is unavailable") from None

    @classmethod
    def authorize_from_client_secret(cls, client_secret_path, token_path):
        """Run the one-time installed-app browser flow and create token_path.

        The client secret and resulting token are never returned or printed. The
        caller owns the explicit approval boundary and should use a protected
        configuration directory.
        """
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow
            flow = InstalledAppFlow.from_client_secrets_file(
                str(client_secret_path), list(YOUTUBE_UPLOAD_SCOPES)
            )
            credentials = flow.run_local_server(port=0, open_browser=True)
            if set(credentials.scopes or ()) != set(YOUTUBE_UPLOAD_SCOPES):
                raise OAuthUnavailable
            target = Path(token_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise OAuthUnavailable("OAuth token already exists; refusing overwrite")
            temporary = target.with_name("." + target.name + ".tmp")
            temporary.write_text(credentials.to_json(), encoding="utf-8")
            os.replace(temporary, target)
            return target
        except OAuthUnavailable:
            raise
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except UnboundLocalError:
                pass
            raise OAuthUnavailable("Browser OAuth authorization failed") from None

    def __init__(self, credentials, refresh_request, session):
        self._credentials = credentials
        self._refresh_request = refresh_request
        self._session = session
        self._refresh_required = False

    def request(self, method, url, *, headers=None, **kwargs):
        headers = dict(headers or {})
        try:
            if self._refresh_required:
                self._credentials.refresh(self._refresh_request)
                self._refresh_required = False
            self._credentials.before_request(self._refresh_request, method, url, headers)
            granted = self._credentials.granted_scopes
            if granted is not None and set(granted) != set(YOUTUBE_UPLOAD_SCOPES):
                raise OAuthUnavailable
        except Exception:
            raise OAuthUnavailable("Google authorization failed") from None
        # A credential refresh can precede a request. An HTTP error never
        # triggers automatic replay of a media request.
        response = self._session.request(method, url, headers=headers, timeout=60,
                                         allow_redirects=False, **kwargs)
        self._refresh_required = response.status_code == 401
        return response

    def close(self):
        self._session.close()
