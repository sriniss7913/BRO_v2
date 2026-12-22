"""Detached, SQLite-checkpointed multi-item batch worker for B.R.O. Pi Hub."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bro_state import BroStateDB  # noqa: E402


def _run_shell(cmd: str, cwd: str, timeout: int = 180) -> tuple[int, str]:
    """Execute a shell command and return (returncode, tail_output)."""
    if not cmd.strip():
        return 0, ""
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=cwd or str(ROOT_DIR),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        return proc.returncode, combined[-3500:]
    except subprocess.TimeoutExpired as exc:
        out = str(exc.stdout or "") + "\n" + str(exc.stderr or "")
        return 124, f"TIMEOUT after {timeout}s\n{out[-2000:]}"
    except Exception as exc:
        return 1, f"EXEC_ERROR: {exc}"


def _notify_hub(payload: dict) -> None:
    """Best-effort local HTTP notification to pi_agent so phone gets alerted immediately."""
    base = os.getenv("BRO_PI_LOCAL_URL", "http://127.0.0.1:8765").rstrip("/")
    url = f"{base}/internal/batch_notify"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as exc:
        print(f"[batch_worker] notify_hub failed: {exc}", flush=True)


def run_batch(batch_id: str, db_path: str | None = None) -> int:
    db = BroStateDB(Path(db_path) if db_path else ROOT_DIR / "bro_state.db")
    try:
        job = db.get_batch_job(batch_id)
        if not job:
            print(f"[batch_worker] Unknown batch_id={batch_id}", flush=True)
            return 2

        workdir = str(job.get("workdir") or "").strip() or str(ROOT_DIR)
        job_verify = str(job.get("verify_cmd") or "").strip()
        session_id = str(job.get("session_id") or "default")
        title = str(job.get("title") or batch_id)
        items = job.get("items") or []

        print(f"[batch_worker] Starting {batch_id} ({title}): {len(items)} items, workdir={workdir}", flush=True)

        for item in items:
            cur = db.get_batch_job(batch_id)
            if cur and cur.get("status") == "stopped":
                print(f"[batch_worker] Stopped by user before item {item['seq']}", flush=True)
                return 0

            if item.get("status") in ("done", "skipped"):
                continue

            item_id = int(item["id"])
            seq = int(item["seq"])
            it_title = str(item["title"])
            cmd = str(item["command"] or "").strip()
            it_verify = str(item.get("verify_cmd") or "").strip()
            max_attempts = 2
            last_out = ""
            last_err = ""
            ok = False

            for attempt in range(1, max_attempts + 1):
                db.update_batch_item(item_id, "running", attempt, last_out, "")
                print(f"[batch_worker] [{seq}/{len(items)}] {it_title} (attempt {attempt})", flush=True)
                rc, out = _run_shell(cmd, workdir, timeout=180)
                last_out = out
                if rc != 0:
                    last_err = f"cmd exited {rc}"
                    continue
                if it_verify:
                    vrc, vout = _run_shell(it_verify, workdir, timeout=120)
                    last_out = (out + "\n[verify]\n" + vout).strip()[-3500:]
                    if vrc != 0:
                        last_err = f"verify exited {vrc}"
                        continue
                ok = True
                last_err = ""
                break

            db.update_batch_item(
                item_id,
                "done" if ok else "failed",
                attempt,
                last_out,
                last_err,
            )
            counts = db.refresh_batch_job_counts(batch_id)
            print(
                f"[batch_worker] [{seq}/{len(items)}] -> {'done' if ok else 'failed'} "
                f"(done={counts['done']}, failed={counts['failed']})",
                flush=True,
            )

        final_verify_note = ""
        final_verify_ok = True
        if job_verify:
            print(f"[batch_worker] Running final verify: {job_verify}", flush=True)
            vrc, vout = _run_shell(job_verify, workdir, timeout=180)
            final_verify_ok = vrc == 0
            final_verify_note = f"\nFinal verify (`{job_verify}`): {'PASS' if final_verify_ok else f'FAIL (rc={vrc})'}"
            if not final_verify_ok and vout:
                final_verify_note += f"\n{vout[-600:]}"

        final_job = db.get_batch_job(batch_id) or {}
        if final_job.get("status") == "stopped":
            return 0

        counts = db.refresh_batch_job_counts(batch_id)
        failed_items = [i for i in (final_job.get("items") or []) if i.get("status") == "failed"]
        overall_ok = counts["failed"] == 0 and final_verify_ok
        final_status = "completed" if overall_ok else "failed"

        lines = [
            f"Batch job **{title}** (`{batch_id}`) {'completed' if overall_ok else 'finished with errors'}.",
            f"Progress: {counts['done']}/{counts['total']} done, {counts['failed']} failed.",
        ]
        if failed_items:
            lines.append("Failed items:")
            for fi in failed_items[:5]:
                lines.append(f"- #{fi['seq']} {fi['title']}: {fi.get('error') or 'failed'}")
        if final_verify_note:
            lines.append(final_verify_note.strip())

        summary = "\n".join(lines)
        db.finish_batch_job(batch_id, final_status, summary)
        _notify_hub(
            {
                "batch_id": batch_id,
                "session_id": session_id,
                "title": title,
                "ok": overall_ok,
                "status": final_status,
                "summary": summary,
            }
        )
        print(f"[batch_worker] Finished {batch_id}: {final_status}", flush=True)
        return 0 if overall_ok else 1
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a B.R.O. checkpointed batch job.")
    parser.add_argument("--batch-id", required=True, help="Batch job ID in bro_state.db")
    parser.add_argument("--db-path", default="", help="Optional path to bro_state.db")
    args = parser.parse_args()
    raise SystemExit(run_batch(args.batch_id, args.db_path or None))


if __name__ == "__main__":
    main()
