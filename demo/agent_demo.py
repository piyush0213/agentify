"""End-to-end demo over real MCP (stdio): an agent restocks a mechanic and cancels a stale order.

Starts the legacy app, launches `python -m agentify serve` as an MCP server, and plays the
tool calls an LLM agent would make (deterministic, so it runs without an API key).
"""
import asyncio, json, os, subprocess, sys, time, pathlib
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = pathlib.Path(__file__).resolve().parents[1]
Y, G, R, C, D, B, X = "\033[33m", "\033[32m", "\033[31m", "\033[36m", "\033[2m", "\033[1m", "\033[0m"


def say(who, text):
    print(f"\n{B}{C if who == 'AGENT' else Y}{who}:{X} {text}"); time.sleep(0.3)


async def call(s, name, args=None):
    print(f"{D}  -> {name}({json.dumps(args or {})}){X}")
    res = json.loads((await s.call_tool(name, args or {})).content[0].text)
    res.pop("meta", None)
    color = G if res.get("ok", True) else R
    print(color + "  <- " + json.dumps(res, ensure_ascii=False)[:420] + X)
    return res


async def main():
    env = {**os.environ, "SK_DB": str(ROOT / "legacy_app" / "demo.db"), "PYTHONPATH": str(ROOT), "AGENTIFY_STATE": str(ROOT / ".agentify")}
    subprocess.run([sys.executable, "-c", "import legacy_app.app as a; a.seed(a.DB)"], env=env, cwd=ROOT, check=True)
    legacy = subprocess.Popen([sys.executable, "legacy_app/app.py"], env=env, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    try:
        params = StdioServerParameters(command=sys.executable, args=["-m", "agentify", "serve", "manifests/shopkeeper.yaml"], env=env, cwd=str(ROOT))
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            print(f"{B}MCP server up. {len(tools)} tools:{X} " + ", ".join(t.name for t in tools))

            say("USER", "Verma Puncture (C003) needs brake pads. Restock whatever is running low, then cancel Gill's pending order.")
            await call(s, "describe_app")
            inv = await call(s, "list_inventory")
            low = [i for i in inv["data"] if i["needs_reorder"]]
            say("AGENT", "Low stock: " + ", ".join(f"{i['name']} ({i['qty_on_hand']}/{i['reorder_level']})" for i in low))
            cust = await call(s, "get_customer", {"customer_id": "C003"})
            say("AGENT", f"{cust['data']['name']} has Rs {cust['data']['credit_headroom_inr']:,.0f} credit headroom. Phone is redacted: {cust['data']['phone']}")

            say("AGENT", "Trying 10 brake pads first...")
            bad = await call(s, "create_order", {"customer_id": "C003", "sku": "BRK-PAD-01", "qty": 10})
            say("AGENT", "Pre-check caught it before touching the legacy app: " + "; ".join(bad.get("problems", [])))
            pv = await call(s, "create_order", {"customer_id": "C003", "sku": "BRK-PAD-01", "qty": 4})
            say("AGENT", f"Preview: {pv['summary']}. Shall I place it?")
            say("USER", "Yes.")
            await call(s, "create_order", {"customer_id": "C003", "sku": "BRK-PAD-01", "qty": 4, "confirm_token": pv["confirm_token"]})

            say("AGENT", "Now Gill's pending order.")
            orders = await call(s, "list_orders", {"customer_id": "C002"})
            oid = next(o["order_id"] for o in orders["data"] if o["status"] == "NEW")
            cx = await call(s, "cancel_order", {"order_id": oid})
            await call(s, "cancel_order", {"order_id": oid, "confirm_token": cx["confirm_token"]})
            say("AGENT", f"Cancelling is destructive, so a human must approve action {cx['action_id']} outside the chat.")
            say("MANAGER", f"$ python -m agentify approve {cx['action_id']}")
            print(subprocess.run([sys.executable, "-m", "agentify", "approve", cx["action_id"]], env=env, cwd=ROOT, capture_output=True, text=True).stdout.strip())
            await call(s, "cancel_order", {"order_id": oid, "confirm_token": cx["confirm_token"]})
            say("AGENT", "Done. Brake pads ordered for Verma; Gill's order cancelled, stock and credit restored.")
        print(f"\n{B}Audit trail{X} (python -m agentify audit):")
        print(subprocess.run([sys.executable, "-m", "agentify", "audit", "-n", "40"], env=env, cwd=ROOT, capture_output=True, text=True).stdout)
    finally:
        legacy.terminate()


if __name__ == "__main__":
    asyncio.run(main())
