#!/usr/bin/env bash
# Testdaten der Messläufe auf Ceph-Ebene aufräumen (per SSH + cephadm shell + radosgw-admin)
#
# Pro Zone, jeweils nur für Schlüssel mit Präfix $PREFIX (Pflicht, z. B. "t1_") (Messläufe und Aufwärm-Uploads):
#   1. Objekte löschen (alle Buckets, auch Versionen)
#   2. abgebrochene Multipart-Uploads abbrechen (deren Teile belegen Platz,
#      tauchen aber in keiner Objektliste auf)
#   3. Garbage Collection sofort abarbeiten (gc process --include-all), statt
#      ca. 2 h (rgw_gc_obj_min_wait) zu warten; betrifft die ganze Zone
#   4. Rohbelegung laut "ceph df" vorher/nachher ausgeben
# Andere Objekte werden nicht angefasst. Standard ist ein Probelauf; gelöscht wird erst mit --yes.
#
#   ./cleanup_ceph.sh            # nur anzeigen
#   ./cleanup_ceph.sh --yes      # aufräumen
#
# Anpassbar per Umgebung:
#   CEPH_HOST_A=root@192.168.178.166  RGW_ENDPOINT_A=http://192.168.178.166:80
#   CEPH_HOST_B=root@192.168.178.170  RGW_ENDPOINT_B=http://192.168.178.170:80
#   PREFIX=<pflicht>  WAIT=30  S3_REGION=default  SKIP_GC=0  SKIP_MULTIPART=0
#   PARALLEL=16  (gleichzeitige "radosgw-admin object rm" je Zone)
#
# Pro Zone wird nur EINE cephadm shell gestartet; darin erledigt ein Python-Skript alles.
# Für die Multipart-Uploads (nur per S3-API abbrechbar) nimmt es die S3-Schlüssel des
# jeweiligen Bucket-Besitzers aus "radosgw-admin user info" – lokal sind keine nötig.

set -euo pipefail

CEPH_HOST_A="${CEPH_HOST_A:-root@ceph1}"
CEPH_HOST_B="${CEPH_HOST_B:-root@ceph2}"
RGW_ENDPOINT_A="${RGW_ENDPOINT_A:-http://192.168.178.166:80}"
RGW_ENDPOINT_B="${RGW_ENDPOINT_B:-http://192.168.178.170:80}"
PREFIX="${PREFIX:-}"
WAIT="${WAIT:-30}"
S3_REGION="${S3_REGION:-default}"
SKIP_GC="${SKIP_GC:-0}"
SKIP_MULTIPART="${SKIP_MULTIPART:-0}"
PARALLEL="${PARALLEL:-16}"
REALLY=0

case "${1:-}" in
  --yes) REALLY=1 ;;
  "") ;;
  -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
  *) echo "Unbekannte Option: $1 (nur --yes)" >&2; exit 2 ;;
esac

if [[ ! "$PREFIX" =~ ^[A-Za-z0-9_.-]{3,}$ ]]; then
  echo "PREFIX muss mindestens 3 Zeichen aus [A-Za-z0-9_.-] haben (Schutz vor versehentlichem Löschen)" >&2
  exit 2
fi

# Läuft im Ceph-Container der jeweiligen Zone
read -r -d '' REMOTE_PY <<'PYEOF' || true
import datetime, hashlib, hmac, json, subprocess, sys
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

prefix, really, endpoint, region, skip_gc, skip_mp = (
    sys.argv[1], sys.argv[2] == "1", sys.argv[3].rstrip("/"), sys.argv[4],
    sys.argv[5] == "1", sys.argv[6] == "1")
parallel = int(sys.argv[7]) if len(sys.argv) > 7 else 1
errors = 0


