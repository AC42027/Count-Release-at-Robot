# server.py
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from flask import Flask, jsonify, send_from_directory, request
from pylogix import PLC

# ======================= CONFIG =======================
PLCS = [
    {"ip": "10.107.210.160", "name": "400B", "slot": 0, "program": "Robot"},
    {"ip": "10.107.210.161", "name": "500A", "slot": 0, "program": "Robot"},
    {"ip": "10.107.210.162", "name": "500B", "slot": 0, "program": "Robot"},
    {"ip": "10.107.210.163", "name": "600A", "slot": 0, "program": "Robot"},
    {"ip": "10.107.210.164", "name": "600B", "slot": 0, "program": "Robot"},
]

# Contadores ACC (CTU) con alias cortos
COUNTER_KEYS = [
    ("CTU_Robot1.ACC",    "Entrega"),
    ("CTU_Robot2.ACC",    "Retorno"),
    ("CTU_PressPick.ACC", "Omite pick"),
    ("CTU_LessTire.ACC",  "Retiene"),
]

SAMPLE_EVERY_MINUTES = 30          # lee a :00 y :30
RETENTION_DAYS = 7                 # guarda 7 días
PYLOGIX_TIMEOUT_MS = 1200

DEFAULT_SHIFT_START = "19:00"
DEFAULT_SHIFT_LENGTH_H = 12

DB_PATH = "samples.db"

# Arranque del muestreador:
#   True  -> toma una muestra inmediata al iniciar
#   False -> espera hasta el próximo :00 o :30
SAMPLE_ON_STARTUP = True
# ======================================================


# ------------ SQLite helpers ------------
def db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    return con

def init_db():
    con = db()
    cur = con.cursor()
    # Tabla principal
    cur.execute("""
        CREATE TABLE IF NOT EXISTS samples(
            ts    TEXT NOT NULL,   -- yyyy-mm-dd HH:MM (slot de 30m)
            ip    TEXT NOT NULL,
            name  TEXT NOT NULL,
            path  TEXT NOT NULL,   -- Program:Robot.CTU_*.ACC
            alias TEXT NOT NULL,   -- Entrega / Retorno / Omite pick / Retiene
            acc   INTEGER,
            delta INTEGER
        )
    """)
    # Índices no únicos
    cur.execute("CREATE INDEX IF NOT EXISTS idx_s_ts    ON samples(ts)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_s_ip    ON samples(ip)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_s_alias ON samples(alias)")
    con.commit()

    # Índice único; si hay duplicados previos, desduplicar y reintentar
    try:
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_samples ON samples(ts, ip, path)")
        con.commit()
    except sqlite3.IntegrityError:
        # Mantener la fila más reciente (mayor rowid) por (ts, ip, path)
        cur.execute("""
            DELETE FROM samples
            WHERE rowid NOT IN (
                SELECT MAX(rowid) FROM samples GROUP BY ts, ip, path
            )
        """)
        con.commit()
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_samples ON samples(ts, ip, path)")
        con.commit()

    con.close()

def keep_retention():
    cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M")
    con = db(); cur = con.cursor()
    cur.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
    con.commit(); con.close()

def last_acc_before(ip: str, path: str, slot_iso: str):
    """ACC de la última muestra ANTES del slot actual (no dentro del mismo slot)."""
    con = db(); cur = con.cursor()
    cur.execute("""
        SELECT acc FROM samples
        WHERE ip=? AND path=? AND ts < ?
        ORDER BY ts DESC LIMIT 1
    """, (ip, path, slot_iso))
    row = cur.fetchone()
    con.close()
    return int(row[0]) if row else None

def upsert_rows(rows):
    """UPSERT: si ya existe (ts,ip,path) se reemplaza la fila."""
    if not rows: return
    con = db(); cur = con.cursor()
    cur.executemany("""
        INSERT INTO samples(ts,ip,name,path,alias,acc,delta)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(ts,ip,path) DO UPDATE SET
          name=excluded.name,
          alias=excluded.alias,
          acc=excluded.acc,
          delta=excluded.delta
    """, rows)
    con.commit(); con.close()


# --------- Construcción de rutas ----------
def build_paths(program: str):
    pref = f"Program:{program}."
    return [(pref + key, alias) for key, alias in COUNTER_KEYS]


