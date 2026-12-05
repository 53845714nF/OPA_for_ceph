"""Direkter S3-Zugriff auf die RGWs der Zonen (am Decision Service vorbei)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from time import monotonic

# Third party Modules
from boto3 import client as boto3_client
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from requests import RequestException, get

# Own Module
from .log import log

MB = 1024 * 1024
CHUNK_SIZE = 8 * MB
# Alles, was ein boto3-Aufruf bei Server- oder Verbindungsproblemen werfen kann
S3_ERRORS = (ClientError, BotoCoreError)


def s3_client(endpoint: str, access_key: str, secret_key: str, region: str):
    """boto3-Client für einen RGW; ohne eigene Wiederholungen und mit kurzen Timeouts."""
    configuration = Config(
        retries={"max_attempts": 1, "mode": "standard"},  # Wiederholungen steuert der Aufrufer
        connect_timeout=2,
        read_timeout=30,
        s3={"addressing_style": "path"},
    )
    return boto3_client(
        "s3", endpoint_url=endpoint, aws_access_key_id=access_key,
        aws_secret_access_key=secret_key, region_name=region, config=configuration,
    )


def rgw_reachable(endpoint: str) -> bool:
    """True, sobald der RGW überhaupt mit HTTP antwortet (auch 403/404)."""
    try:
        get(endpoint, timeout=(1, 2))
        return True
    except RequestException:
        return False


def sha256_of_object(client,
                     bucket: str,
                     key: str,
                     version_id: str | None = None) -> str:
    """Lädt das Objekt (optional eine bestimmte Version) und gibt seinen SHA-256 zurück."""

    version = {"VersionId": version_id} if version_id else {}
    body = client.get_object(Bucket=bucket, Key=key, **version)["Body"]
    hasher = sha256()
    for chunk in iter(lambda: body.read(CHUNK_SIZE), b""):
        hasher.update(chunk)
    return hasher.hexdigest()


def object_exists(client, bucket: str, key: str) -> bool:
    """True, wenn das Objekt existiert. 404 und Verbindungsfehler gelten als (noch) nicht da."""
    try:
        client.head_object(Bucket=bucket, Key=key)
        return True
    except S3_ERRORS:
        return False


def bucket_exists(client, name: str) -> bool:
    """True, wenn der Bucket existiert. 404 und Verbindungsfehler gelten als nicht vorhanden."""
    try:
        client.head_bucket(Bucket=name)
        return True
    except S3_ERRORS:
        return False


def object_versions(client,
                    bucket: str,
                    key: str,
                    with_hashes: bool = True) -> list[dict] | None:
    """
    Alle Versionen eines Schlüssels, neueste zuerst: version_id, is_latest, last_modified, size,
    optional sha256. None, wenn die Zone nicht abfragbar ist.
    """

    try:
        response = client.list_object_versions(Bucket=bucket, Prefix=key)
        versions = [{"version_id": version["VersionId"], "is_latest": version["IsLatest"],
                     "last_modified": version["LastModified"].isoformat(), "size": version["Size"]}
                    for version in response.get("Versions", []) if version["Key"] == key]
        if with_hashes:
            for version in versions:
                version["sha256"] = sha256_of_object(client, bucket, key, version["version_id"])
        return sorted(versions, key=lambda version: version["last_modified"], reverse=True)
    except S3_ERRORS:
        return None


def open_multipart_uploads(client, bucket: str, prefix: str) -> int | None:
    """Anzahl begonnener, nie abgeschlossener Multipart-Uploads mit Präfix; None bei Fehler."""
    try:
        count, markers = 0, {}
        while True:
            response = client.list_multipart_uploads(Bucket=bucket, Prefix=prefix, **markers)
            count += len(response.get("Uploads", []))
            if not response.get("IsTruncated"):
                return count
            markers = {"KeyMarker": response.get("NextKeyMarker", ""),
                       "UploadIdMarker": response.get("NextUploadIdMarker", "")}
    except S3_ERRORS:
        return None


def remove_existing(clients: dict, pending: dict[str, set], workers: int = 16) -> None:
    """Entfernt aus pending[zone] alle (bucket, key), die in der Zone bereits vorhanden sind."""
    with ThreadPoolExecutor(workers) as executor:
        for zone, objects in pending.items():
            client = clients[zone]
            object_list = list(objects)
            exists = executor.map(lambda bucket_and_key, client=client: object_exists(client, *bucket_and_key),
                                  object_list)
            for bucket_and_key, present in zip(object_list, exists):
                if present:
                    objects.discard(bucket_and_key)


def create_bucket(client, name: str) -> dict:
    """
    Legt einen Bucket an (Metadaten-Operation, geht über die Master-Zone).
    Rückgabe: {"ok": bool, "error": str, "duration": s}
    """
    started_at = monotonic()
    try:
        client.create_bucket(Bucket=name)
        result = {"ok": True, "error": ""}
    except ClientError as error:
        result = _check_bucket_after_error(
            client, name, f"{error.response['Error'].get('Code')}: {error.response['Error'].get('Message', '')}")
    except BotoCoreError as error:
        result = _check_bucket_after_error(client, name, f"{type(error).__name__}: {error}")
    result["duration"] = round(monotonic() - started_at, 3)
    return result


def _check_bucket_after_error(client, name: str, message: str) -> dict:
    """
    RGW antwortet System-Usern teils mit Fehler, obwohl der Bucket angelegt wurde
    (vgl. Decision Service, clients/s3.py) -> prüfen, ob er tatsächlich vorhanden ist.
    """
    try:
        client.head_bucket(Bucket=name)
        return {"ok": True, "error": f"angelegt trotz Antwort {message}"[:200]}
    except S3_ERRORS:
        return {"ok": False, "error": message[:200]}


def delete_bucket(client, name: str) -> None:
    """Löscht einen (leeren) Test-Bucket; Fehler werden nur gemeldet."""
    try:
        client.delete_bucket(Bucket=name)
    except S3_ERRORS as error:
        log(f"  Hinweis: Test-Bucket {name} nicht gelöscht ({error}); bitte von Hand entfernen")
