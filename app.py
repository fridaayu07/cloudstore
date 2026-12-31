import os
import sqlite3
import logging
import secrets
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, g, abort, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash
from jinja2 import DictLoader

# ================= KONFIGURASI =================
def get_default_db_path():
    if os.path.isdir("/data"):
        return "/data/cloudstore.db"
    return str(Path(__file__).resolve().parent / "cloudstore.db")

SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)
    logging.warning(
        "SECRET_KEY belum diset. Menggunakan secret sementara. "
        "Set SECRET_KEY di environment untuk produksi."
    )

DATABASE_PATH = os.environ.get("DATABASE_PATH", get_default_db_path())
TOTAL_CAPACITY_GB = float(os.environ.get("TOTAL_CAPACITY_GB", "1000"))
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@cloudstore.local")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
TRUENAS_API_URL = os.environ.get("TRUENAS_API_URL", "").rstrip("/")
TRUENAS_API_KEY = os.environ.get("TRUENAS_API_KEY", "")
TRUENAS_SIMULATION = os.environ.get("TRUENAS_SIMULATION", "true").lower() == "true"
TRUENAS_POOL = os.environ.get("TRUENAS_POOL", "tank")

# ================= DATABASE SQLITE =================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nama TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nama_paket TEXT NOT NULL,
    kapasitas_gb REAL NOT NULL,
    harga INTEGER NOT NULL,
    deskripsi TEXT,
    status TEXT NOT NULL DEFAULT 'aktif',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    package_id INTEGER NOT NULL,
    kapasitas_gb REAL NOT NULL,
    total_harga INTEGER NOT NULL,
    status_pembayaran TEXT NOT NULL DEFAULT 'menunggu',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    paid_at TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (package_id) REFERENCES packages(id)
);

CREATE TABLE IF NOT EXISTS storage_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    transaction_id INTEGER NOT NULL,
    kapasitas_gb REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'aktif',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (transaction_id) REFERENCES transactions(id)
);

