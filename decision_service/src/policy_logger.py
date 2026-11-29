import uuid
from datetime import datetime, timezone

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from config import DATABASE_URL

# Gemeinsame Postgres-DB: Der Service hält so keinen
# eigenen Zustand und kann mit mehreren Replicas betrieben werden.
pool = ConnectionPool(
    DATABASE_URL,
    min_size=1,
    max_size=10,
    open=False,
    kwargs={"row_factory": dict_row},
)


def open_db(timeout: float = 60.0):
    """Opens the connection pool and makes sure the schema exists."""
    pool.open(wait=True, timeout=timeout)
    init_db()


def close_db():
    pool.close()


def init_db():
    with pool.connection() as conn:
        # Mehrere Replicas starten ggf. gleichzeitig: parallele CREATE ... IF NOT EXISTS
        # können in Postgres trotzdem kollidieren. Die Advisory-Lock (bis Commit) serialisiert das.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('policy_decisions_schema'))")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS policy_decisions (
                id BIGSERIAL PRIMARY KEY,
                decision_id TEXT UNIQUE,
                timestamp TEXT NOT NULL,
                path TEXT,
                action TEXT,
                username TEXT,
                role TEXT,
                category TEXT,
                bucket TEXT,
                key TEXT,
                allowed BOOLEAN NOT NULL,
                allow_replication BOOLEAN NOT NULL DEFAULT FALSE,
                target_zones JSONB NOT NULL DEFAULT '[]',
                violations JSONB NOT NULL DEFAULT '[]',
                eval_duration_us DOUBLE PRECISION NOT NULL DEFAULT 0,
                raw_input JSONB,
                raw_result JSONB,
                source TEXT DEFAULT 'opa_native',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_decisions_timestamp ON policy_decisions(timestamp DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_decisions_action ON policy_decisions(action)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_decisions_role ON policy_decisions(role)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_decisions_allowed ON policy_decisions(allowed)")


def record_decision(
    decision_id: str | None,
    timestamp: str | None,
    path: str | None,
    input_data: dict,
    result_data: dict,
    metrics: dict | None = None,
    source: str = "opa_native"
):
    if not decision_id:
        decision_id = str(uuid.uuid4())

    if not timestamp:
        timestamp = datetime.now(timezone.utc).isoformat()

    metrics = metrics or {}
    eval_duration_ns = metrics.get("timer_rego_query_eval_ns", 0)
    eval_duration_us = round(eval_duration_ns / 1000.0, 2) if eval_duration_ns else 0.0

    raw_action = input_data.get("action", "")
    target_bucket = input_data.get("target_bucket", "")
    promote_flag = input_data.get("promote_to_master", False)

    if promote_flag or raw_action == "promote" or (raw_action in ["modify", "edit"] and target_bucket in ["curated-master", "curated_master"]):
        action = "promote"
    elif raw_action in ["delete", "modify", "edit", "rename"]:
        action = raw_action
    elif "category" in input_data:
        action = "upload"
    else:
        action = raw_action or "evaluate"

    username = input_data.get("user") or input_data.get("username") or input_data.get("author") or "N/A"
    role = input_data.get("role", "N/A")
    category = input_data.get("category", "N/A")
    bucket = input_data.get("bucket") or target_bucket or "N/A"
    key = input_data.get("key") or input_data.get("new_key") or input_data.get("old_key") or "N/A"

    violations = result_data.get("violations", [])
    if isinstance(violations, set):
        violations = list(violations)

    allowed = bool(result_data.get("allow", False) or result_data.get("allow_modify", False) or result_data.get("allow_delete", False) or result_data.get("allow_promote", False))
    if len(violations) > 0:
        allowed = False

    allow_replication = bool(result_data.get("allow_replication", False))
    target_zones = result_data.get("target_zones", [])

    try:
        with pool.connection() as conn:
            conn.execute("""
                INSERT INTO policy_decisions (
                    decision_id, timestamp, path, action, username, role, category,
                    bucket, key, allowed, allow_replication, target_zones, violations,
                    eval_duration_us, raw_input, raw_result, source
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (decision_id) DO UPDATE SET
                    raw_result = excluded.raw_result,
                    allowed = excluded.allowed,
                    violations = excluded.violations
            """, (
                decision_id,
                timestamp,
                path,
                action,
                username,
                role,
                category,
                bucket,
                key,
                allowed,
                allow_replication,
                Jsonb(target_zones),
                Jsonb(violations),
                eval_duration_us,
                Jsonb(input_data),
                Jsonb(result_data),
                source
            ))
    except Exception as e:
        print(f"[PolicyLogger] Error recording decision: {e}")


def get_policy_decisions(
    limit: int = 50,
    offset: int = 0,
    search: str = "",
    status: str = "",
    action: str = ""
):
    where = "WHERE TRUE"
    params = []

    if status.lower() == "allowed":
        where += " AND allowed"
    elif status.lower() == "denied":
        where += " AND NOT allowed"

    if action:
        where += " AND LOWER(action) = LOWER(%s)"
        params.append(action)

    if search:
        search_pattern = f"%{search}%"
        where += " AND (username ILIKE %s OR bucket ILIKE %s OR key ILIKE %s OR category ILIKE %s OR decision_id ILIKE %s)"
        params.extend([search_pattern] * 5)

    with pool.connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM policy_decisions {where}", params).fetchone()["n"]
        rows = conn.execute(
            f"SELECT * FROM policy_decisions {where} ORDER BY id DESC LIMIT %s OFFSET %s",
            [*params, limit, offset],
        ).fetchall()

    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "decision_id": r["decision_id"],
            "timestamp": r["timestamp"],
            "path": r["path"],
            "action": r["action"],
            "username": r["username"],
            "role": r["role"],
            "category": r["category"],
            "bucket": r["bucket"],
            "key": r["key"],
            "allowed": r["allowed"],
            "allow_replication": r["allow_replication"],
            "target_zones": r["target_zones"] or [],
            "violations": r["violations"] or [],
            "eval_duration_us": r["eval_duration_us"],
            "raw_input": r["raw_input"] or {},
            "raw_result": r["raw_result"] or {},
            "source": r["source"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        })

    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset
    }


def get_policy_stats():
    with pool.connection() as conn:
        row = conn.execute("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE allowed) AS allowed,
                COUNT(*) FILTER (WHERE NOT allowed) AS denied,
                COUNT(*) FILTER (WHERE allow_replication) AS replications
            FROM policy_decisions
        """).fetchone()

    return {
        "total_evaluations": row["total"],
        "allowed_count": row["allowed"],
        "denied_count": row["denied"],
        "replications_count": row["replications"]
    }
