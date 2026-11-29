from config import (
    OPA_URL, 
    CEPH_API_URL, 
    CEPH_USERNAME, 
    CEPH_PASSWORD, 
    S3_ACCESS_KEY, 
    S3_SECRET_KEY, 
    S3_REGION,
    S3_ZONES_CONFIG,
    RGW_ADMIN_ENDPOINT,
)
from .ceph import CephClient
from .opa import OPAClient
from .s3 import S3Client
from .rgw_admin import RGWAdminClient

rgw_admin_client = RGWAdminClient(RGW_ADMIN_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY, region_name=S3_REGION)
ceph_client = CephClient(CEPH_API_URL, CEPH_USERNAME, CEPH_PASSWORD, rgw_admin=rgw_admin_client)
opa_client = OPAClient(OPA_URL)

# S3 Clients for all configured zones
s3_clients = {
    zone: S3Client(endpoint, S3_ACCESS_KEY, S3_SECRET_KEY, region_name=S3_REGION)
    for zone, endpoint in S3_ZONES_CONFIG.items()
}
