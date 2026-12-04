"""ShopKeeper 2009: a deliberately crusty legacy inventory & order system.

It mimics what real Indian SME back-offices look like: CGI-style URLs, cryptic
parameter names, pipe-delimited text responses, paise amounts, DD/MM/YY dates,
numeric status codes, cookie sessions and "ERR nn" error strings.
Nothing here is agent-friendly. That's the point.
"""
import sqlite3, os, pathlib, datetime
from flask import Flask, request, make_response, g

DB = pathlib.Path(os.environ.get("SK_DB", pathlib.Path(__file__).with_name("shopkeeper.db")))
app = Flask(__name__)
SESSIONS = set()
ST = {"1": "NEW", "2": "PACKED", "3": "SHIPPED", "4": "CANCELLED"}


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def _close(_):
    d = g.pop("db", None)
    if d:
        d.close()


def seed(path=DB):
    if path.exists():
        path.unlink()
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE itm(sku TEXT PRIMARY KEY, nm TEXT, qoh INT, rol INT, prc_p INT, wh INT);
    CREATE TABLE cst(cid TEXT PRIMARY KEY, nm TEXT, ph TEXT, cr_lmt_p INT, cr_used_p INT);
    CREATE TABLE ord(oid INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT, sku TEXT, q INT, amt_p INT, st TEXT, dt TEXT, ref TEXT UNIQUE);
    """)
    c.executemany("INSERT INTO itm VALUES(?,?,?,?,?,?)", [
        ("BRK-PAD-01", "Brake Pad Set (2W)", 4, 20, 34900, 1),
        ("TYR-9017", "Tyre 90/90-17 Tubeless", 12, 10, 189900, 1),
        ("CHN-KIT-428", "Chain Sprocket Kit 428", 2, 8, 129900, 2),
        ("OIL-20W40-1L", "Engine Oil 20W40 1L", 55, 30, 41500, 1),
        ("SPK-PLG-CR7", "Spark Plug CR7", 30, 25, 12000, 2),
    ])
    c.executemany("INSERT INTO cst VALUES(?,?,?,?,?)", [
        ("C001", "Sharma Auto Works", "9876543210", 5000000, 3100000),
        ("C002", "Gill Two Wheelers", "9812345678", 2000000, 1950000),
        ("C003", "Verma Puncture & Service", "9988776655", 1000000, 0),
    ])
    c.executemany("INSERT INTO ord(cid,sku,q,amt_p,st,dt,ref) VALUES(?,?,?,?,?,?,?)", [
        ("C001", "TYR-9017", 4, 759600, "3", "01/12/26", "R-1001"),
        ("C002", "BRK-PAD-01", 10, 349000, "1", "03/12/26", "R-1002"),
    ])
    c.commit(); c.close()


def authed():
    return request.cookies.get("SKSESS") in SESSIONS


def txt(body, code=200):
    r = make_response(body, code)
    r.headers["Content-Type"] = "text/plain; charset=latin-1"
    return r


@app.get("/")
def home():  # the "admin menu" - also what Agentify's scanner crawls
    return """<html><body bgcolor=#c0c0c0><h3>ShopKeeper v2.3 (c) 2009</h3>
