import argparse
import json
import sqlite3


EXPECTED_COLUMNS = {
    "request_id",
    "state",
    "result",
    "created_at",
    "updated_at",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("--exercise-replay", action="store_true")
    parser.add_argument("--include-sample-id", action="store_true")
    args = parser.parse_args()

    uri = "file:" + args.database.replace("\\", "/") + "?mode=ro"
    source = sqlite3.connect(uri, uri=True)
    try:
        integrity = source.execute("PRAGMA integrity_check").fetchone()[0]
        journal_mode = source.execute("PRAGMA journal_mode").fetchone()[0]
        columns = {
            row[1] for row in source.execute("PRAGMA table_info(order_requests)")
        }
        rows = source.execute("SELECT COUNT(*) FROM order_requests").fetchone()[0]
        distinct_rows = source.execute(
            "SELECT COUNT(DISTINCT request_id) FROM order_requests"
        ).fetchone()[0]
        terminal_rows = source.execute(
            "SELECT COUNT(*) FROM order_requests WHERE state IN ('DONE','FAILED','SENDING')"
        ).fetchone()[0]
        sample_id = None
        if args.include_sample_id:
            sample = source.execute(
                "SELECT request_id FROM order_requests "
                "WHERE state IN ('DONE','FAILED','SENDING') "
                "ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            sample_id = sample[0] if sample else None

        replay_exercised = False
        if args.exercise_replay:
            memory = sqlite3.connect(":memory:")
            try:
                source.backup(memory)
                probe = "__testgo_v15r5_inplace_dedup_offline_replay_probe__"
                memory.execute(
                    "INSERT INTO order_requests "
                    "(request_id,state,result,created_at,updated_at) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET "
                    "state=excluded.state,result=excluded.result,updated_at=excluded.updated_at",
                    (probe, "DONE", '{"success":true}', 1.0, 1.0),
                )
                memory.execute(
                    "INSERT INTO order_requests "
                    "(request_id,state,result,created_at,updated_at) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET "
                    "state=excluded.state,result=excluded.result,updated_at=excluded.updated_at",
                    (probe, "DONE", '{"success":true}', 2.0, 2.0),
                )
                replay_exercised = (
                    memory.execute(
                        "SELECT COUNT(*) FROM order_requests WHERE request_id=?",
                        (probe,),
                    ).fetchone()[0]
                    == 1
                )
            finally:
                memory.close()

        result = {
            "integrity": integrity,
            "journal_mode": journal_mode,
            "columns": sorted(columns),
            "schema_ok": columns == EXPECTED_COLUMNS,
            "rows": rows,
            "distinct_request_ids": distinct_rows,
            "unique_request_ids": rows == distinct_rows,
            "terminal_rows": terminal_rows,
            "replay_exercised": replay_exercised,
        }
        if args.include_sample_id:
            result["sample_request_id"] = sample_id
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    finally:
        source.close()


if __name__ == "__main__":
    main()
