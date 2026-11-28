"""Guest-side deterministic functional grader (not an adversarial judge)."""
import importlib.util
import json
import sys

CASES = [(0, False), (1, False), (2, True), (3, True), (4, False),
         (9, False), (17, True), (25, False), (49, False), (97, True)]


def grade(path):
    spec = importlib.util.spec_from_file_location("candidate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    results = [{"input": n, "expected": expected, "passed": module.is_prime(n) is expected}
               for n, expected in CASES]
    return {"passed": sum(r["passed"] for r in results), "total": len(results), "cases": results}


if __name__ == "__main__":
    result = grade(sys.argv[1])
    print(json.dumps(result))
    sys.exit(0 if result["passed"] == result["total"] else 1)