<a href="/cgi/inv.php?act=LST">Stock List</a> | <a href="/cgi/cst.php?act=VW">Customer</a> | <a href="/cgi/ord.asp?act=Q">Order Status</a>
<form action="/cgi/login.cgi" method="post">U:<input name="u"> P:<input name="p" type="password"><input type="submit"></form>
<form action="/cgi/ord.asp" method="post"><input name="c_id"><input name="sku"><input name="q"><input name="ref"><input type="hidden" name="act" value="NEW"></form>
<form action="/cgi/ord.asp" method="post"><input name="oid"><input type="hidden" name="act" value="CXL"></form>
</body></html>"""


@app.post("/cgi/login.cgi")
def login():
    if request.form.get("u") == os.environ.get("SK_USER", "admin") and request.form.get("p") == os.environ.get("SK_PASS", "admin123"):
        tok = os.urandom(8).hex(); SESSIONS.add(tok)
        r = txt("OK|LOGGED_IN"); r.set_cookie("SKSESS", tok); return r
    return txt("ERR 01|BAD LOGIN", 200)


@app.get("/cgi/inv.php")
def inv():
    if not authed():
        return txt("ERR 09|SESSION EXPIRED")
    act = request.args.get("act")
    if act == "LST":
        wh = request.args.get("wh")
        rows = db().execute("SELECT * FROM itm" + (" WHERE wh=?" if wh else ""), (wh,) if wh else ()).fetchall()
        return txt("\n".join(f"{r['sku']}|{r['nm']}|{r['qoh']}|{r['rol']}|{r['prc_p']}|{r['wh']}" for r in rows))
    if act == "ONE":
        r = db().execute("SELECT * FROM itm WHERE sku=?", (request.args.get("s", ""),)).fetchone()
        return txt(f"{r['sku']}|{r['nm']}|{r['qoh']}|{r['rol']}|{r['prc_p']}|{r['wh']}" if r else "ERR 21|NO SUCH ITEM")
    return txt("ERR 99|BAD ACT")


@app.get("/cgi/cst.php")
def cst():
    if not authed():
        return txt("ERR 09|SESSION EXPIRED")
    r = db().execute("SELECT * FROM cst WHERE cid=?", (request.args.get("c", ""),)).fetchone()
    if not r:
        return txt("ERR 31|NO SUCH CUST")
    return txt(f"CID={r['cid']};NM={r['nm']};PH={r['ph']};CRL={r['cr_lmt_p']};CRU={r['cr_used_p']}")


@app.route("/cgi/ord.asp", methods=["GET", "POST"])
def ord_():
    if not authed():
        return txt("ERR 09|SESSION EXPIRED")
    f = request.values
    act = f.get("act")
    d = db()
    if act == "Q":
        q = "SELECT * FROM ord" + (" WHERE cid=?" if f.get("c_id") else "") + " ORDER BY oid DESC"
        rows = d.execute(q, (f["c_id"],) if f.get("c_id") else ()).fetchall()
        return txt("\n".join(f"{r['oid']}|{r['cid']}|{r['sku']}|{r['q']}|{r['amt_p']}|{r['st']}|{r['dt']}" for r in rows))
    if act == "NEW":
        cid, sku, ref = f.get("c_id", ""), f.get("sku", ""), f.get("ref") or None
        try:
            q = int(f.get("q", "0"))
        except ValueError:
            return txt("ERR 41|BAD QTY")
        if ref and (ex := d.execute("SELECT oid FROM ord WHERE ref=?", (ref,)).fetchone()):
            return txt(f"OK|{ex['oid']}|DUP")
        it = d.execute("SELECT * FROM itm WHERE sku=?", (sku,)).fetchone()
        cu = d.execute("SELECT * FROM cst WHERE cid=?", (cid,)).fetchone()
        if not it: return txt("ERR 21|NO SUCH ITEM")
        if not cu: return txt("ERR 31|NO SUCH CUST")
        if q <= 0: return txt("ERR 41|BAD QTY")
        if q > it["qoh"]: return txt("ERR 42|INSUFF STOCK")
        amt = q * it["prc_p"]
        if cu["cr_used_p"] + amt > cu["cr_lmt_p"]: return txt("ERR 51|CR LIMIT")
        dt = datetime.date.today().strftime("%d/%m/%y")
        cur = d.execute("INSERT INTO ord(cid,sku,q,amt_p,st,dt,ref) VALUES(?,?,?,?,?,?,?)", (cid, sku, q, amt, "1", dt, ref))
        d.execute("UPDATE itm SET qoh=qoh-? WHERE sku=?", (q, sku))
        d.execute("UPDATE cst SET cr_used_p=cr_used_p+? WHERE cid=?", (amt, cid))
        d.commit()
        return txt(f"OK|{cur.lastrowid}")
    if act == "CXL":
        r = d.execute("SELECT * FROM ord WHERE oid=?", (f.get("oid"),)).fetchone()
        if not r: return txt("ERR 61|NO SUCH ORD")
        if r["st"] in ("3", "4"): return txt("ERR 62|CANNOT CXL")
        d.execute("UPDATE ord SET st='4' WHERE oid=?", (r["oid"],))
        d.execute("UPDATE itm SET qoh=qoh+? WHERE sku=?", (r["q"], r["sku"]))
        d.execute("UPDATE cst SET cr_used_p=cr_used_p-? WHERE cid=?", (r["amt_p"], r["cid"]))
        d.commit()
        return txt(f"OK|{r['oid']}|CXL")
    return txt("ERR 99|BAD ACT")


if __name__ == "__main__":
    if not DB.exists():
        seed()
    app.run(port=int(os.environ.get("SK_PORT", 5009)))
