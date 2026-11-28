"""python -m examples.data_analysis.run [--csv your.csv]"""
from pathlib import Path

from examples.common import agent, checked, cleanup, connect, parser, run_labels, save


def main():
    p = parser("Upload CSV, compute revenue totals in a sandbox, download an HTML chart and CSV")
    p.add_argument("--csv", type=Path, default=Path(__file__).with_name("sales.csv"))
    p.add_argument("--agent", action="store_true", help="Ask a model to write and run the analysis instead of using the bundled program")
    args = p.parse_args()
    if not args.csv.is_file():
        p.error(f"CSV not found: {args.csv}")
    labels = run_labels("data-analysis")
    with connect(args) as client:
        save(args.output / "run.json", {"labels": labels, "mode": "agent" if args.agent else "deterministic"})
        try:
            e = client.create(name="csv-analysis", image=args.image, labels=labels,
                              cpu=1, memory=0.5, disk=2, network_block_all=True, idle_timeout=300)
            checked(e, "mkdir -p /root/work")
            e.upload(args.csv, "/root/work/input.csv")
            if args.agent:
                summary = agent(e, "Write a concise Python program under 100 lines. Read /root/work/input.csv using Python's standard library. "
                                "Sum revenue by category with decimal arithmetic. Create /root/work/output/ "
                                "containing summary.json (rows, total_revenue, by_category), "
                                "totals.csv (category,revenue), and a self-contained report.html with a simple HTML bar chart. "
                                "Use only local input; networking is disabled. Execute and check your program.",
                                args.output / "trajectory.jsonl", cwd="/root/work")
                save(args.output / "execution.json", {"agent_summary": summary})
            else:
                e.upload(Path(__file__).with_name("analyze.py"), "/root/work/analyze.py")
                result = checked(e, "python3 analyze.py input.csv output", cwd="/root/work")
                save(args.output / "execution.json", result)
            for name in ("summary.json", "totals.csv", "report.html"):
                e.download(f"/root/work/output/{name}", args.output / name)
            print(f"Downloaded report, totals and summary to {args.output}")
        finally:
            cleanup(client, labels)


if __name__ == "__main__":
    main()
