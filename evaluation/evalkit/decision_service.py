"""
Client für den Decision Service (OPA for Ceph) – thread-sicher, für mehrere parallele Uploads.

  decision_service = DecisionService("http://localhost:8000", "curator", "...")
  response = decision_service.upload_bytes(data, key, "raw_primary", "T1-Messskript", timeout=(120, 900))
  response = decision_service.read(bucket, key, timeout=(5, 60))

Der JWT wird bei Bedarf automatisch erneuert (ensure_token); nach einem HTTP 401
kann der Aufrufer relogin() verwenden und die Anfrage wiederholen.
"""

from __future__ import annotations

import time
from base64 import urlsafe_b64decode
from binascii import Error as Base64Error
from io import BytesIO
from json import loads as json_loads
from threading import Lock

# Third party Modules
from requests import Response, get, post

try:  # Streaming-Upload, damit große Objekte nicht doppelt im RAM liegen
    from requests_toolbelt.multipart.encoder import MultipartEncoder
except ImportError:  # pragma: no cover
    MultipartEncoder = None

# Own Module
from .log import log  # pylint: disable=wrong-import-position  # nach dem optionalen Import oben


def jwt_expiry(token: str) -> float | None:
    """Liest den exp-Claim (Unix-Zeit) ohne Signaturprüfung; None, falls nicht lesbar."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        expiry = json_loads(urlsafe_b64decode(payload)).get("exp")
        return float(expiry) if expiry is not None else None
    except (IndexError, ValueError, Base64Error):
        return None


class DecisionService:
    """Angemeldeter Client für Upload und Lesen; erneuert den JWT selbstständig."""

    def __init__(self,
                 url: str,
                 user: str,
                 password: str,
                 *,
                 refresh_margin: float = 300,
                 fallback_lifetime: float = 600,
                 accession_prefix: str = "T1"):
        """
        refresh_margin:    Token erneuern, wenn er in weniger als so vielen Sekunden abläuft.
                           Muss größer sein als der längste Upload, weil der Server den Token
                           erst nach dem Einlesen des Bodys prüft.
        fallback_lifetime: Erneuerungsintervall, falls der Token keinen exp-Claim hat.
        accession_prefix:  Präfix für das Feld accessionIdentifier (<präfix>-<key>).
        """
        self.url = url.rstrip("/")
        self.user, self.password = user, password
        self.refresh_margin, self.fallback_lifetime = refresh_margin, fallback_lifetime
        self.accession_prefix = accession_prefix
        self.headers: dict[str, str] = {}
        self.expires_at = 0.0  # Unix-Zeit
        self._lock = Lock()
        self.relogin()

    # ---- Anmeldung ------------------------------------------------------- #

    def _login(self) -> None:
        """Meldet sich an und merkt sich Token und Ablaufzeit (Aufrufer hält das Lock)."""
        response = post(f"{self.url}/login",
                        data={"username": self.user, "password": self.password}, timeout=30)
        response.raise_for_status()
        token = response.json()["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}
        expiry = jwt_expiry(token)
        self.expires_at = expiry if expiry is not None else time.time() + self.fallback_lifetime
        remaining = self.expires_at - time.time()
        log(f"Angemeldet als '{self.user}' (Rolle: {response.json().get('role')}), "
            f"Token gültig noch {remaining / 60:.1f} min{'' if expiry else ' (kein exp, geschätzt)'}")

    def relogin(self) -> None:
        """Meldet sich neu an (z. B. nach HTTP 401)."""
        with self._lock:
            self._login()

    def ensure_token(self) -> None:
        """Meldet sich neu an, wenn der Token in weniger als refresh_margin s abläuft."""
        with self._lock:
            if time.time() > self.expires_at - self.refresh_margin:
                log("  Token läuft bald ab, melde neu an ...")
                self._login()

    # ---- Anfragen -------------------------------------------------------- #

    def upload_bytes(self,
                     data: bytes,
                     key: str,
                     category: str,
                     author: str,
                     timeout) -> Response:
        """POST /upload-data. timeout = (connect/senden, lesen) in s."""
        self.ensure_token()
        fields = {"category": category,
                  "author": author,
                  "accessionIdentifier": f"{self.accession_prefix}-{key}"}

        if MultipartEncoder is not None:
            encoder = MultipartEncoder(fields={**fields, "file": (key, BytesIO(data), "application/octet-stream")})
            headers = {**self.headers, "Content-Type": encoder.content_type}
            return post(f"{self.url}/upload-data", data=encoder, headers=headers, timeout=timeout)
        return post(f"{self.url}/upload-data", data=fields,
                    files={"file": (key, data, "application/octet-stream")},
                    headers=dict(self.headers), timeout=timeout)

    def read(self,
             bucket: str,
             key: str,
             timeout) -> Response:
        """GET /artifacts/<bucket>/<key>/content (der DS probiert dabei alle Zonen)."""
        self.ensure_token()
        return get(f"{self.url}/artifacts/{bucket}/{key}/content",
                   headers=dict(self.headers), timeout=timeout)
