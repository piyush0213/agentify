"""Agentify runtime: turns a declarative manifest into safe, typed, agent-ready tools.

Independent of MCP so it can be unit-tested and reused (MCP, OpenAI tools, LangChain...).
"""
from __future__ import annotations
import ast, hashlib, hmac, json, operator, os, re, time, collections, pathlib, secrets
from dataclasses import dataclass, field
from typing import Any
import requests, yaml

STATE_DIR = pathlib.Path(os.environ.get("AGENTIFY_STATE", ".agentify"))

# ---------------------------------------------------------------- helpers
_ENV = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def expand_env(obj):
    if isinstance(obj, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), obj)
    if isinstance(obj, dict):
        return {k: expand_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [expand_env(v) for v in obj]
    return obj


class NS(dict):
    """dict with attribute access, used inside safe expressions."""
    __getattr__ = dict.get


def _ns(v):
    if isinstance(v, dict):
        return NS({k: _ns(x) for k, x in v.items()})
    return v


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
        ast.Eq: operator.eq, ast.NotEq: operator.ne}


def safe_eval(expr: str, ctx: dict) -> Any:
    """Tiny expression language: arithmetic, comparisons, and/or, dotted names. No calls, no imports."""
    ctx = {k: _ns(v) for k, v in ctx.items()}

    def ev(n):
        if isinstance(n, ast.Expression): return ev(n.body)
        if isinstance(n, ast.Constant): return n.value
        if isinstance(n, ast.Name):
            if n.id not in ctx: raise ValueError(f"unknown name {n.id}")
            return ctx[n.id]
        if isinstance(n, ast.Attribute): return getattr(ev(n.value), n.attr)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS: return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub): return -ev(n.operand)
        if isinstance(n, ast.BoolOp):
            vals = [ev(v) for v in n.values]
            return all(vals) if isinstance(n.op, ast.And) else any(vals)
        if isinstance(n, ast.Compare):
            left = ev(n.left)
            for op, comp in zip(n.ops, n.comparators):
                right = ev(comp)
                if type(op) not in _OPS or not _OPS[type(op)](left, right): return False
                left = right
            return True
        raise ValueError(f"disallowed expression: {ast.dump(n)[:60]}")

    return ev(ast.parse(expr, mode="eval"))


_PH = re.compile(r"\{([\w.]+)\}")


def _lookup(path, ctx):
    cur: Any = ctx
    for part in path.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def render(tpl, ctx):
    if not isinstance(tpl, str): return tpl
    m = _PH.fullmatch(tpl)
    if m: return _lookup(m.group(1), ctx)          # keep native type / None
    return _PH.sub(lambda m: _fmt(_lookup(m.group(1), ctx)), tpl)


def _fmt(v):
    if isinstance(v, float): return f"{v:,.2f}"
    return "" if v is None else str(v)


# ---------------------------------------------------------------- converters
def _enum(spec):
    table = dict(p.split("=") for p in spec.split(","))
    return lambda v: table.get(v, f"UNKNOWN({v})")


def _ddmmyy(v):
    d, m, y = v.split("/")
    return f"20{y}-{m}-{d}"


def _phone(v):
    return v[:2] + "X" * (len(v) - 4) + v[-2:] if len(v) > 4 else "XXXX"


CONVERTERS = {"int": int, "paise": lambda v: round(int(v) / 100, 2), "ddmmyy": _ddmmyy, "phone": _phone, "str": str}


def convert(kind: str | None, v: str):
    if not kind: return v
    if kind.startswith("enum("): return _enum(kind[5:-1])(v)
    return CONVERTERS[kind](v)


def _split_field(f):
    name, _, kind = f.partition(":")
    return name, kind or None


def parse_response(spec: dict, text: str):
    fmt = spec["format"]
    if fmt in ("pipe_rows", "pipe_row"):
        fields = [_split_field(f) for f in spec["fields"]]
        rows = []
        for line in filter(None, text.strip().splitlines()):
            parts = line.split("|")
            rows.append({n: convert(k, parts[i]) if i < len(parts) else None for i, (n, k) in enumerate(fields)})
        out = rows if fmt == "pipe_rows" else (rows[0] if rows else {})
    elif fmt == "kv":
        out = {}
        for pair in text.strip().split(";"):
            k, _, v = pair.partition("=")
            name, kind = _split_field(spec.get("rename", {}).get(k, k))
            out[name] = convert(kind, v)
    else:
        raise ValueError(f"unknown format {fmt}")
    for cname, expr in (spec.get("computed") or {}).items():
        for row in (out if isinstance(out, list) else [out]):
            v = safe_eval(expr, row)
            row[cname] = round(v, 2) if isinstance(v, float) else v
    return out


