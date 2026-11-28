"""python -m examples.evaluation.run --workers 4"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import time

from examples.common import checked, cleanup, connect, parser, run_labels, save


def evaluate(environment, candidate, timeout):
    started = time.monotonic()
    record = {"id": candidate["id"], "environment_id": environment.id, "reward": 0}
    try:
        environment.write("/root/eval/candidate.py", candidate["code"])
        result = environment.exec("python3 grade.py candidate.py", cwd="/root/eval", timeout=timeout)
        record["execution"] = result
        if result.get("timed_out"):
            record["status"] = "timeout"
        else:
            try:
                grade = json.loads(result["stdout"])
                if (grade["total"] != 10 or not isinstance(grade["passed"], int)
                        or not 0 <= grade["passed"] <= grade["total"]):
                    raise ValueError("Invalid grade")
                record.update(status="passed" if result["exit_code"] == 0 and grade["passed"] == grade["total"] else "failed",
                              grade=grade)
                record["reward"] = int(record["status"] == "passed")
            except (ValueError, KeyError, TypeError):
                record["status"] = "execution_error"
    except Exception as exc:
        record.update(status="infrastructure_error", error=str(exc))
    record["duration_seconds"] = time.monotonic() - started
    return record


def main():
    p = parser("Fork a prepared baseline, grade candidates concurrently, save rewards and trajectories")
    p.add_argument("--candidates", type=Path, default=Path(__file__).with_name("candidates.jsonl"))
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeout", type=float, default=5)
    args = p.parse_args()
    candidates = [json.loads(line) for line in args.candidates.read_text().splitlines() if line.strip()]
    if args.workers < 1 or args.timeout <= 0 or not candidates:
        p.error("workers, timeout and candidate count must be positive")
    ids = [c["id"] for c in candidates]
    if len(set(ids)) != len(ids) or any(not isinstance(c["code"], str) for c in candidates):
        p.error("Candidates need unique ids and string code")
    labels = run_labels("evaluation")
    records = []
    with connect(args) as client:
        save(args.output / "run.json", {"labels": labels})
        try:
            source = client.create(name="eval-baseline", image=args.image, labels=labels,
                                   memory=0.5, disk=2, network_block_all=True, idle_timeout=300)
            checked(source, "mkdir -p /root/eval")
            source.upload(Path(__file__).with_name("grade.py"), "/root/eval/grade.py")
            # A stopped seed gives every fork the same flushed filesystem.
            checked(source, "sync")
            source.stop()
            with (args.output / "trajectories.jsonl").open("w") as log:
                # Bound allocated environments as well as concurrent commands.
                for offset in range(0, len(candidates), args.workers):
                    batch = candidates[offset:offset + args.workers]
                    forks = source.fork(len(batch), labels=labels)
                    try:
                        with ThreadPoolExecutor(max_workers=args.workers) as pool:
                            futures = [pool.submit(evaluate, e, c, args.timeout) for e, c in zip(forks, batch)]
                            for future in as_completed(futures):
                                record = future.result()
                                records.append(record)
                                log.write(json.dumps(record) + "\n")
                                log.flush()
                                print(f"{record['id']}: {record['status']} reward={record['reward']}")
                    finally:
                        for e in forks:
                            e.delete()
        finally:
            save(args.output / "summary.json", {
                "submitted": len(candidates), "completed": len(records),
                "successes": sum(r["reward"] for r in records),
                "infrastructure_errors": sum(r["status"] == "infrastructure_error" for r in records),
                "success_rate": sum(r["reward"] for r in records) / len(candidates),
                "note": "Deterministic demo candidates; this is not a model benchmark or training run.",
            })
            cleanup(client, labels)
    if any(r["status"] == "infrastructure_error" for r in records):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