# --------- Muestreo cada 30 min ----------
def floor_to_slot(dt: datetime) -> datetime:
    m = (dt.minute // SAMPLE_EVERY_MINUTES) * SAMPLE_EVERY_MINUTES
    return dt.replace(minute=m, second=0, microsecond=0)

def seconds_to_next_slot(now: datetime) -> int:
    m = (now.minute // SAMPLE_EVERY_MINUTES + 1) * SAMPLE_EVERY_MINUTES
    next_slot = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=m)
    return max(1, int((next_slot - now).total_seconds()))

def read_counters(ip: str, slot: int, program: str):
    values = {}
    try:
        with PLC() as comm:
            comm.IPAddress = ip
            comm.ProcessorSlot = slot
            comm.SocketTimeout = PYLOGIX_TIMEOUT_MS
            tags = [p for p, _ in build_paths(program)]
            res = comm.Read(tags)
            if not isinstance(res, list):
                res = [res]
            for (path, _alias), r in zip(build_paths(program), res):
                if r is not None and r.Value is not None:
                    try:
                        values[path] = int(r.Value)
                    except Exception:
                        pass
    except Exception:
        pass
    return values

def sample_once(slot_dt: datetime):
    slot_iso = slot_dt.strftime("%Y-%m-%d %H:%M")
    rows = []
    for plc in PLCS:
        ip, name, slot, program = plc["ip"], plc["name"], plc["slot"], plc["program"]
        accs = read_counters(ip, slot, program)
        for path, alias in build_paths(program):
            if path not in accs:
                continue
            acc = int(accs[path])
            prev = last_acc_before(ip, path, slot_iso)  # ✅ contra el slot anterior
            delta = acc - prev if prev is not None else 0
            if delta < 0:   # reset de contador
                delta = acc
            rows.append((slot_iso, ip, name, path, alias, acc, delta))
    upsert_rows(rows)
    keep_retention()

def sampler_loop():
    # Muestra inmediata (si quieres evitarla, pon SAMPLE_ON_STARTUP=False)
    if SAMPLE_ON_STARTUP:
        slot = floor_to_slot(datetime.now())
        sample_once(slot)
        last_slot = slot
    else:
        last_slot = floor_to_slot(datetime.now())
    # Luego, cada 30 min exactos
    while True:
        time.sleep(seconds_to_next_slot(datetime.now()))
        slot = floor_to_slot(datetime.now())
        if slot != last_slot:
            sample_once(slot)
            last_slot = slot


# ---------- Ventanas de turno ----------
def parse_hhmm(s: str):
    h, m = s.split(":"); return int(h), int(m)

def shift_window(day_str=None, start_hhmm=DEFAULT_SHIFT_START, length_h=DEFAULT_SHIFT_LENGTH_H):
    if day_str:
        base = datetime.strptime(day_str, "%Y-%m-%d")
    else:
        base = datetime.now()
    h, m = parse_hhmm(start_hhmm)
    start = base.replace(hour=h, minute=m, second=0, microsecond=0)
    if not day_str and start > datetime.now():
        start -= timedelta(days=1)
    end = start + timedelta(hours=length_h)
    return start, end

def hours_range(start: datetime, end: datetime):
    labels = []
    cur = start.replace(minute=0, second=0, microsecond=0)
    while cur < end:
        labels.append(cur.strftime("%Y-%m-%d %H:00"))
        cur += timedelta(hours=1)
    return labels


# ---- Consulta “limpia” (dedup) para series ----
def fetch_rows(start: datetime, end: datetime, ips=None):
    # Usamos ROW_NUMBER() para quedarnos con 1 fila por (ts,ip,path)
    ip_filter = ""
    args = [start.strftime("%Y-%m-%d %H:%M"), end.strftime("%Y-%m-%d %H:%M")]
    if ips:
        ip_filter = "AND ip IN ({})".format(",".join("?"*len(ips)))
        args += ips
    q = f"""
        SELECT ts, ip, name, alias, delta
        FROM (
          SELECT s.*,
                 ROW_NUMBER() OVER (PARTITION BY ts, ip, path ORDER BY rowid DESC) AS rn
          FROM samples s
          WHERE ts >= ? AND ts < ? {ip_filter}
        ) t
        WHERE rn = 1
        ORDER BY ts, ip, alias
    """
    con = db(); cur = con.cursor()
    rows = list(cur.execute(q, args))
    con.close()
    return rows


# -------------- Flask --------------
app = Flask(__name__, static_folder=".")

@app.after_request
def add_no_cache_headers(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

@app.route("/")
def index():
    return send_from_directory(".", "index.html")

# ---- LECTURA EN VIVO (NO escribe en BD) ----
@app.route("/live_acc")
def live_acc():
    """
    Lee los contadores ACC directamente de los PLCs (sin escribir en la BD).
    Permite filtrar por IPs: /live_acc?ips=10.107.210.160,10.107.210.161
    """
    ips_param = request.args.get("ips")
    if ips_param:
        wanted = {s.strip() for s in ips_param.split(",") if s.strip()}
        plcs = [p for p in PLCS if p["ip"] in wanted]
    else:
        plcs = PLCS

    out = {"timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "plcs": []}

    for plc in plcs:
        ip, name, slot, program = plc["ip"], plc["name"], plc["slot"], plc["program"]
        accs = read_counters(ip, slot, program)  # ← solo lectura
        tags = []
        for path, alias in build_paths(program):
            val = accs.get(path)
            tags.append({"alias": alias, "acc": int(val) if val is not None else None})
        out["plcs"].append({"ip": ip, "name": name, "tags": tags})

    return jsonify(out)

# ---- ACC más reciente guardado (solo lectura) ----
@app.route("/metrics_acc")
def metrics_acc():
    con = db(); cur = con.cursor()
    cur.execute("""
        SELECT ip, name, alias, acc, ts FROM (
          SELECT s.*,
                 ROW_NUMBER() OVER (PARTITION BY ip, alias ORDER BY ts DESC, rowid DESC) AS rn
          FROM samples s
        ) q
        WHERE rn = 1
        ORDER BY ip, alias
    """)
    rows = cur.fetchall()
    con.close()

    by_ip = {}
    for ip, name, alias, acc, ts in rows:
        by_ip.setdefault(ip, {"ip": ip, "name": name, "tags": []})
        by_ip[ip]["tags"].append({"alias": alias, "acc": int(acc) if acc is not None else None, "last_ts": ts})

    return jsonify({
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "plcs": list(by_ip.values())
    })

# ---- Totales del turno actual (para tarjetas/tablas) ----
@app.route("/metrics")
def metrics():
    start_hm = request.args.get("start", DEFAULT_SHIFT_START)
    length_h = int(request.args.get("length", DEFAULT_SHIFT_LENGTH_H))
    day = request.args.get("day")
    start, end = shift_window(day, start_hm, length_h)
    ips = [p["ip"] for p in PLCS]
    rows = fetch_rows(start, end, ips)

    data = {}  # ip -> {name, tags:{alias:count}}
    last_ts_per_ip_alias = {}
    for ts, ip, name, alias, delta in rows:
        d = int(delta or 0)
        data.setdefault(ip, {"ip": ip, "name": name, "tags": {}})
        data[ip]["tags"][alias] = data[ip]["tags"].get(alias, 0) + d
        last_ts_per_ip_alias[(ip, alias)] = ts

    plcs = []
    for plc in PLCS:
        ip, name = plc["ip"], plc["name"]
        entry = {"ip": ip, "name": name, "tags": []}
        for _path, alias in build_paths(plc["program"]):
            cnt = data.get(ip, {}).get("tags", {}).get(alias, 0)
            last_ts = last_ts_per_ip_alias.get((ip, alias))
            entry["tags"].append({
                "alias": alias, "path": "", "edge": "",
                "count": cnt, "last_value": None, "last_event": last_ts
            })
        plcs.append(entry)

    return jsonify({"timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "plcs": plcs})

# ---- Series por hora (tablas horizontales) ----
@app.route("/hourly_shift")
def hourly_shift():
    start_hm = request.args.get("start", DEFAULT_SHIFT_START)
    length_h = int(request.args.get("length", DEFAULT_SHIFT_LENGTH_H))
    day = request.args.get("day")
    start, end = shift_window(day, start_hm, length_h)
    hours = hours_range(start, end)
    ips = [p["ip"] for p in PLCS]
    rows = fetch_rows(start, end, ips)

    per_ip_alias = {}  # ip -> alias -> [len(hours)]
    names = {}
    for ts, ip, name, alias, delta in rows:
        names[ip] = name
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M")
        hb = dt.replace(minute=0)
        idx = int((hb - start.replace(minute=0)).total_seconds() // 3600)
        if idx < 0 or idx >= len(hours): continue
        per_ip_alias.setdefault(ip, {}).setdefault(alias, [0]*len(hours))
        per_ip_alias[ip][alias][idx] += int(delta or 0)

    plcs = []
    for plc in PLCS:
        ip, name = plc["ip"], plc["name"]
        entry = {"ip": ip, "name": names.get(ip, name), "per_tag": {}, "total": [0]*len(hours)}
        for _p, alias in build_paths(plc["program"]):
            series = per_ip_alias.get(ip, {}).get(alias, [0]*len(hours))
            entry["per_tag"][alias] = series
            entry["total"] = [a+b for a,b in zip(entry["total"], series)]
        plcs.append(entry)

    return jsonify({"start": start.strftime("%Y-%m-%d %H:%M"),
                    "end": end.strftime("%Y-%m-%d %H:%M"),
                    "hours": hours,
                    "plcs": plcs})

# ---- Comparativo del turno actual vs anterior ----
@app.route("/shift_summary")
def shift_summary():
    start_hm = request.args.get("start", DEFAULT_SHIFT_START)
    length_h = int(request.args.get("length", DEFAULT_SHIFT_LENGTH_H))
    day = request.args.get("day")
    start, end = shift_window(day, start_hm, length_h)
    prev_start, prev_end = start - timedelta(hours=length_h), start
    ips = [p["ip"] for p in PLCS]

    def tot_per_ip(a, b):
        rows = fetch_rows(a, b, ips)
        m = {}
        for _ts, ip, _name, _alias, delta in rows:
            m[ip] = m.get(ip, 0) + int(delta or 0)
        return m

    curr = tot_per_ip(start, end)
    prev = tot_per_ip(prev_start, prev_end)
    names = {p["ip"]: p["name"] for p in PLCS}

    return jsonify({
        "window": {
            "current": {"start": start.strftime("%Y-%m-%d %H:%M"), "end": end.strftime("%Y-%m-%d %H:%M")},
            "previous": {"start": prev_start.strftime("%Y-%m-%d %H:%M"), "end": prev_end.strftime("%Y-%m-%d %H:%M")}
        },
        "ip_names": names,
        "current": {"per_ip": curr, "total": sum(curr.values())},
        "previous": {"per_ip": prev, "total": sum(prev.values())},
        "diff": {"total": sum(curr.values()) - sum(prev.values())}
    })

# ---- Agregado por tag (excluyendo uno) ----
@app.route("/avg_excluding")
def avg_excluding():
    start_hm = request.args.get("start", DEFAULT_SHIFT_START)
    length_h = int(request.args.get("length", DEFAULT_SHIFT_LENGTH_H))
    day = request.args.get("day")
    cumulative = request.args.get("cumulative", "1").lower() in ("1","true","yes")
    exclude = {s.strip() for s in request.args.get("exclude", "Entrega").split("|")}
    ips = [s.strip() for s in request.args.get(
        "ips",
        "10.107.210.160,10.107.210.161,10.107.210.162,10.107.210.163,10.107.210.164"
    ).split(",") if s.strip()]

    start, end = shift_window(day, start_hm, length_h)
    hours = hours_range(start, end)
    rows = fetch_rows(start, end, ips)

    per_tag = {}  # alias -> [len(hours)]
    totals_per_ip = {}
    for ts, ip, _name, alias, delta in rows:
        if alias in exclude: continue
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M")
        hb = dt.replace(minute=0)
        idx = int((hb - start.replace(minute=0)).total_seconds() // 3600)
        if idx < 0 or idx >= len(hours): continue
        per_tag.setdefault(alias, [0]*len(hours))
        per_tag[alias][idx] += int(delta or 0)
        totals_per_ip[ip] = totals_per_ip.get(ip, 0) + int(delta or 0)

    if cumulative:
        for a, s in per_tag.items():
            run = 0
            for i, v in enumerate(s):
                run += v; s[i] = run

    return jsonify({
        "start": start.strftime("%Y-%m-%d %H:%M"),
        "end": end.strftime("%Y-%m-%d %H:%M"),
        "hours": hours,
        "per_tag_sum": per_tag,
        "totals_per_ip": totals_per_ip,
        "overall_sum": sum(totals_per_ip.values())
    })

# ---- Forzar muestra manual (útil para probar) ----
@app.route("/debug/sample_now", methods=["POST"])
def sample_now():
    slot = floor_to_slot(datetime.now())
    sample_once(slot)
    return jsonify({"ok": True, "slot": slot.strftime("%Y-%m-%d %H:%M")})


# ---------- Arranque ----------
def start_sampler():
    t = threading.Thread(target=sampler_loop, daemon=True)
    t.start()

if __name__ == "__main__":
    init_db()
    start_sampler()
    app.run(host="0.0.0.0", port=8000, debug=False)