CREATE TABLE IF NOT EXISTS server_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    total_capacity_gb REAL NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_datasets (
    user_id INTEGER PRIMARY KEY,
    dataset_name TEXT NOT NULL,
    quota_gb REAL NOT NULL DEFAULT 0,
    last_status TEXT DEFAULT 'pending',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
"""

DEFAULT_PACKAGES = [
    ("Starter", 10, 10000, "Paket hemat untuk pengguna pribadi"),
    ("Basic", 25, 20000, "Untuk backup foto dan dokumen"),
    ("Standard", 50, 35000, "Paling populer untuk tim kecil"),
    ("Premium", 100, 60000, "Untuk bisnis kecil"),
    ("Business", 250, 120000, "Kapasitas besar untuk perusahaan"),
]

def get_connection(db_path):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn

def init_database(db_path, total_capacity_gb, admin_email, admin_password):
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA)
        if conn.execute("SELECT COUNT(*) AS c FROM server_settings").fetchone()["c"] == 0:
            conn.execute(
                "INSERT INTO server_settings (id, total_capacity_gb) VALUES (1, ?)",
                (total_capacity_gb,)
            )
        if conn.execute("SELECT COUNT(*) AS c FROM packages").fetchone()["c"] == 0:
            conn.executemany(
                "INSERT INTO packages (nama_paket, kapasitas_gb, harga, deskripsi) VALUES (?,?,?,?)",
                DEFAULT_PACKAGES
            )
        if admin_email and admin_password:
            row = conn.execute("SELECT id FROM users WHERE email=?", (admin_email,)).fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO users (nama, email, password_hash, role) VALUES (?,?,?,?)",
                    ("Administrator", admin_email, generate_password_hash(admin_password), "admin")
                )
    finally:
        conn.close()

# ================= TRUENAS API INTEGRATION =================
logger = logging.getLogger(__name__)

class TrueNASIntegration:
    """
    Integrasi TrueNAS SCALE API v2.0.
    Mode simulasi (default): tidak memanggil API.
    Mode aktif: gunakan API Key via env TRUENAS_API_KEY dan TRUENAS_API_URL.
    Endpoint:
      - GET  /api/v2.0/system/info
      - POST /api/v2.0/pool/dataset
      - PUT  /api/v2.0/pool/dataset/id/{dataset_id}
      - GET  /api/v2.0/pool/dataset/id/{dataset_id}
    """
    def __init__(self):
        self.simulation = TRUENAS_SIMULATION
        self.base_url = TRUENAS_API_URL
        self.api_key = TRUENAS_API_KEY
        self.pool_name = TRUENAS_POOL

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

    def _request(self, method, path, json_body=None):
        import requests
        url = f"{self.base_url}/api/v2.0{path}"
        resp = requests.request(method, url, headers=self._headers(),
                                json=json_body, timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"TrueNAS API {resp.status_code}: {resp.text[:300]}")
        return resp.json() if resp.content else None

    def test_connection(self):
        if self.simulation:
            return {"connected": True, "simulated": True,
                    "message": "Mode simulasi aktif. Tidak memanggil API TrueNAS."}
        if not self.base_url or not self.api_key:
            return {"connected": False, "simulated": False,
                    "message": "TRUENAS_API_URL atau TRUENAS_API_KEY belum diisi."}
        try:
            info = self._request("GET", "/system/info")
            version = info.get("version", "unknown") if isinstance(info, dict) else "unknown"
            return {"connected": True, "simulated": False,
                    "message": f"Terhubung ke TrueNAS SCALE. Versi: {version}"}
        except Exception as e:
            return {"connected": False, "simulated": False, "message": str(e)}

    def dataset_name_for(self, user_id):
        return f"{self.pool_name}/cloudstore/user_{user_id}"

    def sync_user_dataset(self, user_id, total_capacity_gb):
        """
        Membuat dataset jika belum ada, atau mengupdate quota jika sudah ada.
        Tidak membuat dataset duplikat.
        """
        dataset_name = self.dataset_name_for(user_id)
        quota_bytes = int(float(total_capacity_gb) * (1024 ** 3))

        if self.simulation:
            logger.info("[SIMULASI] sync dataset %s quota=%s GB", dataset_name, total_capacity_gb)
            return {
                "dataset": dataset_name,
                "quota_gb": float(total_capacity_gb),
                "simulated": True,
                "status": "simulated"
            }

        if not self.base_url or not self.api_key:
            return {
                "dataset": dataset_name,
                "quota_gb": float(total_capacity_gb),
                "simulated": False,
                "status": "error",
                "error": "URL/API key TrueNAS belum dikonfigurasi"
            }

        dataset_id = dataset_name.replace("/", "%2F")
        try:
            exists = False
            try:
                self._request("GET", f"/pool/dataset/id/{dataset_id}")
                exists = True
            except Exception:
                exists = False

            if not exists:
                self._request("POST", "/pool/dataset", {
                    "name": dataset_name,
                    "type": "FILESYSTEM",
                    "refquota": quota_bytes
                })
                status = "created"
            else:
                self._request("PUT", f"/pool/dataset/id/{dataset_id}", {
                    "refquota": quota_bytes
                })
                status = "updated"

            return {
                "dataset": dataset_name,
                "quota_gb": float(total_capacity_gb),
                "simulated": False,
                "status": status
            }
        except Exception as e:
            return {
                "dataset": dataset_name,
                "quota_gb": float(total_capacity_gb),
                "simulated": False,
                "status": "error",
                "error": str(e)
            }

    def get_dataset_usage(self, user_id):
        dataset_name = self.dataset_name_for(user_id)
        if self.simulation:
            return {"dataset": dataset_name, "used_gb": 0.0, "simulated": True}
        if not self.base_url or not self.api_key:
            return {"dataset": dataset_name, "used_gb": 0.0, "simulated": False,
                    "error": "Belum dikonfigurasi"}
        dataset_id = dataset_name.replace("/", "%2F")
        try:
            data = self._request("GET", f"/pool/dataset/id/{dataset_id}") or {}
            used = data.get("used", {}).get("parsed", 0) if isinstance(data.get("used"), dict) else 0
            return {"dataset": dataset_name, "used_gb": used / (1024 ** 3),
                    "simulated": False}
        except Exception as e:
            return {"dataset": dataset_name, "used_gb": 0.0, "simulated": False,
                    "error": str(e)}

# ================= TEMPLATE HTML + CSS + JS (DictLoader) =================
TEMPLATES = {}

TEMPLATES["base.html"] = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="csrf-token" content="{{ csrf_token() }}">
<title>{% block title %}CloudStore{% endblock %}</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
*{margin:0;padding:0;box-sizing:border-box;font-family:'Segoe UI',Tahoma,sans-serif}
body{background:#0b1220;color:#e2e8f0;display:flex;min-height:100vh}
.sidebar{width:250px;background:#0f172a;border-right:1px solid #1e293b;padding:20px 0;position:fixed;height:100vh;overflow-y:auto}
.brand{color:#38bdf8;font-size:20px;font-weight:700;padding:0 22px 20px;display:flex;align-items:center;gap:8px;border-bottom:1px solid #1e293b;margin-bottom:14px}
.nav a{display:flex;align-items:center;gap:10px;padding:12px 22px;color:#94a3b8;text-decoration:none;font-size:14px;border-left:3px solid transparent;transition:.2s}
.nav a:hover,.nav a.active{background:#1e293b;color:#38bdf8;border-left-color:#38bdf8}
.main{margin-left:250px;flex:1;padding:26px 34px;max-width:1400px;width:calc(100% - 250px)}
.topbar{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px;gap:12px;flex-wrap:wrap}
.topbar h2{font-size:22px;color:#f8fafc}
.badge-role{background:#1e3a8a;color:#93c5fd;padding:4px 10px;border-radius:999px;font-size:12px}
.alert{padding:12px 16px;border-radius:8px;margin-bottom:16px;font-size:13px;border:1px solid transparent}
.alert-success{background:#052e16;border-color:#166534;color:#86efac}
.alert-danger{background:#450a0a;border-color:#991b1b;color:#fca5a5}
.alert-warning{background:#451a03;border-color:#92400e;color:#fcd34d}
.alert-info{background:#082f49;border-color:#075985;color:#7dd3fc}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px;margin-bottom:24px}
.stat{background:#111827;border:1px solid #1e293b;border-radius:12px;padding:18px 20px}
.stat .num{font-size:24px;font-weight:700;color:#38bdf8}
.stat .lbl{font-size:12px;color:#94a3b8;margin-top:4px}
.progress-wrap{background:#111827;border:1px solid #1e293b;border-radius:12px;padding:18px 20px;margin-bottom:24px}
.progress-bar-bg{height:14px;background:#1e293b;border-radius:999px;overflow:hidden;margin-top:10px}
.progress-bar-fill{height:100%;background:linear-gradient(90deg,#0284c7,#38bdf8);border-radius:999px;transition:width .4s}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:16px;margin-bottom:24px}
.card{background:#111827;border:1px solid #1e293b;border-radius:12px;padding:20px;transition:.2s}
.card:hover{border-color:#38bdf8;transform:translateY(-2px)}
.card h4{color:#94a3b8;font-size:14px;margin-bottom:6px}
.card .gb{font-size:28px;font-weight:700;color:#38bdf8;margin:6px 0}
.card .price{font-size:16px;font-weight:600;color:#f8fafc;margin:6px 0}
.card .desc{font-size:12px;color:#64748b;margin-bottom:14px;min-height:34px}
.btn{display:inline-block;width:100%;padding:10px 14px;background:#0284c7;color:#fff;border:none;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;text-align:center;text-decoration:none;transition:.2s}
.btn:hover{background:#0369a1}
.btn-secondary{background:#334155}.btn-secondary:hover{background:#475569}
.btn-success{background:#16a34a}.btn-success:hover{background:#15803d}
.btn-danger{background:#dc2626}.btn-danger:hover{background:#b91c1c}
.btn-warning{background:#d97706}.btn-warning:hover{background:#b45309}
.btn-sm{width:auto;padding:6px 12px;font-size:12px}
table{width:100%;border-collapse:collapse;background:#111827;border-radius:12px;overflow:hidden;border:1px solid #1e293b;margin-bottom:24px}
th{background:#1e293b;padding:12px 14px;text-align:left;font-size:12px;color:#94a3b8;text-transform:uppercase}
td{padding:12px 14px;border-top:1px solid #1e293b;font-size:13px;color:#e2e8f0}
.badge{padding:3px 10px;border-radius:999px;font-size:11px;font-weight:600}
.bg-success{background:#14532d;color:#86efac}
.bg-warning{background:#78350f;color:#fcd34d}
.bg-danger{background:#7f1d1d;color:#fca5a5}
.auth-box{max-width:420px;margin:50px auto;background:#111827;border:1px solid #1e293b;border-radius:12px;padding:32px}
.auth-box h3{text-align:center;color:#38bdf8;margin-bottom:20px}
.form-control{width:100%;padding:11px 12px;margin-bottom:12px;background:#0b1220;border:1px solid #334155;border-radius:8px;color:#f8fafc;font-size:14px}
.form-control:focus{outline:none;border-color:#38bdf8}
.hero{background:linear-gradient(135deg,#0f172a,#1e293b);border:1px solid #1e293b;border-radius:14px;padding:36px;text-align:center;margin-bottom:24px}
.hero h1{font-size:30px;color:#38bdf8;margin-bottom:8px}
.hero p{color:#94a3b8;font-size:14px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.row .form-control{flex:1;min-width:120px;margin-bottom:0}
.chart-box{background:#111827;border:1px solid #1e293b;border-radius:12px;padding:20px;margin-bottom:24px;max-width:520px}
@media(max-width:768px){.sidebar{width:64px}.brand span,.nav a span{display:none}.main{margin-left:64px;padding:16px;width:calc(100% - 64px)}}
</style>
</head>
<body>
<aside class="sidebar">
  <div class="brand">☁ <span>CloudStore</span></div>
  <nav class="nav">
    <a href="{{ url_for('index') }}">🏠 <span>Beranda</span></a>
    <a href="{{ url_for('packages_page') }}">📦 <span>Paket Storage</span></a>
    {% if session_user %}
      {% if session_role == 'admin' %}
        <a href="{{ url_for('admin_dashboard') }}">📊 <span>Dashboard Admin</span></a>
        <a href="{{ url_for('admin_customers') }}">👥 <span>Pelanggan</span></a>
        <a href="{{ url_for('admin_transactions') }}">🧾 <span>Transaksi</span></a>
        <a href="{{ url_for('admin_settings') }}">⚙️ <span>Pengaturan</span></a>
      {% else %}
        <a href="{{ url_for('dashboard') }}">📊 <span>Dashboard Saya</span></a>
      {% endif %}
      <a href="{{ url_for('logout') }}">🚪 <span>Logout</span></a>
    {% else %}
      <a href="{{ url_for('login') }}">🔑 <span>Login</span></a>
      <a href="{{ url_for('register') }}">📝 <span>Daftar</span></a>
      <a href="{{ url_for('admin_login') }}">🛡️ <span>Login Admin</span></a>
    {% endif %}
  </nav>
</aside>
<main class="main">
  <div class="topbar">
    <h2>{% block page_title %}CloudStore{% endblock %}</h2>
    {% if session_user %}
      <div><span class="badge-role">{{ session_user }} ({{ session_role }})</span></div>
    {% endif %}
  </div>
  {% with messages = get_flashed_messages(with_categories=true) %}
    {% if messages %}
      {% for category, message in messages %}
        <div class="alert alert-{{ 'danger' if category == 'danger' else ('success' if category == 'success' else ('warning' if category == 'warning' else 'info')) }}">{{ message }}</div>
      {% endfor %}
    {% endif %}
  {% endwith %}
  {% if error_message %}
    <div class="alert alert-danger">{{ error_message }}</div>
    <a href="{{ url_for('index') }}" class="btn btn-sm">Kembali ke Beranda</a>
  {% else %}
    {% block content %}{% endblock %}
  {% endif %}
</main>
<script>
setTimeout(function(){
  document.querySelectorAll('.alert').forEach(function(el){
    el.style.opacity='0'; setTimeout(()=>el.remove(),400);
  });
},5000);
</script>
{% block scripts %}{% endblock %}
</body>
</html>"""

TEMPLATES["index.html"] = """{% extends "base.html" %}
{% block title %}Beranda – CloudStore{% endblock %}
{% block page_title %}Beranda CloudStore{% endblock %}
{% block content %}
<div class="hero">
  <h1>☁ CloudStore – Cloud Storage Rental</h1>
  <p>Penyewaan kapasitas penyimpanan digital di atas server TrueNAS SCALE.</p>
  <div style="margin-top:16px"><a href="{{ url_for('packages_page') }}" class="btn btn-sm">Lihat Semua Paket</a></div>
</div>
<div class="stats">
  <div class="stat"><div class="num">{{ capacity.total_gb }} GB</div><div class="lbl">Total Kapasitas Server</div></div>
  <div class="stat"><div class="num">{{ capacity.allocated_gb }} GB</div><div class="lbl">Sudah Dialokasikan</div></div>
  <div class="stat"><div class="num">{{ capacity.available_gb }} GB</div><div class="lbl">Kapasitas Tersedia</div></div>
</div>
<h3 style="margin-bottom:14px">Paket Populer</h3>
<div class="grid">
{% for p in packages %}
  <div class="card">
    <h4>{{ p.nama_paket }}</h4>
    <div class="gb">{{ p.kapasitas_gb }} GB</div>
    <div class="price">Rp {{ "{:,}".format(p.harga) }}</div>
    <div class="desc">{{ p.deskripsi }}</div>
    <a href="{{ url_for('checkout', package_id=p.id) }}" class="btn">Sewa Sekarang</a>
  </div>
{% endfor %}
</div>
{% endblock %}"""

TEMPLATES["packages.html"] = """{% extends "base.html" %}
{% block title %}Paket Storage – CloudStore{% endblock %}
{% block page_title %}Paket Penyimpanan{% endblock %}
{% block content %}
<div class="progress-wrap">
  <strong>Ketersediaan Kapasitas Server:</strong> {{ capacity.available_gb }} GB tersedia dari total {{ capacity.total_gb }} GB
  <div class="progress-bar-bg"><div class="progress-bar-fill" style="width: {{ (capacity.allocated_gb / capacity.total_gb * 100) if capacity.total_gb > 0 else 0 }}%"></div></div>
</div>
<div class="grid">
{% for p in packages %}
  <div class="card">
    <h4>{{ p.nama_paket }}</h4>
    <div class="gb">{{ p.kapasitas_gb }} GB</div>
    <div class="price">Rp {{ "{:,}".format(p.harga) }}</div>
    <div class="desc">{{ p.deskripsi }}</div>
    {% if capacity.available_gb >= p.kapasitas_gb %}
      <a href="{{ url_for('checkout', package_id=p.id) }}" class="btn">Sewa Sekarang</a>
    {% else %}
      <button class="btn btn-secondary" disabled>Kapasitas Tidak Cukup</button>
    {% endif %}
  </div>
{% endfor %}
</div>
{% endblock %}"""

TEMPLATES["register.html"] = """{% extends "base.html" %}
{% block title %}Daftar – CloudStore{% endblock %}
{% block page_title %}Daftar Akun Pelanggan{% endblock %}
{% block content %}
<div class="auth-box">
  <h3>Daftar Akun Baru</h3>
  <p style="text-align:center;font-size:13px;color:#94a3b8;margin-bottom:16px">
    Daftar untuk melanjutkan penyewaan paket yang Anda pilih.
  </p>
  <form method="post">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <input type="hidden" name="next" value="{{ next_url }}">
    <input name="nama" class="form-control" placeholder="Nama lengkap" required>
    <input name="email" type="email" class="form-control" placeholder="Email" required>
    <input name="password" type="password" class="form-control" placeholder="Password (min 6 karakter)" required>
    <button class="btn">Daftar</button>
  </form>
  <p style="text-align:center;margin-top:14px;font-size:13px;color:#94a3b8">
    Sudah punya akun?
    {% if next_url %}
      <a href="{{ url_for('login', next=next_url) }}" style="color:#38bdf8">Login</a>
    {% else %}
      <a href="{{ url_for('login') }}" style="color:#38bdf8">Login</a>
    {% endif %}
  </p>
</div>
{% endblock %}"""

TEMPLATES["login.html"] = """{% extends "base.html" %}
{% block title %}Login – CloudStore{% endblock %}
{% block page_title %}Login Pelanggan{% endblock %}
{% block content %}
<div class="auth-box">
  <h3>Login Pelanggan</h3>
  <form method="post">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <input type="hidden" name="next" value="{{ next_url }}">
    <input name="email" type="email" class="form-control" placeholder="Email" required>
    <input name="password" type="password" class="form-control" placeholder="Password" required>
    <button class="btn">Login</button>
  </form>
  <p style="text-align:center;margin-top:14px;font-size:13px;color:#94a3b8">
    Belum punya akun?
    {% if next_url %}
      <a href="{{ url_for('register', next=next_url) }}" style="color:#38bdf8">Daftar</a>
    {% else %}
      <a href="{{ url_for('register') }}" style="color:#38bdf8">Daftar</a>
    {% endif %}
  </p>
  <p style="text-align:center;margin-top:8px;font-size:13px"><a href="{{ url_for('admin_login') }}" style="color:#fcd34d">Login sebagai Admin</a></p>
</div>
{% endblock %}"""

TEMPLATES["admin_login.html"] = """{% extends "base.html" %}
{% block title %}Login Admin – CloudStore{% endblock %}
{% block page_title %}Login Administrator{% endblock %}
{% block content %}
<div class="auth-box">
  <h3>🛡️ Login Administrator</h3>
  <form method="post">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <input name="email" type="email" class="form-control" placeholder="Email Admin" required>
    <input name="password" type="password" class="form-control" placeholder="Password Admin" required>
    <button class="btn btn-warning">Login Admin</button>
  </form>
  <p style="text-align:center;margin-top:14px;font-size:12px;color:#94a3b8">
    Gunakan kredensial administrator yang telah dikonfigurasi melalui environment.
  </p>
</div>
{% endblock %}"""

TEMPLATES["checkout.html"] = """{% extends "base.html" %}
{% block title %}Checkout – CloudStore{% endblock %}
{% block page_title %}Formulir Penyewaan{% endblock %}
{% block content %}
<div class="card" style="max-width:520px">
  <h4>Detail Paket</h4>
  <div class="gb">{{ package.nama_paket }} – {{ package.kapasitas_gb }} GB</div>
  <div class="price">Rp {{ "{:,}".format(package.harga) }}</div>
  <div class="desc">{{ package.deskripsi }}</div>
  <hr style="border-color:#1e293b;margin:14px 0">
  <p style="font-size:14px;margin-bottom:6px">Pelanggan: <strong>{{ session_user }}</strong></p>
  <p style="font-size:14px;margin-bottom:14px">Email: <strong>{{ session.get('email') }}</strong></p>
  <p style="font-size:13px;color:#94a3b8;margin-bottom:14px">Sisa kapasitas server saat ini: <strong>{{ capacity.available_gb }} GB</strong></p>
  <form method="post">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <button class="btn btn-success">Lanjut ke Simulasi Pembayaran</button>
  </form>
  <a href="{{ url_for('packages_page') }}" class="btn btn-secondary" style="margin-top:10px">Kembali</a>
</div>
{% endblock %}"""

TEMPLATES["payment_success.html"] = """{% extends "base.html" %}
{% block title %}Simulasi Pembayaran – CloudStore{% endblock %}
{% block page_title %}Simulasi Pembayaran{% endblock %}
{% block content %}
<div class="card" style="max-width:520px">
  <h4>Transaksi #{{ tx.id }}</h4>
  <p style="margin:10px 0">Kapasitas: <strong>{{ tx.kapasitas_gb }} GB</strong></p>
  <p style="margin:10px 0">Total Harga: <strong>Rp {{ "{:,}".format(tx.total_harga) }}</strong></p>
  <p style="margin:10px 0">Status: <span class="badge bg-warning">{{ tx.status_pembayaran }}</span></p>
  <hr style="border-color:#1e293b;margin:14px 0">
  {% if tx.status_pembayaran == 'menunggu' %}
  <form method="post" action="{{ url_for('payment_confirm', tx_id=tx.id) }}">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <button class="btn btn-success">✅ Konfirmasi Pembayaran Berhasil</button>
  </form>
  <form method="post" action="{{ url_for('payment_cancel', tx_id=tx.id) }}" style="margin-top:10px">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <button class="btn btn-danger">Batalkan Transaksi</button>
  </form>
  {% else %}
  <p style="color:#86efac">Transaksi ini sudah selesai diproses.</p>
  <a href="{{ url_for('dashboard') }}" class="btn" style="margin-top:10px">Ke Dashboard</a>
  {% endif %}
</div>
{% endblock %}"""

TEMPLATES["dashboard.html"] = """{% extends "base.html" %}
{% block title %}Dashboard – CloudStore{% endblock %}
{% block page_title %}Dashboard Pelanggan{% endblock %}
{% block content %}
<div class="stats">
  <div class="stat"><div class="num">{{ used_gb }} GB</div><div class="lbl">Kapasitas Dialokasikan</div></div>
  <div class="stat"><div class="num">{{ (used_gb * 0.15)|round(2) }} GB</div><div class="lbl">Estimasi Terpakai (Simulasi)</div></div>
  <div class="stat"><div class="num">{{ (used_gb * 0.85)|round(2) }} GB</div><div class="lbl">Sisa Kapasitas Anda</div></div>
</div>
<div class="progress-wrap">
  <strong>Penggunaan Storage Anda:</strong> {{ (used_gb * 0.15)|round(2) }} GB / {{ used_gb }} GB
  <div class="progress-bar-bg"><div class="progress-bar-fill" style="width: {{ (15 if used_gb > 0 else 0) }}%"></div></div>
</div>
<h3 style="margin-bottom:14px">Riwayat Transaksi</h3>
<table>
  <thead><tr><th>ID</th><th>Kapasitas</th><th>Harga</th><th>Status</th><th>Tanggal</th><th>Aksi</th></tr></thead>
  <tbody>
  {% for t in transactions %}
    <tr>
      <td>#{{ t.id }}</td>
      <td>{{ t.kapasitas_gb }} GB</td>
      <td>Rp {{ "{:,}".format(t.total_harga) }}</td>
      <td>
        {% if t.status_pembayaran == 'berhasil' %}<span class="badge bg-success">Berhasil</span>
        {% elif t.status_pembayaran == 'menunggu' %}<span class="badge bg-warning">Menunggu</span>
        {% else %}<span class="badge bg-danger">Dibatalkan</span>{% endif %}
      </td>
      <td>{{ t.created_at }}</td>
      <td>
        {% if t.status_pembayaran == 'menunggu' %}
        <a href="{{ url_for('payment_success', tx_id=t.id) }}" class="btn btn-sm">Bayar</a>
        {% else %}-{% endif %}
      </td>
    </tr>
  {% else %}
    <tr><td colspan="6" style="text-align:center;color:#64748b">Belum ada transaksi</td></tr>
  {% endfor %}
  </tbody>
</table>
{% endblock %}"""

TEMPLATES["admin.html"] = """{% extends "base.html" %}
{% block title %}Dashboard Admin – CloudStore{% endblock %}
{% block page_title %}Dashboard Administrator{% endblock %}
{% block content %}
<div class="stats">
  <div class="stat"><div class="num">{{ capacity.total_gb }} GB</div><div class="lbl">Total Server</div></div>
  <div class="stat"><div class="num">{{ capacity.allocated_gb }} GB</div><div class="lbl">Dialokasikan</div></div>
  <div class="stat"><div class="num">{{ capacity.available_gb }} GB</div><div class="lbl">Tersedia</div></div>
  <div class="stat"><div class="num">{{ total_users }}</div><div class="lbl">Pelanggan</div></div>
  <div class="stat"><div class="num">{{ total_transactions }}</div><div class="lbl">Transaksi Berhasil</div></div>
</div>
<div class="progress-wrap">
  <strong>Alokasi Kapasitas Server:</strong> {{ capacity.allocated_gb }} GB / {{ capacity.total_gb }} GB
  <div class="progress-bar-bg"><div class="progress-bar-fill" style="width: {{ (capacity.allocated_gb / capacity.total_gb * 100) if capacity.total_gb > 0 else 0 }}%"></div></div>
</div>

<div class="chart-box">
  <h4 style="color:#94a3b8;font-size:14px;margin-bottom:12px">Grafik Kapasitas Storage</h4>
  <canvas id="capacityChart" height="200"></canvas>
</div>

<div class="card" style="margin-bottom:24px">
  <h4>Status Integrasi TrueNAS</h4>
  <p style="font-size:13px;margin:8px 0">Mode: <strong>{{ 'Simulasi' if truenas.simulation else 'API Aktif' }}</strong></p>
  <p style="font-size:13px;color:#94a3b8;margin-bottom:12px">URL: {{ truenas.base_url or '(belum diatur)' }} | Pool: {{ truenas.pool_name }}</p>
  <form method="post" action="{{ url_for('admin_truenas_test') }}" style="display:inline">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <button class="btn btn-sm">🔌 Uji Koneksi TrueNAS</button>
  </form>
</div>

<h3 style="margin-bottom:14px">Manajemen Paket Penyimpanan</h3>
<table>
  <thead><tr><th>ID</th><th>Nama</th><th>Kapasitas</th><th>Harga</th><th>Status</th><th>Aksi</th></tr></thead>
  <tbody>
  {% for p in packages %}
    <tr>
      <td>{{ p.id }}</td>
      <td>{{ p.nama_paket }}</td>
      <td>{{ p.kapasitas_gb }} GB</td>
      <td>Rp {{ "{:,}".format(p.harga) }}</td>
      <td>{{ p.status }}</td>
      <td>
        <form method="post" action="{{ url_for('admin_toggle_package', pid=p.id) }}" style="display:inline">
          <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
          <button class="btn btn-sm btn-warning">{{ 'Nonaktifkan' if p.status == 'aktif' else 'Aktifkan' }}</button>
        </form>
      </td>
    </tr>
  {% endfor %}
  </tbody>
</table>
<h3 style="margin-bottom:14px">Tambah Paket Baru</h3>
<form method="post" action="{{ url_for('admin_add_package') }}" class="row">
  <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
  <input name="nama_paket" class="form-control" placeholder="Nama Paket" required>
  <input name="kapasitas_gb" type="number" step="1" class="form-control" placeholder="Kapasitas (GB)" required>
  <input name="harga" type="number" step="1000" class="form-control" placeholder="Harga (Rp)" required>
  <input name="deskripsi" class="form-control" placeholder="Deskripsi singkat">
  <button class="btn btn-sm" style="width:auto">+ Tambah</button>
</form>
{% endblock %}
{% block scripts %}
<script>
const ctx = document.getElementById('capacityChart');
if (ctx) {
  new Chart(ctx, {
    type: 'doughnut',
    data: {
      labels: ['Dialokasikan (GB)', 'Tersedia (GB)'],
      datasets: [{
        data: [{{ capacity.allocated_gb }}, {{ capacity.available_gb }}],
        backgroundColor: ['#38bdf8', '#1e293b'],
        borderColor: '#0f172a',
        borderWidth: 2
      }]
    },
    options: {
      plugins: { legend: { labels: { color: '#94a3b8' } } }
    }
  });
}
</script>
{% endblock %}"""

TEMPLATES["customers.html"] = """{% extends "base.html" %}
{% block title %}Pelanggan – CloudStore{% endblock %}
{% block page_title %}Data Pelanggan{% endblock %}
{% block content %}
<table>
  <thead><tr><th>ID</th><th>Nama</th><th>Email</th><th>Total Dialokasikan</th><th>Dataset TrueNAS</th><th>Terdaftar</th></tr></thead>
  <tbody>
  {% for u in users %}
    <tr>
      <td>{{ u.id }}</td>
      <td>{{ u.nama }}</td>
      <td>{{ u.email }}</td>
      <td>{{ u.total_alloc }} GB</td>
      <td>{{ u.dataset_name or '-' }}</td>
      <td>{{ u.created_at }}</td>
    </tr>
  {% else %}
    <tr><td colspan="6" style="text-align:center;color:#64748b">Belum ada pelanggan</td></tr>
  {% endfor %}
  </tbody>
</table>
{% endblock %}"""

TEMPLATES["transactions.html"] = """{% extends "base.html" %}
{% block title %}Transaksi – CloudStore{% endblock %}
{% block page_title %}Semua Transaksi{% endblock %}
{% block content %}
<table>
  <thead><tr><th>ID</th><th>Pelanggan</th><th>Paket</th><th>Kapasitas</th><th>Total</th><th>Status</th><th>Tanggal</th></tr></thead>
  <tbody>
  {% for t in transactions %}
    <tr>
      <td>#{{ t.id }}</td>
      <td>{{ t.user_nama }}<br><small style="color:#64748b">{{ t.user_email }}</small></td>
      <td>{{ t.nama_paket }}</td>
      <td>{{ t.kapasitas_gb }} GB</td>
      <td>Rp {{ "{:,}".format(t.total_harga) }}</td>
      <td>
        {% if t.status_pembayaran == 'berhasil' %}<span class="badge bg-success">Berhasil</span>
        {% elif t.status_pembayaran == 'menunggu' %}<span class="badge bg-warning">Menunggu</span>
        {% else %}<span class="badge bg-danger">Dibatalkan</span>{% endif %}
      </td>
      <td>{{ t.created_at }}</td>
    </tr>
  {% else %}
    <tr><td colspan="7" style="text-align:center;color:#64748b">Belum ada transaksi</td></tr>
  {% endfor %}
  </tbody>
</table>
{% endblock %}"""

TEMPLATES["settings.html"] = """{% extends "base.html" %}
{% block title %}Pengaturan – CloudStore{% endblock %}
{% block page_title %}Pengaturan Kapasitas Server{% endblock %}
{% block content %}
<div class="card" style="max-width:500px">
  <div class="stats">
    <div class="stat"><div class="num">{{ capacity.total_gb }} GB</div><div class="lbl">Total</div></div>
    <div class="stat"><div class="num">{{ capacity.allocated_gb }} GB</div><div class="lbl">Terpakai</div></div>
    <div class="stat"><div class="num">{{ capacity.available_gb }} GB</div><div class="lbl">Tersedia</div></div>
  </div>
  <form method="post">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <label style="font-size:13px;color:#94a3b8">Total Kapasitas Server (GB)</label>
    <input name="total_capacity_gb" type="number" step="0.1" class="form-control" value="{{ capacity.total_gb }}" required style="margin-top:6px">
    <button class="btn">Simpan Perubahan</button>
  </form>
</div>
{% endblock %}"""

# ================= INISIALISASI FLASK =================
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.jinja_env.loader = DictLoader(TEMPLATES)

init_database(DATABASE_PATH, TOTAL_CAPACITY_GB, ADMIN_EMAIL, ADMIN_PASSWORD)
if not ADMIN_PASSWORD:
    logging.warning(
        "ADMIN_PASSWORD belum diset. Jika akun admin belum ada di database, "
        "akun admin baru tidak akan dibuat."
    )

truenas = TrueNASIntegration()

# ================= CSRF HELPERS =================
def csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_hex(32)
    return session["_csrf_token"]

@app.before_request
def csrf_protect():
    if request.method == "POST":
        token = session.get("_csrf_token")
        form_token = request.form.get("csrf_token")
        if not token or not form_token or token != form_token:
            abort(400, description="CSRF token tidak valid")

# ================= DB HELPERS =================
def get_db():
    if "db" not in g:
        g.db = get_connection(DATABASE_PATH)
    return g.db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()

def get_user_total_allocated(db, user_id):
    row = db.execute(
        "SELECT COALESCE(SUM(kapasitas_gb),0) AS s FROM storage_allocations WHERE user_id=? AND status='aktif'",
        (user_id,)
    ).fetchone()
    return row["s"] if row else 0

# ================= SAFE REDIRECT =================
def get_safe_next(target):
    """
    Mengembalikan URL lokal yang aman, atau string kosong.
    Mencegah open redirect: hanya path relatif yang diawali '/' dan bukan '//'.
    """
    if not target:
        return ""
    target = target.strip()
    if not target.startswith("/") or target.startswith("//"):
        return ""
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return ""
    return target

def safe_next_url(target, fallback):
    safe = get_safe_next(target)
    return safe if safe else fallback

# ================= AUTH DECORATORS =================
def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "user_id" not in session:
            flash("Silakan login terlebih dahulu.", "warning")
            return redirect(url_for("login"))
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if "user_id" not in session:
            return redirect(url_for("admin_login"))
        if session.get("role") != "admin":
            abort(403)
        return f(*a, **k)
    return w

# ================= CAPACITY =================
def get_capacity():
    db = get_db()
    total_row = db.execute("SELECT total_capacity_gb FROM server_settings WHERE id=1").fetchone()
    total = total_row["total_capacity_gb"] if total_row else TOTAL_CAPACITY_GB
    alloc_row = db.execute(
        "SELECT COALESCE(SUM(kapasitas_gb),0) AS s FROM storage_allocations WHERE status='aktif'"
    ).fetchone()
    alloc = alloc_row["s"] if alloc_row else 0
    return {
        "total_gb": total,
        "allocated_gb": alloc,
        "available_gb": max(total - alloc, 0)
    }

@app.context_processor
def inject_globals():
    return {
        "app_name": "CloudStore",
        "current_year": datetime.now().year,
        "session_user": session.get("nama"),
        "session_role": session.get("role"),
        "csrf_token": csrf_token,
        "truenas": truenas,
    }

# ================= ROUTE PELANGGAN =================
@app.route("/")
def index():
    db = get_db()
    pkgs = db.execute("SELECT * FROM packages WHERE status='aktif' ORDER BY kapasitas_gb ASC").fetchall()
    return render_template("index.html", packages=pkgs, capacity=get_capacity())

@app.route("/packages")
def packages_page():
    db = get_db()
    pkgs = db.execute("SELECT * FROM packages WHERE status='aktif' ORDER BY kapasitas_gb ASC").fetchall()
    return render_template("packages.html", packages=pkgs, capacity=get_capacity())

@app.route("/register", methods=["GET", "POST"])
def register():
    next_url = get_safe_next(request.args.get("next"))

    if "user_id" in session:
        fallback = url_for("admin_dashboard") if session.get("role") == "admin" else url_for("dashboard")
        return redirect(safe_next_url(next_url, fallback))

    if request.method == "POST":
        next_url = get_safe_next(request.form.get("next"))
        nama = (request.form.get("nama") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""

        if len(nama) < 2 or "@" not in email or len(pw) < 6:
            flash("Data tidak valid. Password minimal 6 karakter.", "danger")
            return render_template("register.html", next_url=next_url)

        db = get_db()
        if db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
            flash("Email sudah terdaftar. Silakan login dengan akun tersebut.", "danger")
            return render_template("register.html", next_url=next_url)

        cur = db.execute(
            "INSERT INTO users (nama, email, password_hash, role) VALUES (?,?,?,?)",
            (nama, email, generate_password_hash(pw), "user")
        )
        user_id = cur.lastrowid

        # Auto-login setelah registrasi berhasil
        session.update(
            user_id=user_id,
            nama=nama,
            email=email,
            role="user"
        )
        flash("Registrasi berhasil. Anda telah masuk dan siap melanjutkan penyewaan.", "success")
        return redirect(safe_next_url(next_url, url_for("dashboard")))

    return render_template("register.html", next_url=next_url)

@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = get_safe_next(request.args.get("next"))

    if "user_id" in session:
        fallback = url_for("admin_dashboard") if session.get("role") == "admin" else url_for("dashboard")
        return redirect(safe_next_url(next_url, fallback))

    if request.method == "POST":
        next_url = get_safe_next(request.form.get("next"))
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if not user or not check_password_hash(user["password_hash"], pw):
            flash("Email atau password salah.", "danger")
            return render_template("login.html", next_url=next_url)

        session.update(
            user_id=user["id"],
            nama=user["nama"],
            email=user["email"],
            role=user["role"]
        )

        if user["role"] == "admin":
            return redirect(url_for("admin_dashboard"))

        return redirect(safe_next_url(next_url, url_for("dashboard")))

    return render_template("login.html", next_url=next_url)

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email=? AND role='admin'", (email,)).fetchone()
        if not user or not check_password_hash(user["password_hash"], pw):
            flash("Email atau password admin salah.", "danger")
            return render_template("admin_login.html")
        session.update(
            user_id=user["id"],
            nama=user["nama"],
            email=user["email"],
            role="admin"
        )
        return redirect(url_for("admin_dashboard"))
    return render_template("admin_login.html")

@app.route("/logout")
def logout():
    session.clear()
    flash("Anda telah logout.", "info")
    return redirect(url_for("index"))

@app.route("/checkout/<int:package_id>", methods=["GET", "POST"])
def checkout(package_id):
    # Jika belum login, arahkan ke registrasi dengan menyimpan paket yang dipilih.
    if "user_id" not in session:
        next_url = url_for("checkout", package_id=package_id)
        flash("Silakan daftar atau login terlebih dahulu untuk melanjutkan penyewaan paket.", "warning")
        return redirect(url_for("register", next=next_url))

    db = get_db()
    pkg = db.execute(
        "SELECT * FROM packages WHERE id=? AND status='aktif'", (package_id,)
    ).fetchone()
    if not pkg:
        abort(404)

    cap = get_capacity()

    if request.method == "POST":
        db.execute("BEGIN IMMEDIATE")
        try:
            cur = db.execute(
                """INSERT INTO transactions
                   (user_id, package_id, kapasitas_gb, total_harga, status_pembayaran)
                   VALUES (?,?,?,?, 'menunggu')""",
                (session["user_id"], pkg["id"], pkg["kapasitas_gb"], pkg["harga"])
            )
            tx_id = cur.lastrowid
            db.execute("COMMIT")
        except Exception as e:
            db.execute("ROLLBACK")
            flash(f"Gagal membuat transaksi: {e}", "danger")
            return redirect(url_for("packages_page"))
        return redirect(url_for("payment_success", tx_id=tx_id))

    return render_template("checkout.html", package=pkg, capacity=cap)

@app.route("/payment/success/<int:tx_id>")
@login_required
def payment_success(tx_id):
    db = get_db()
    tx = db.execute(
        "SELECT * FROM transactions WHERE id=? AND user_id=?",
        (tx_id, session["user_id"])
    ).fetchone()
    if not tx:
        abort(404)
    return render_template("payment_success.html", tx=tx)

@app.route("/payment/confirm/<int:tx_id>", methods=["POST"])
@login_required
def payment_confirm(tx_id):
    db = get_db()
    tx = db.execute(
        """SELECT * FROM transactions
           WHERE id=? AND user_id=? AND status_pembayaran='menunggu'""",
        (tx_id, session["user_id"])
    ).fetchone()
    if not tx:
        flash("Transaksi tidak valid atau sudah diproses.", "warning")
        return redirect(url_for("dashboard"))

    db.execute("BEGIN IMMEDIATE")
    try:
        total = db.execute(
            "SELECT total_capacity_gb FROM server_settings WHERE id=1"
        ).fetchone()["total_capacity_gb"]
        alloc = db.execute(
            "SELECT COALESCE(SUM(kapasitas_gb),0) AS s FROM storage_allocations WHERE status='aktif'"
        ).fetchone()["s"]
        if total - alloc < tx["kapasitas_gb"]:
            db.execute("ROLLBACK")
            flash("Kapasitas server tidak mencukupi.", "danger")
            return redirect(url_for("dashboard"))
        db.execute(
            "UPDATE transactions SET status_pembayaran='berhasil', paid_at=CURRENT_TIMESTAMP WHERE id=?",
            (tx_id,)
        )
        db.execute(
            """INSERT INTO storage_allocations
               (user_id, transaction_id, kapasitas_gb, status)
               VALUES (?,?,?,'aktif')""",
            (session["user_id"], tx_id, tx["kapasitas_gb"])
        )
        total_user_gb = get_user_total_allocated(db, session["user_id"])
        db.execute("COMMIT")
    except Exception as e:
        db.execute("ROLLBACK")
        flash(f"Gagal konfirmasi pembayaran: {e}", "danger")
        return redirect(url_for("dashboard"))

    # Sync TrueNAS dataset/quota
    sync_res = truenas.sync_user_dataset(session["user_id"], total_user_gb)
    try:
        db.execute(
            """INSERT INTO user_datasets (user_id, dataset_name, quota_gb, last_status, updated_at)
               VALUES (?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(user_id) DO UPDATE SET
                 dataset_name=excluded.dataset_name,
                 quota_gb=excluded.quota_gb,
                 last_status=excluded.last_status,
                 updated_at=CURRENT_TIMESTAMP""",
            (session["user_id"], sync_res.get("dataset", ""),
             total_user_gb, sync_res.get("status", "unknown"))
        )
    except Exception as e:
        app.logger.warning("Gagal menyimpan user_datasets: %s", e)

    flash("Pembayaran berhasil! Kapasitas Anda telah dialokasikan.", "success")
    return redirect(url_for("dashboard"))

@app.route("/payment/cancel/<int:tx_id>", methods=["POST"])
@login_required
def payment_cancel(tx_id):
    db = get_db()
    db.execute(
        "UPDATE transactions SET status_pembayaran='dibatalkan' WHERE id=? AND user_id=? AND status_pembayaran='menunggu'",
        (tx_id, session["user_id"])
    )
    flash("Transaksi dibatalkan.", "info")
    return redirect(url_for("dashboard"))

@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    uid = session["user_id"]
    allocs = db.execute(
        """SELECT a.*, t.status_pembayaran, t.created_at AS tx_date
           FROM storage_allocations a
           JOIN transactions t ON t.id = a.transaction_id
           WHERE a.user_id=? AND a.status='aktif'
           ORDER BY a.created_at DESC""", (uid,)
    ).fetchall()
    txs = db.execute(
        "SELECT * FROM transactions WHERE user_id=? ORDER BY created_at DESC", (uid,)
    ).fetchall()
    used = sum(a["kapasitas_gb"] for a in allocs)
    return render_template("dashboard.html", allocations=allocs,
                           transactions=txs, used_gb=used)

# ================= ROUTE ADMIN =================
@app.route("/admin")
@admin_required
def admin_dashboard():
    db = get_db()
    cap = get_capacity()
    total_users = db.execute(
        "SELECT COUNT(*) AS c FROM users WHERE role='user'"
    ).fetchone()["c"]
    total_tx = db.execute(
        "SELECT COUNT(*) AS c FROM transactions WHERE status_pembayaran='berhasil'"
    ).fetchone()["c"]
    packages = db.execute(
        "SELECT * FROM packages ORDER BY kapasitas_gb ASC"
    ).fetchall()
    return render_template("admin.html", capacity=cap, total_users=total_users,
                           total_transactions=total_tx, packages=packages)

@app.route("/admin/customers")
@admin_required
def admin_customers():
    db = get_db()
    users = db.execute(
        """SELECT u.*,
                  COALESCE((SELECT SUM(a.kapasitas_gb) FROM storage_allocations a
                            WHERE a.user_id=u.id AND a.status='aktif'),0) AS total_alloc,
                  (SELECT d.dataset_name FROM user_datasets d WHERE d.user_id=u.id) AS dataset_name
           FROM users u
           WHERE u.role='user'
           ORDER BY u.created_at DESC"""
    ).fetchall()
    return render_template("customers.html", users=users)

@app.route("/admin/transactions")
@admin_required
def admin_transactions():
    db = get_db()
    txs = db.execute(
        """SELECT t.*, u.nama AS user_nama, u.email AS user_email, p.nama_paket
           FROM transactions t
           JOIN users u ON u.id = t.user_id
           JOIN packages p ON p.id = t.package_id
           ORDER BY t.created_at DESC"""
    ).fetchall()
    return render_template("transactions.html", transactions=txs)

@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    db = get_db()
    if request.method == "POST":
        try:
            new_total = float(request.form.get("total_capacity_gb") or 0)
            if new_total <= 0:
                raise ValueError
            db.execute(
                "UPDATE server_settings SET total_capacity_gb=?, updated_at=CURRENT_TIMESTAMP WHERE id=1",
                (new_total,)
            )
            flash("Kapasitas server berhasil diperbarui.", "success")
        except Exception:
            flash("Nilai kapasitas tidak valid.", "danger")
        return redirect(url_for("admin_settings"))
    return render_template("settings.html", capacity=get_capacity())

@app.route("/admin/packages/add", methods=["POST"])
@admin_required
def admin_add_package():
    db = get_db()
    try:
        nama = (request.form.get("nama_paket") or "").strip()
        kap = float(request.form.get("kapasitas_gb") or 0)
        harga = int(float(request.form.get("harga") or 0))
        desk = (request.form.get("deskripsi") or "").strip()
        if not nama or kap <= 0 or harga <= 0:
            raise ValueError
        db.execute(
            "INSERT INTO packages (nama_paket, kapasitas_gb, harga, deskripsi) VALUES (?,?,?,?)",
            (nama, kap, harga, desk)
        )
        flash(f"Paket {nama} ditambahkan.", "success")
    except Exception:
        flash("Data paket tidak valid.", "danger")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/packages/<int:pid>/toggle", methods=["POST"])
@admin_required
def admin_toggle_package(pid):
    db = get_db()
    pkg = db.execute("SELECT * FROM packages WHERE id=?", (pid,)).fetchone()
    if not pkg:
        abort(404)
    new_status = "nonaktif" if pkg["status"] == "aktif" else "aktif"
    db.execute("UPDATE packages SET status=? WHERE id=?", (new_status, pid))
    flash(f"Status paket {pkg['nama_paket']} diubah menjadi {new_status}.", "info")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/truenas/test", methods=["POST"])
@admin_required
def admin_truenas_test():
    res = truenas.test_connection()
    if res["connected"]:
        flash(f"TrueNAS: {res['message']}", "success")
    else:
        flash(f"TrueNAS Gagal: {res['message']}", "danger")
    return redirect(url_for("admin_dashboard"))

# ================= ERROR HANDLERS =================@app.errorhandler(400)
def bad_request(e):
    return render_template("base.html",
                           error_message=f"Permintaan tidak valid (400): {e.description}"), 400

@app.errorhandler(403)
def forbidden(e):
    return render_template("base.html", error_message="Akses ditolak (403)."), 403

@app.errorhandler(404)
def not_found(e):
    return render_template("base.html", error_message="Halaman tidak ditemukan (404)."), 404

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
