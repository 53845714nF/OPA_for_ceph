from urllib.parse import quote

import requests
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials


class RGWAdminClient:
    """
    Minimal client for the RGW Admin Ops API (/admin/...), signed with the
    S3 credentials of the service user. The user needs the caps
    'buckets=read' and 'metadata=read'.
    """

    def __init__(self, endpoint_url: str, access_key: str, secret_key: str, region_name: str = "default"):
        self.endpoint_url = endpoint_url.rstrip("/")
        self.credentials = Credentials(access_key, secret_key)
        self.region_name = region_name

    def _get(self, path: str) -> dict:
        url = f"{self.endpoint_url}{path}"
        request = AWSRequest(method="GET", url=url)
        S3SigV4Auth(self.credentials, "s3", self.region_name).add_auth(request)
        response = requests.get(url, headers=dict(request.headers), timeout=5)
        response.raise_for_status()
        return response.json()

    def get_bucket_sync_policy(self, bucket_name: str) -> dict:
        """Returns the bucket-level multisite sync policy ({'groups': [...]})."""
        bucket = self._get(f"/admin/bucket?bucket={quote(bucket_name, safe='')}")
        instance_key = quote(f"{bucket_name}:{bucket['id']}", safe="")
        meta = self._get(f"/admin/metadata/bucket.instance?key={instance_key}")
        return meta.get("data", {}).get("bucket_info", {}).get("sync_policy") or {}

    def is_bucket_sync_enabled(self, bucket_name: str) -> bool:
        groups = self.get_bucket_sync_policy(bucket_name).get("groups", [])
        return any(group.get("status") == "enabled" for group in groups)
