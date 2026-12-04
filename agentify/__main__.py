"""CLI:  python -m agentify serve|scan|approve|audit|call ..."""
import argparse, asyncio, json, pathlib, sys
from .core import Agentify, STATE_DIR


def main(argv=None):
    ap = argparse.ArgumentParser(prog="agentify", description="Make a legacy app agent-ready.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="Run the MCP server over stdio"); s.add_argument("manifest")
    sc = sub.add_parser("scan", help="Crawl a legacy app and draft a manifest")
    sc.add_argument("url"); sc.add_argument("--user"); sc.add_argument("--password"); sc.add_argument("-o", "--out")
    a = sub.add_parser("approve", help="Human approval for a destructive action"); a.add_argument("action_id")
    au = sub.add_parser("audit", help="Show the audit log"); au.add_argument("-n", type=int, default=20)
    c = sub.add_parser("call", help="Call one tool directly (debug)"); c.add_argument("manifest"); c.add_argument("tool"); c.add_argument("args", nargs="?", default="{}")
    ns = ap.parse_args(argv)

    if ns.cmd == "serve":
        from .server import serve
        asyncio.run(serve(Agentify.load(ns.manifest)))
    elif ns.cmd == "scan":
        from .scan import scan_to_yaml
        y = scan_to_yaml(ns.url, ns.user, ns.password)
        (pathlib.Path(ns.out).write_text(y, encoding="utf-8") and print(f"Draft written to {ns.out}")) if ns.out else print(y)
    elif ns.cmd == "approve":
        STATE_DIR.mkdir(exist_ok=True)
        p = STATE_DIR / "approvals.json"
        cur = set(json.loads(p.read_text())) if p.exists() else set()
        p.write_text(json.dumps(sorted(cur | {ns.action_id})))
        print(f"Approved action {ns.action_id}. The agent can now confirm it.")
    elif ns.cmd == "audit":
        p = STATE_DIR / "audit.jsonl"
        for line in (p.read_text(encoding="utf-8").splitlines()[-ns.n:] if p.exists() else []):
            r = json.loads(line)
            if not r.get("internal"):
                print(f"{r['ts']}  {r['tool']:<16} {r['risk']:<11} {r['status']:<22} {json.dumps(r['args'])}")
    elif ns.cmd == "call":
        print(json.dumps(Agentify.load(ns.manifest).run(ns.tool, json.loads(ns.args)), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