def rgw(*args):
    r = subprocess.run(["radosgw-admin", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"radosgw-admin {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout


def raw_usage():
    try:
        r = subprocess.run(["ceph", "df", "-f", "json"], capture_output=True, text=True, timeout=60)
        s = json.loads(r.stdout)["stats"]
        return f"{s['total_used_raw_ratio'] * 100:.1f} % ({s['total_used_raw_bytes'] / 2**30:.1f} GiB belegt)"
    except Exception as e:  # nur Anzeige
        return f"unbekannt ({e})"


def gc_count():
    try:
        return len(json.loads(rgw("gc", "list", "--include-all")))
    except (RuntimeError, ValueError):
        return -1


# ---- minimale S3-SigV4-Signatur (nur Standardbibliothek) ----
def _q(s, safe="-_.~"):
    return urllib.parse.quote(s, safe=safe)


def s3_request(method, bucket, key, query, access, secret, amzdate=None):
    u = urllib.parse.urlsplit(endpoint)
    default_port = {"http": 80, "https": 443}.get(u.scheme)
    host = u.hostname if u.port in (None, default_port) else f"{u.hostname}:{u.port}"
    amzdate = amzdate or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    day = amzdate[:8]
    path = "/" + _q(bucket) + ("/" + _q(key, safe="-_.~/") if key else "")
    cq = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(query.items()))
    payload = "UNSIGNED-PAYLOAD"
    headers = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": amzdate}
    signed = ";".join(sorted(headers))
    canon = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
    creq = "\n".join([method, path, cq, canon, signed, payload])
    scope = f"{day}/{region}/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, hashlib.sha256(creq.encode()).hexdigest()])
    k = ("AWS4" + secret).encode()
    for part in (day, region, "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
                                f"SignedHeaders={signed}, Signature={sig}")
    url = endpoint + path + ("?" + cq if cq else "")
    return url, headers


def s3(method, bucket, key, query, creds):
    url, headers = s3_request(method, bucket, key, query, *creds)
    req = urllib.request.Request(url, method=method, headers={k.title(): v for k, v in headers.items()})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


_creds = {}
def owner_creds(bucket):
    owner = json.loads(rgw("bucket", "stats", f"--bucket={bucket}"))["owner"]
    if owner not in _creds:
        keys = json.loads(rgw("user", "info", f"--uid={owner}")).get("keys", [])
        _creds[owner] = (keys[0]["access_key"], keys[0]["secret_key"]) if keys else None
    return owner, _creds[owner]


def list_multipart(bucket, creds):
    uploads, marker = [], {}
    while True:
        root = ET.fromstring(s3("GET", bucket, "", {"uploads": "", "prefix": prefix, **marker}, creds))
        for u in root.findall("{*}Upload"):
            uploads.append((u.findtext("{*}Key"), u.findtext("{*}UploadId")))
        if root.findtext("{*}IsTruncated") != "true":
            return uploads
        marker = {"key-marker": root.findtext("{*}NextKeyMarker") or "",
                  "upload-id-marker": root.findtext("{*}NextUploadIdMarker") or ""}


def show(bucket, what, names):
    print(f"  {bucket}: {len(names)} {what}")
    for n in names[:5]:
        print(f"    {n}")
    if len(names) > 5:
        print(f"    ... und {len(names) - 5} weitere")


print(f"  Rohbelegung vorher: {raw_usage()}")
found_obj = found_mp = 0

for bucket in json.loads(rgw("bucket", "list")):
    # 1. Objekte
    try:
        entries = json.loads(rgw("bucket", "list", f"--bucket={bucket}",
                                 "--max-entries=1000000", "--allow-unordered"))
    except (RuntimeError, ValueError) as e:
        print(f"  {bucket}: Auflisten fehlgeschlagen: {e}")
        errors += 1
        entries = []
    hits = [e for e in entries if isinstance(e, dict) and e.get("name", "").startswith(prefix)]
    if hits:
        show(bucket, "Testobjekte", [e["name"] for e in hits])
        found_obj += len(hits)
        if really:
            def remove(e, bucket=bucket):
                args = ["object", "rm", f"--bucket={bucket}", f"--object={e['name']}"]
                if e.get("instance"):
                    args.append(f"--object-version={e['instance']}")
                try:
                    rgw(*args)
                    return 0
                except RuntimeError as err:
                    print(f"    FEHLER {e['name']}: {err}")
                    return 1
            with ThreadPoolExecutor(parallel) as executor:
                errors += sum(executor.map(remove, hits))

    # 2. Abgebrochene Multipart-Uploads
    if skip_mp:
        continue
    try:
        owner, creds = owner_creds(bucket)
        if creds is None:
            print(f"  {bucket}: Besitzer '{owner}' hat keine S3-Schlüssel, Multipart übersprungen")
            continue
        uploads = list_multipart(bucket, creds)
    except (RuntimeError, ValueError, KeyError, urllib.error.URLError, ET.ParseError) as e:
        print(f"  {bucket}: Multipart-Uploads nicht abfragbar: {e}")
        errors += 1
        continue
    if uploads:
        show(bucket, "offene Multipart-Uploads", [f"{k} (uploadId {u[:16]}...)" for k, u in uploads])
        found_mp += len(uploads)
        if really:
            for k, u in uploads:
                try:
                    s3("DELETE", bucket, k, {"uploadId": u}, creds)
                except urllib.error.URLError as err:
                    print(f"    FEHLER Abbruch {k}: {err}")
                    errors += 1

if found_obj == 0 and found_mp == 0:
    print("  keine Testobjekte und keine offenen Multipart-Uploads gefunden")

# 3. Garbage Collection (betrifft alle gelöschten Objekte der Zone, nicht nur $PREFIX)
if not skip_gc:
    n = gc_count()
    print(f"  GC-Warteschlange: {n if n >= 0 else 'unbekannt'} Einträge")
    if really:
        print("  Arbeite GC ab (kann bei vielen GB einige Minuten dauern) ...")
        try:
            rgw("gc", "process", "--include-all")
            print(f"  GC-Warteschlange danach: {gc_count()} Einträge")
        except RuntimeError as err:
            print(f"  FEHLER gc process: {err}")
            errors += 1

# 4. Belegung
if really:
    print(f"  Rohbelegung nachher: {raw_usage()} "
          "(BlueStore gibt Platz verzögert frei, ggf. in ein paar Minuten erneut prüfen)")
print(f"ERGEBNIS objekte={found_obj} multipart={found_mp} fehler={errors}")
sys.exit(1 if errors else 0)
PYEOF

B64=$(printf '%s' "$REMOTE_PY" | base64 -w0)

run_zone() {  # $1 = Name, $2 = SSH-Ziel, $3 = RGW-Endpunkt
  echo
  echo "=== Zone $1 ($2, RGW $3) ==="
  ssh -o BatchMode=yes "$2" \
    "cephadm shell -- bash -c 'echo $B64 | base64 -d > /tmp/evalkit_cleanup.py && python3 /tmp/evalkit_cleanup.py $PREFIX $REALLY $3 $S3_REGION $SKIP_GC $SKIP_MULTIPART $PARALLEL'" \
    2> >(grep -v -E '^(Inferring|Using ceph image|Using recent ceph image)' >&2)
}

if [[ $REALLY -eq 1 ]]; then
  echo "RÄUME AUF: Präfix '$PREFIX' in beiden Zonen (Objekte, Multipart, GC)"
else
  echo "PROBELAUF – es wird nichts gelöscht (mit --yes aufräumen)"
fi

rc=0
run_zone A "$CEPH_HOST_A" "$RGW_ENDPOINT_A" || rc=1
if [[ $REALLY -eq 1 && $WAIT -gt 0 ]]; then
  echo
  echo "Warte $WAIT s, damit Löschungen nach Zone B replizieren ..."
  sleep "$WAIT"
fi
run_zone B "$CEPH_HOST_B" "$RGW_ENDPOINT_B" || rc=1

echo
if [[ $REALLY -eq 1 ]]; then
  echo "Fertig. Zur Kontrolle ohne --yes erneut ausführen, beide Zonen sollten leer sein."
fi
exit $rc