# ---------------------------------------------------------------- runtime
class ToolError(Exception):
    def __init__(self, payload: dict):
        super().__init__(payload.get("message"))
        self.payload = payload


@dataclass
class Pending:
    action_id: str
    tool: str
    args: dict
    summary: str
    risk: str
    expires: float


@dataclass
class Agentify:
    manifest: dict
    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    state_dir: pathlib.Path = STATE_DIR

    def __post_init__(self):
        self.m = expand_env(self.manifest)
        self.app = self.m["app"]
        self.policy = self.m.get("policy", {})
        self.tools = {t["name"]: t for t in self.m["tools"]}
        self.http = requests.Session()
        self._logged_in = False
        self._pending: dict[str, Pending] = {}
        self._writes = collections.deque()
        self.state_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, path, **kw):
        return cls(yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8")), **kw)

    # ---- schema for agents
    def json_schema(self, tool: dict) -> dict:
        props, req = {}, []
        for name, s in (tool.get("input") or {}).items():
            p = {k: v for k, v in s.items() if k not in ("optional",)}
            props[name] = p
            if not s.get("optional"): req.append(name)
        if tool["risk"] != "read":
            props["confirm_token"] = {"type": "string", "description": "Token from the preview call. Omit on the first call."}
        return {"type": "object", "properties": props, "required": req, "additionalProperties": False}

    def describe(self, tool: dict) -> str:
        tag = {"read": "[read-only]", "write": "[write: preview then confirm]", "destructive": "[destructive: preview, confirm + human approval]"}[tool["risk"]]
        return f"{tool['description']} {tag}"

    # ---- legacy transport
    def _login(self):
        a = self.app["auth"]
        r = self.http.post(self.app["base_url"] + a["path"], data=a["fields"], timeout=10)
        if r.text.startswith("ERR"): raise ToolError(self._err(r.text))
        self._logged_in = True

    def _err(self, text):
        code = " ".join(text.split("|")[0].split()[:2])
        info = self.app.get("errors", {}).get(code, {"message": f"Legacy error: {text.strip()}", "retry": False})
        return {"ok": False, "code": code, **info, "legacy_raw": text.strip()[:120]}

    def _call(self, req: dict, ctx: dict) -> str:
        if self.app.get("auth") and not self._logged_in: self._login()
        url = self.app["base_url"] + req["path"]
        params = {k: render(v, ctx) for k, v in (req.get("params") or {}).items()}
        form = {k: render(v, ctx) for k, v in (req.get("form") or {}).items()}
        params = {k: v for k, v in params.items() if v not in (None, "")}
        form = {k: v for k, v in form.items() if v not in (None, "")}
        for attempt in range(2):
            r = self.http.request(req["method"], url, params=params, data=form or None, timeout=10)
            text = r.content.decode("latin-1")
            if attempt == 0 and self.app.get("auth") and text.startswith(self.app["auth"].get("expired_marker", "\0")):
                self._login(); continue
            break
        if text.startswith("ERR"): raise ToolError(self._err(text))
        return text

    # ---- validation
    def _validate(self, tool, args):
        spec = tool.get("input") or {}
        unknown = set(args) - set(spec) - {"confirm_token"}
        if unknown: raise ToolError({"ok": False, "code": "BAD_ARGS", "message": f"Unknown argument(s): {sorted(unknown)}"})
        clean = {}
        for name, s in spec.items():
            if name not in args or args[name] is None:
                if not s.get("optional"): raise ToolError({"ok": False, "code": "BAD_ARGS", "message": f"Missing required argument '{name}'."})
                continue
            v = args[name]
            if s["type"] == "integer":
                if isinstance(v, bool) or not isinstance(v, int):
                    try: v = int(str(v))
                    except ValueError: raise ToolError({"ok": False, "code": "BAD_ARGS", "message": f"'{name}' must be an integer."})
                if "minimum" in s and v < s["minimum"]: raise ToolError({"ok": False, "code": "BAD_ARGS", "message": f"'{name}' must be >= {s['minimum']}."})
            else:
                v = str(v).strip()
                if not v: raise ToolError({"ok": False, "code": "BAD_ARGS", "message": f"'{name}' must not be empty."})
            clean[name] = v
        return clean

    # ---- two-phase commit
    def _sign(self, tool, args, exp):
        msg = json.dumps([tool, args, exp], sort_keys=True).encode()
        return hmac.new(self.secret, msg, hashlib.sha256).hexdigest()[:24]

    def _approvals(self) -> set:
        p = self.state_dir / "approvals.json"
        return set(json.loads(p.read_text())) if p.exists() else set()

    def approve(self, action_id: str):
        p = self.state_dir / "approvals.json"
        ap = self._approvals() | {action_id}
        p.write_text(json.dumps(sorted(ap)))

    def pending(self):
        now = time.time()
        return [vars(p) for p in self._pending.values() if p.expires > now]

    def _preview(self, tool, args):
        pv = tool.get("preview") or {}
        ctx = dict(args)
        for name, lk in (pv.get("lookups") or {}).items():
            ctx[name] = self.run(lk["tool"], {k: render(v, args) for k, v in lk["args"].items()}, _internal=True)["data"]
        for name, expr in (pv.get("compute") or {}).items():
            v = safe_eval(expr, ctx); ctx[name] = round(v, 2) if isinstance(v, float) else v
        problems = [render(c["message"], ctx) for c in pv.get("checks", []) if not safe_eval(c["expr"], ctx)]
        summary = render(pv.get("summary", tool["name"]), ctx)
        if problems:
            return {"ok": False, "code": "PRECHECK_FAILED", "message": "This action would fail in the legacy app.", "problems": problems, "summary": summary}
        exp = int(time.time()) + int(self.policy.get("confirm_ttl_seconds", 300))
        token = f"{exp}.{self._sign(tool['name'], args, exp)}"
        action_id = token.split(".")[1][:8]
        self._pending[token] = Pending(action_id, tool["name"], args, summary, tool["risk"], exp)
        out = {"ok": True, "status": "PREVIEW", "summary": summary, "confirm_token": token, "expires_in_s": exp - int(time.time()),
               "details": {k: v for k, v in ctx.items() if k not in args}}
        if tool["risk"] == "destructive":
            out["status"] = "NEEDS_HUMAN_APPROVAL"
            out["action_id"] = action_id
            out["next_step"] = f"A human must run: python -m agentify approve {action_id}  - then call again with confirm_token."
        else:
            out["next_step"] = "Show the summary to the user; if they agree, call again with confirm_token."
        return out

    def _rate_ok(self):
        now, lim = time.time(), int(self.policy.get("max_writes_per_minute", 10))
        while self._writes and now - self._writes[0] > 60: self._writes.popleft()
        if len(self._writes) >= lim: return False
        self._writes.append(now); return True

    # ---- entry point
    def run(self, name: str, args: dict | None = None, _internal=False) -> dict:
        t0 = time.time(); args = dict(args or {})
        tool = self.tools.get(name)
        try:
            if not tool: raise ToolError({"ok": False, "code": "NO_TOOL", "message": f"No tool '{name}'.", "available": list(self.tools)})
            token = args.pop("confirm_token", None)
            clean = self._validate(tool, args)
            if tool["risk"] != "read":
                if not token:
                    res = self._preview(tool, clean)
                    return self._audit(name, clean, tool["risk"], res, t0, _internal)
                p = self._pending.get(token)
                exp, _, sig = token.partition(".")
                if not p or not hmac.compare_digest(sig, self._sign(name, clean, int(exp or 0))):
                    raise ToolError({"ok": False, "code": "BAD_TOKEN", "message": "confirm_token does not match these exact arguments. Call without a token to get a fresh preview."})
                if p.expires < time.time():
                    raise ToolError({"ok": False, "code": "TOKEN_EXPIRED", "message": "Preview expired. Ask for a new preview."})
                if tool["risk"] == "destructive" and p.action_id not in self._approvals():
                    raise ToolError({"ok": False, "code": "AWAITING_APPROVAL", "message": f"Waiting for a human to approve action {p.action_id}.", "retry": True})
                if not self._rate_ok():
                    raise ToolError({"ok": False, "code": "RATE_LIMITED", "message": "Too many writes this minute.", "retry": True})
                ctx = {**clean, "_idempotency_key": "AG-" + sig[:12]}
                data = parse_response(tool["response"], self._call(tool["request"], ctx))
                del self._pending[token]
                res = {"ok": True, "status": "DONE", "summary": p.summary, "data": data}
            else:
                data = parse_response(tool["response"], self._call(tool["request"], clean))
                res = {"ok": True, "data": data}
        except ToolError as e:
            res = e.payload
            if _internal: raise
        return self._audit(name, args, tool["risk"] if tool else "?", res, t0, _internal)

    def _audit(self, name, args, risk, res, t0, internal):
        res.setdefault("meta", {})["latency_ms"] = int((time.time() - t0) * 1000)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "tool": name, "risk": risk, "args": args,
               "status": res.get("status") or ("OK" if res.get("ok") else res.get("code")), "internal": internal,
               "latency_ms": res["meta"]["latency_ms"]}
        with open(self.state_dir / "audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        return res
