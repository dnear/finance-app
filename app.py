from flask import Flask, render_template, redirect, url_for, request, flash, jsonify, send_file, send_from_directory
from flask_wtf.csrf import CSRFProtect
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from models import db, User, Category, Wallet, Transaction, Budget, SharedWallet, RecurringTransaction
from collections import defaultdict
from datetime import datetime, date
from dotenv import load_dotenv
import os
import re
from urllib.parse import urlencode
from sqlalchemy.orm import joinedload
from dateutil.relativedelta import relativedelta
from utils.datetime_utils import WIB, now_wib, to_wib
from utils.logger import setup_logger
from api import api_bp
from i18n import SUPPORTED_LANGS, get_lang, translate
from services.transaction_service import (
    calculate_transaction_totals,
    create_transaction,
    delete_transaction as delete_transaction_service,
    get_filtered_transactions,
    own_scope_filter,
    visible_transactions_query,
    normalize_wib_storage,
    parse_positive_amount,
    parse_transaction_datetime,
    update_transaction,
)
from services.wallet_service import (
    create_wallet,
    delete_wallet as delete_wallet_service,
    transfer_balance,
    update_wallet,
)

# load environment variables from .env file (if present)
load_dotenv()
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter, landscape, portrait
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from werkzeug.utils import secure_filename
from xml.sax.saxutils import escape as xml_escape
from werkzeug.security import generate_password_hash, check_password_hash
from PIL import Image, ImageOps, UnidentifiedImageError

app = Flask(__name__)
logger = setup_logger()
# gunakan environment variable untuk secret key agar tidak tersimpan di kode
secret_key = os.environ.get('SECRET_KEY', '').strip()
if not secret_key or secret_key == 'kunci-rahasia-ubah-sekarang':
    raise RuntimeError(
        'SECRET_KEY belum diatur. Isi .env dengan string acak panjang '
        '(mis. hasil secrets.token_hex(32)) sebelum menjalankan aplikasi.'
    )
app.config['SECRET_KEY'] = secret_key
# Cookie sesi: HttpOnly + SameSite; Secure diaktifkan lewat env saat di belakang HTTPS
_cookie_secure = os.environ.get('COOKIE_SECURE', '').strip().lower() in ('1', 'true', 'yes')
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = _cookie_secure
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_SECURE'] = _cookie_secure
# durasi cookie untuk fitur "ingat saya" (opsional, default 365 hari)
from datetime import timedelta
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=30)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


def resolve_database_path():
    db_path = os.environ.get('DB_PATH', 'dev.db').strip()
    if not db_path:
        db_path = 'dev.db'

    if not os.path.isabs(db_path):
        db_path = os.path.join(BASE_DIR, db_path)

    return os.path.abspath(db_path)


db_path = resolve_database_path()

app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{db_path.replace(os.sep, '/')}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'static', 'uploads')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size

ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

def format_rupiah(value):
    """Format angka gaya Indonesia: pemisah ribuan titik, tanpa desimal."""
    try:
        formatted = f"{float(value):,.0f}"
        return formatted.replace(',', '.') if get_lang() == 'id' else formatted
    except (TypeError, ValueError):
        return '0'


@app.template_filter('rupiah')
def rupiah_filter(value):
    return format_rupiah(value)


def safe_spreadsheet_cell(value):
    """Cegah formula injection saat export Excel/CSV dibuka di spreadsheet."""
    if isinstance(value, str) and value.lstrip()[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + value
    return value

MAX_PROFILE_IMAGE_DIMENSION = 720
MAX_PROFILE_IMAGE_PIXELS = 20_000_000
PROFILE_JPEG_QUALITY = 78

db.init_app(app)
app.register_blueprint(api_bp)
csrf = CSRFProtect(app)
# API JSON dikecualikan dari token CSRF: request JSON lintas-origin memicu
# preflight CORS, dan klien API (mis. aplikasi Android) tidak punya token form.
csrf.exempt(api_bp)


@app.context_processor
def inject_i18n():
    return {'tr': translate, 'lang': get_lang()}


@app.route('/language/<lang>')
def set_language(lang):
    if lang not in SUPPORTED_LANGS:
        lang = 'id'
    target = request.referrer or url_for('dashboard')
    from urllib.parse import urlparse
    parsed = urlparse(target)
    if parsed.netloc and parsed.netloc != request.host:
        target = url_for('dashboard')
    response = redirect(target)
    response.set_cookie('lang', lang, max_age=60 * 60 * 24 * 365, samesite='Lax')
    return response

from sqlalchemy import event
from sqlalchemy.engine import Engine
import sqlite3

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if not app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite:///') or not isinstance(dbapi_connection, sqlite3.Connection):
        return

    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON;")
    # journal_mode hanya diubah bila belum WAL: mengubahnya di setiap koneksi
    # baru berebut kunci eksklusif dan bisa membuat worker macet saat boot.
    mode = cursor.execute("PRAGMA journal_mode").fetchone()
    if not mode or str(mode[0]).lower() != 'wal':
        cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=FULL")
    cursor.execute("PRAGMA cache_size=10000")
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.close()

# Rate limit login/register: maks 5 kegagalan per IP+username dalam 5 menit.
# In-memory per proses; dengan 2 worker Gunicorn batas efektifnya dua kali lipat.
import threading
import time as _time

_auth_failures = {}
_auth_lock = threading.Lock()
AUTH_MAX_FAILURES = 5
AUTH_WINDOW_SECONDS = 300


def _auth_key(username):
    return (request.remote_addr or '-', (username or '').strip().lower())


def auth_rate_limited(username):
    now = _time.time()
    with _auth_lock:
        fails = [t for t in _auth_failures.get(_auth_key(username), []) if now - t < AUTH_WINDOW_SECONDS]
        _auth_failures[_auth_key(username)] = fails
        return len(fails) >= AUTH_MAX_FAILURES


def record_auth_failure(username):
    with _auth_lock:
        _auth_failures.setdefault(_auth_key(username), []).append(_time.time())


def clear_auth_failures(username):
    with _auth_lock:
        _auth_failures.pop(_auth_key(username), None)


login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


def get_dashboard_data(user_id, selected_month=None, trend_year=None):
    now = normalize_wib_storage(now_wib())

    total_balance = db.session.query(db.func.sum(Wallet.balance)).filter_by(user_id=user_id).scalar() or 0

    if not selected_month:
        selected_month = now.strftime('%Y-%m')

    chart_query = Transaction.query.options(
        joinedload(Transaction.category),
    ).filter(own_scope_filter(user_id))

    if selected_month:
        try:
            year, month = map(int, selected_month.split('-'))
            chart_query = chart_query.filter(
                db.extract('year', Transaction.date) == year,
                db.extract('month', Transaction.date) == month,
            )
        except (TypeError, ValueError):
            selected_month = now.strftime('%Y-%m')
            year, month = map(int, selected_month.split('-'))
            chart_query = chart_query.filter(
                db.extract('year', Transaction.date) == year,
                db.extract('month', Transaction.date) == month,
            )

    transactions = chart_query.order_by(Transaction.date.desc()).all()
    # Transfer antar dompet sendiri bukan pemasukan/pengeluaran asli,
    # jadi tidak ikut chart (Biaya Transfer tetap pengeluaran asli).
    transfer_categories = {'Transfer (Keluar)', 'Transfer (Masuk)'}
    chart_transactions = [
        t for t in transactions
        if (t.category.name if t.category else '') not in transfer_categories
    ]
    totals = calculate_transaction_totals(chart_transactions)

    expense_by_category = {}
    for transaction in chart_transactions:
        if transaction.type != 'expense':
            continue

        category_name = transaction.category.name if transaction.category else 'Tanpa Kategori'
        expense_by_category[category_name] = expense_by_category.get(category_name, 0.0) + float(transaction.amount or 0)

    if not trend_year:
        trend_year = now.year

    trend_transactions = Transaction.query.options(
        joinedload(Transaction.category),
    ).filter(own_scope_filter(user_id)).filter(
        db.extract('year', Transaction.date) == trend_year
    ).all()

    income_map = defaultdict(float)
    expense_map = defaultdict(float)
    for transaction in trend_transactions:
        if (transaction.category.name if transaction.category else '') in transfer_categories:
            continue
        month_key = transaction.date.strftime('%m')
        if transaction.type == 'income':
            income_map[month_key] += float(transaction.amount or 0)
        else:
            expense_map[month_key] += float(transaction.amount or 0)

    trend_labels = ['Jan', 'Feb', 'Mar', 'Apr', 'Mei', 'Jun', 'Jul', 'Agu', 'Sep', 'Okt', 'Nov', 'Des']
    month_keys = [str(i).zfill(2) for i in range(1, 13)]
    income_data = [income_map[month] for month in month_keys]
    expense_data = [expense_map[month] for month in month_keys]

    recent_transactions = Transaction.query.options(
        joinedload(Transaction.category),
        joinedload(Transaction.wallet),
    ).filter(own_scope_filter(user_id)).order_by(Transaction.date.desc()).limit(5).all()

    return {
        'total_balance': total_balance,
        'chart_income': totals['total_income'],
        'chart_expense': totals['total_expense'],
        'chart_category_labels': list(expense_by_category.keys()),
        'chart_category_values': list(expense_by_category.values()),
        'recent_transactions': recent_transactions,
        'selected_month': selected_month,
        'trend_year': trend_year,
        'trend_labels': trend_labels,
        'trend_income_data': income_data,
        'trend_expense_data': expense_data,
    }

@app.context_processor
def inject_categories_wallets():
    try:
        if current_user.is_authenticated:
            categories = Category.query.filter_by(user_id=current_user.id).all()
            wallets = Wallet.query.filter_by(user_id=current_user.id).all()
            shared_wallets = SharedWallet.query.filter_by(shared_with_id=current_user.id, permission='add').all()
            shared_wallet_objects = [sw.wallet for sw in shared_wallets]
            all_wallets = wallets + shared_wallet_objects
            return dict(
                categories=categories,
                wallets=all_wallets,
                datetime=datetime,
                to_wib=to_wib,
                now_wib=now_wib,
                profile_photo_url=get_profile_photo_url(current_user.photo)
            )
    except Exception:
        pass
    return dict(categories=[], wallets=[], datetime=datetime, to_wib=to_wib, now_wib=now_wib, profile_photo_url=None)

# Buat direktori instance jika belum ada
os.makedirs(os.path.join(app.root_path, 'instance'), exist_ok=True)

# Buat direktori untuk upload foto profil
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

SCHEMA_VERSION = 3

def _run_schema_migrations():
    """Migrasi skema idempoten untuk DB lama (create_all tidak menambah
    kolom/index ke tabel yang sudah ada). Aman dijalankan berulang."""
    if not app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite:///'):
        return
    version = db.session.execute(db.text("PRAGMA user_version")).scalar() or 0
    if version >= SCHEMA_VERSION:
        db.session.rollback()
        return
    columns = [row[1] for row in db.session.execute(db.text("PRAGMA table_info(budget)"))]
    if columns and 'start_date' not in columns:
        db.session.execute(db.text("ALTER TABLE budget ADD COLUMN start_date DATE"))
    for stmt in (
        "CREATE INDEX IF NOT EXISTS idx_trans_user_date ON \"transaction\" (user_id, date)",
        "CREATE INDEX IF NOT EXISTS idx_trans_user_type ON \"transaction\" (user_id, type)",
        "CREATE INDEX IF NOT EXISTS idx_trans_user_cat ON \"transaction\" (user_id, category_id)",
        "CREATE INDEX IF NOT EXISTS idx_trans_wallet_date ON \"transaction\" (wallet_id, date)",
        "CREATE INDEX IF NOT EXISTS idx_wallet_user ON wallet (user_id)",
        "CREATE INDEX IF NOT EXISTS idx_category_user ON category (user_id)",
        "CREATE INDEX IF NOT EXISTS idx_budget_user ON budget (user_id)",
        "CREATE INDEX IF NOT EXISTS idx_shared_wallet ON shared_wallet (wallet_id)",
        "CREATE INDEX IF NOT EXISTS idx_shared_with ON shared_wallet (shared_with_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_shared_pair ON shared_wallet (wallet_id, shared_with_id)",
        "CREATE INDEX IF NOT EXISTS idx_recurring_user_due ON recurring_transaction (user_id, active, next_due)",
    ):
        try:
            db.session.execute(db.text(stmt))
        except Exception:
            db.session.rollback()  # mis. data lama duplikat untuk unique index
    db.session.execute(db.text(f"PRAGMA user_version={SCHEMA_VERSION}"))
    db.session.commit()

with app.app_context():
    db.create_all()
    _run_schema_migrations()


def _get_budget_period(budget):
    start = budget.start_date
    if not start:
        if budget.year and budget.month:
            start = date(int(budget.year), int(budget.month), 1)
        else:
            start = date.today()
    end = start + relativedelta(months=1)
    return start, end

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        confirm = request.form.get('confirm') or ''
        if auth_rate_limited(username):
            flash('Terlalu banyak percobaan, coba lagi beberapa menit lagi')
            return redirect(url_for('register'))
        if len(username) < 3 or len(username) > 50:
            record_auth_failure(username)
            flash('Username harus 3-50 karakter')
            return redirect(url_for('register'))
        if len(password) < 8:
            record_auth_failure(username)
            flash('Password minimal 8 karakter')
            return redirect(url_for('register'))
        if password != confirm:
            record_auth_failure(username)
            flash('Konfirmasi password tidak cocok')
            return redirect(url_for('register'))
        # Cek apakah username sudah ada
        existing_user = User.query.filter_by(username=username).first()
        if existing_user:
            record_auth_failure(username)
            flash(translate('Username sudah digunakan'))
            return redirect(url_for('register'))
        user = User(username=username)
        user.set_password(password)  # Hash password sebelum menyimpan
        db.session.add(user)
        db.session.flush()  # Dapatkan id user sebelum commit

        # Buat kategori default
        default_categories = [
            Category(name='Gaji', type='income', user_id=user.id),
            Category(name='Hadiah', type='income', user_id=user.id),
            Category(name='Makanan', type='expense', user_id=user.id),
            Category(name='Transport', type='expense', user_id=user.id),
            Category(name='Belanja', type='expense', user_id=user.id),
            Category(name='Tagihan', type='expense', user_id=user.id),
            Category(name='Transfer (Keluar)', type='expense', user_id=user.id),
            Category(name='Transfer (Masuk)', type='income', user_id=user.id),
            Category(name='Biaya Transfer', type='expense', user_id=user.id),
        ]
        db.session.add_all(default_categories)
        # Dompet bawaan agar pengguna baru bisa langsung mencatat transaksi
        db.session.add(Wallet(name='Dompet Utama', type='cash', balance=0, user_id=user.id))
        db.session.commit()
        flash(translate('Registrasi berhasil, silakan login'))
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        if auth_rate_limited(username):
            flash('Terlalu banyak percobaan login, coba lagi beberapa menit lagi')
            return render_template('login.html')
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(request.form.get('password') or ''):
            clear_auth_failures(username)
            # cek apakah user memilih "ingat saya"
            remember = True if request.form.get('remember') else False
            login_user(user, remember=remember)
            return redirect(url_for('dashboard'))
        record_auth_failure(username)
        flash(translate('Username atau password salah'))
    return render_template('login.html')

@app.route('/logout', methods=['POST'])
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/offline')
def offline():
    return render_template('offline.html')

@app.route('/.well-known/assetlinks.json')
def assetlinks():
    return send_from_directory(
        os.path.join(app.static_folder, '.well-known'),
        'assetlinks.json',
        mimetype='application/json'
    )

_STATIC_GZIP_CACHE = {}

@app.after_request
def configure_service_worker(response):
    if request.path == '/static/js/sw.js':
        response.headers['Service-Worker-Allowed'] = '/'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    elif request.path.startswith('/static/') and not request.path.startswith('/static/uploads/'):
        response.headers['Cache-Control'] = 'public, max-age=86400'
    # File statis CSS/JS: kompres manual (send_file memakai direct_passthrough)
    if (response.status_code == 200 and request.path.startswith('/static/')
            and request.path.endswith(('.css', '.js'))
            and 'gzip' in request.headers.get('Accept-Encoding', '')):
        import gzip as _gzip
        fpath = os.path.join(app.root_path, request.path.lstrip('/'))
        try:
            mtime = os.path.getmtime(fpath)
            cached = _STATIC_GZIP_CACHE.get(request.path)
            if not cached or cached[0] != mtime:
                with open(fpath, 'rb') as fh:
                    cached = (mtime, _gzip.compress(fh.read(), compresslevel=6))
                _STATIC_GZIP_CACHE[request.path] = cached
            response.direct_passthrough = False
            response.set_data(cached[1])
            response.headers['Content-Encoding'] = 'gzip'
            response.headers['Content-Length'] = str(len(cached[1]))
            response.headers['Vary'] = 'Accept-Encoding'
        except OSError:
            pass
    # Kompresi gzip untuk HTML/CSS/JS/JSON (penting lewat Funnel)
    if (response.status_code == 200 and not response.direct_passthrough
            and 'gzip' in request.headers.get('Accept-Encoding', '')
            and response.mimetype in ('text/html', 'text/css', 'application/javascript',
                                      'text/javascript', 'application/json')
            and 'Content-Encoding' not in response.headers):
        data = response.get_data()
        if len(data) > 1024:
            import gzip as _gzip
            compressed = _gzip.compress(data, compresslevel=6)
            if len(compressed) < len(data):
                response.set_data(compressed)
                response.headers['Content-Encoding'] = 'gzip'
                response.headers['Content-Length'] = str(len(compressed))
                response.headers['Vary'] = 'Accept-Encoding, Cookie'
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(self), microphone=(), geolocation=()')
    response.headers.setdefault('Content-Security-Policy', (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        "font-src 'self' data: https://cdn.jsdelivr.net https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; connect-src 'self' https://cdn.jsdelivr.net https://tessdata.projectnaptha.com; "
        "worker-src 'self' blob: https://cdn.jsdelivr.net; "
        "media-src 'self' blob:; frame-ancestors 'self'; base-uri 'self'; form-action 'self'"
    ))
    if _cookie_secure:
        response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    return response

@app.route('/')
@app.route('/dashboard')
@login_required
def dashboard():
    selected_month = request.args.get('month')
    trend_year = request.args.get('trend_year', type=int)

    if not selected_month:
        selected_month = normalize_wib_storage(now_wib()).strftime('%Y-%m')

    if not trend_year:
        trend_year = normalize_wib_storage(now_wib()).year

    dashboard_data = get_dashboard_data(current_user.id, selected_month, trend_year)

    total_income = float(dashboard_data.get('chart_income') or 0)
    total_expense = float(dashboard_data.get('chart_expense') or 0)
    recent_transactions = dashboard_data.get('recent_transactions') or []
    category_labels = dashboard_data.get('chart_category_labels') or []
    category_values = dashboard_data.get('chart_category_values') or []

    smart_insight = "Catat transaksi untuk insight"
    if recent_transactions or total_income > 0 or total_expense > 0:
        smart_insight = "Saldo masih stabil"

        top_expense_category = None
        if category_values:
            top_index = max(range(len(category_values)), key=lambda idx: float(category_values[idx] or 0))
            if float(category_values[top_index] or 0) > 0:
                top_expense_category = category_labels[top_index]

        transfer_total = sum(
            float(value or 0)
            for label, value in zip(category_labels, category_values)
            if 'transfer' in str(label or '').lower()
        )

        if total_expense > total_income:
            smart_insight = "Pengeluaran melebihi pemasukan"
        elif top_expense_category == "Belanja":
            smart_insight = "Belanja mendominasi pengeluaran"
        elif transfer_total > 0:
            smart_insight = "Transfer cukup sering bulan ini"
        elif len(recent_transactions) >= 5 and total_expense > (total_income * 0.7):
            smart_insight = "Pengeluaran harian cukup tinggi"

    hour_wib = normalize_wib_storage(now_wib()).hour
    if hour_wib < 11:
        greeting = 'Selamat pagi'
    elif hour_wib < 15:
        greeting = 'Selamat siang'
    elif hour_wib < 19:
        greeting = 'Selamat sore'
    else:
        greeting = 'Selamat malam'

    return render_template('index.html',
                           greeting=greeting,
                           month_delta=total_income - total_expense,
                           total_balance=dashboard_data['total_balance'],
                           income=dashboard_data['chart_income'],
                           expense=dashboard_data['chart_expense'],
                           category_labels=dashboard_data['chart_category_labels'],
                           category_values=dashboard_data['chart_category_values'],
                           recent_transactions=dashboard_data['recent_transactions'],
                           selected_month=dashboard_data['selected_month'],
                           trend_year=dashboard_data['trend_year'],
                           trend_labels=dashboard_data['trend_labels'],
                           trend_income=dashboard_data['trend_income_data'],
                           trend_expense=dashboard_data['trend_expense_data'],
                           smart_insight=smart_insight,
                           due_recurring=_due_recurring(current_user.id),
                           today=normalize_wib_storage(now_wib()).date())

@app.route('/categories')
@login_required
def categories():
    cats = Category.query.filter_by(user_id=current_user.id).all()
    return render_template('categories.html', categories=cats)

@app.route('/category/add', methods=['POST'])
@login_required
def add_category():
    name = (request.form.get('name') or '').strip()
    type_ = request.form.get('type')
    if not name or len(name) > 100 or type_ not in ('income', 'expense'):
        flash('Nama kategori harus 1-100 karakter dan tipe harus Pemasukan/Pengeluaran', 'danger')
        return redirect(url_for('categories'))
    cat = Category(name=name, type=type_, user_id=current_user.id)
    db.session.add(cat)
    db.session.commit()
    flash('Kategori ditambahkan')
    return redirect(url_for('categories'))

@app.route('/category/edit/<int:id>', methods=['POST'])
@login_required
def edit_category(id):
    cat = Category.query.get_or_404(id)
    if cat.user_id != current_user.id:
        flash(translate('Anda tidak memiliki akses'))
        return redirect(url_for('categories'))
    name = (request.form.get('name') or '').strip()
    type_ = request.form.get('type')
    if not name or len(name) > 100 or type_ not in ('income', 'expense'):
        flash('Nama kategori harus 1-100 karakter dan tipe harus Pemasukan/Pengeluaran', 'danger')
        return redirect(url_for('categories'))
    if type_ != cat.type and (Transaction.query.filter_by(category_id=cat.id).count()
                               or Budget.query.filter_by(category_id=cat.id).count()):
        flash('Tipe kategori yang sudah dipakai tidak dapat diubah', 'danger')
        return redirect(url_for('categories'))
    cat.name = name
    cat.type = type_
    db.session.commit()
    flash(translate('Kategori diperbarui'))
    return redirect(url_for('categories'))

@app.route('/category/delete/<int:id>', methods=['POST'])
@login_required
def delete_category(id):
    cat = Category.query.get_or_404(id)
    if cat.user_id != current_user.id:
        flash(translate('Anda tidak memiliki akses'))
        return redirect(url_for('categories'))
    tx_count = Transaction.query.filter_by(category_id=cat.id).count()
    budget_count = Budget.query.filter_by(category_id=cat.id).count()
    if tx_count or budget_count:
        flash(f'Kategori masih dipakai {tx_count} transaksi dan {budget_count} anggaran, tidak dapat dihapus', 'danger')
        return redirect(url_for('categories'))
    db.session.delete(cat)
    db.session.commit()
    flash(translate('Kategori dihapus'))
    return redirect(url_for('categories'))

@app.route('/wallets')
@login_required
def wallets():
    owned = Wallet.query.filter_by(user_id=current_user.id).all()
    # Dompet yang dibagikan kepada saya
    shared = SharedWallet.query.filter_by(shared_with_id=current_user.id).all()
    return render_template('wallets.html', owned=owned, shared=shared)

@app.route('/wallet/add', methods=['POST'])
@login_required
def add_wallet():
    name = request.form['name']
    type_ = request.form['type']
    try:
        balance = parse_positive_amount(request.form['balance'], 'Saldo awal', allow_zero=True)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('wallets'))
    try:
        create_wallet(current_user.id, name, type_, balance)
        logger.info(f"Wallet created: user={current_user.id}, name={name}")
        flash('Dompet ditambahkan')
    except Exception:
        logger.error('Wallet create error', exc_info=True)
        flash('Gagal menambahkan dompet', 'danger')
    return redirect(url_for('wallets'))

@app.route('/wallet/edit/<int:id>', methods=['POST'])
@login_required
def edit_wallet(id):
    wallet = Wallet.query.get_or_404(id)
    try:
        balance = parse_positive_amount(request.form['balance'], 'Saldo', allow_zero=True)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('wallets'))

    try:
        update_wallet(wallet, current_user.id, request.form['name'], request.form['type'], balance)
        logger.info(f"Wallet updated: user={current_user.id}, wallet_id={wallet.id}")
        flash('Dompet diperbarui')
    except ValueError as exc:
        flash(str(exc), 'danger')
    except Exception:
        logger.error('Wallet update error', exc_info=True)
        flash('Gagal memperbarui dompet', 'danger')
    return redirect(url_for('wallets'))

@app.route('/wallet/delete/<int:id>', methods=['POST'])
@login_required
def delete_wallet(id):
    wallet = Wallet.query.get_or_404(id)
    try:
        delete_wallet_service(wallet, current_user.id)
        logger.info(f"Wallet deleted: user={current_user.id}, wallet_id={id}")
        flash('Dompet dihapus')
    except ValueError as exc:
        flash(str(exc), 'danger')
    except Exception:
        logger.error('Wallet delete error', exc_info=True)
        flash('Gagal menghapus dompet', 'danger')
    return redirect(url_for('wallets'))

@app.route('/transactions')
@login_required
def transactions():
    # filter parameters
    category_filter = request.args.get('category_id', type=int)
    wallet_filter = request.args.get('wallet_id', type=int)
    start_date = request.args.get('start_date')  # expected YYYY-MM-DD
    end_date = request.args.get('end_date')      # expected YYYY-MM-DD
    type_filter = (request.args.get('type') or '').strip()
    search = request.args.get('search', '')
    page = max(request.args.get('page', 1, type=int), 1)
    per_page = request.args.get('per_page', 10, type=int)
    per_page = min(max(per_page, 1), 100)

    filters = {
        'category_id': category_filter,
        'wallet_id': wallet_filter,
        'start_date': start_date,
        'end_date': end_date,
        'type': type_filter,
        'search': search,
    }

    query = get_filtered_transactions(current_user.id, filters)
    trans = query.order_by(Transaction.date.desc()).paginate(
        page=page,
        per_page=per_page,
        error_out=False,
    )
    categories = Category.query.filter_by(user_id=current_user.id).all()
    wallets = Wallet.query.filter_by(user_id=current_user.id).all()
    # Tambahkan dompet bersama yang memiliki izin 'add'
    shared_wallets = SharedWallet.query.filter_by(shared_with_id=current_user.id, permission='add').all()
    shared_wallet_objects = [sw.wallet for sw in shared_wallets]
    all_wallets = wallets + shared_wallet_objects
    pagination_params = {
        'category_id': category_filter,
        'wallet_id': wallet_filter,
        'start_date': start_date,
        'end_date': end_date,
        'type': type_filter,
        'search': search,
        'per_page': per_page,
    }
    pagination_query = urlencode({
        key: value for key, value in pagination_params.items()
        if value not in (None, '')
    })
    return render_template('transactions.html', transactions=trans, categories=categories, wallets=all_wallets,
                           category_filter=category_filter, wallet_filter=wallet_filter,
                           start_date=start_date, end_date=end_date, type_filter=type_filter, search=search,
                           per_page=per_page, pagination_query=pagination_query)


@app.route('/report/preview')
@login_required
def report_preview():
    filters = {
        'category_id': request.args.get('category_id', type=int),
        'wallet_id': request.args.get('wallet_id', type=int),
        'start_date': request.args.get('start_date'),
        'end_date': request.args.get('end_date'),
        'type': (request.args.get('type') or '').strip(),
        'search': request.args.get('search', ''),
    }

    transactions = get_filtered_transactions(current_user.id, filters).order_by(Transaction.date.desc()).limit(100).all()
    totals = calculate_transaction_totals(transactions)

    return render_template(
        'report_preview.html',
        transactions=transactions,
        filters=filters,
        total_income=totals['total_income'],
        total_expense=totals['total_expense'],
        net_total=totals['net_total'],
    )


def _redirect_back(default_endpoint='transactions'):
    """Kembali ke halaman asal (same-host) setelah aksi, agar konteks tidak hilang."""
    from urllib.parse import urlparse
    referrer = request.referrer or ''
    parsed = urlparse(referrer)
    if parsed.netloc == request.host and parsed.path not in ('', '/login', '/register'):
        return redirect(parsed.path + (('?' + parsed.query) if parsed.query else ''))
    return redirect(url_for(default_endpoint))

@app.route('/transaction/add', methods=['POST'])
@login_required
def add_transaction():
    try:
        amount = parse_positive_amount(request.form.get('amount'))
    except ValueError as exc:
        flash(str(exc), 'danger')
        return _redirect_back()

    desc = request.form['description']
    ttype = request.form['type']

    try:
        cat_id = int(request.form['category_id'])
        wallet_id = int(request.form['wallet_id'])
        trans_date = parse_transaction_datetime(request.form.get('date'))
    except (TypeError, ValueError) as exc:
        flash(str(exc), 'danger')
        return _redirect_back()

    try:
        create_transaction(
            user_id=current_user.id,
            wallet_id=wallet_id,
            amount=amount,
            category_id=cat_id,
            description=desc,
            transaction_type=ttype,
            date=trans_date,
        )
        logger.info(f"Transaction created: user={current_user.id}, amount={amount}")
        flash(translate('Transaksi disimpan'))
    except Exception as exc:
        logger.error('Transaction create error', exc_info=True)
        flash(str(exc), 'danger')
    return _redirect_back()

@app.route('/transaction/edit/<int:id>', methods=['POST'])
@login_required
def edit_transaction(id):
    trans = Transaction.query.get_or_404(id)
    try:
        trans_date = parse_transaction_datetime(request.form.get('date'))
        new_amount = parse_positive_amount(request.form.get('amount'))
        new_category_id = int(request.form['category_id'])
        new_wallet_id = int(request.form['wallet_id'])
        new_type = request.form['type']
    except (TypeError, ValueError) as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('transactions'))
    
    try:
        update_transaction(
            transaction=trans,
            user_id=current_user.id,
            wallet_id=new_wallet_id,
            amount=new_amount,
            category_id=new_category_id,
            description=request.form['description'],
            transaction_type=new_type,
            date=trans_date,
        )
        logger.info(f"Transaction updated: user={current_user.id}, transaction_id={id}, amount={new_amount}")
        flash(translate('Transaksi diperbarui'))
    except Exception as exc:
        logger.error('Transaction update error', exc_info=True)
        flash(str(exc), 'danger')
    return redirect(url_for('transactions'))

@app.route('/transaction/delete/<int:id>', methods=['POST'])
@login_required
def delete_transaction(id):
    trans = Transaction.query.get_or_404(id)
    try:
        delete_transaction_service(trans, current_user.id)
        logger.info(f"Transaction deleted: user={current_user.id}, transaction_id={id}")
        flash(translate('Transaksi dihapus'))
    except Exception as exc:
        logger.error('Transaction delete error', exc_info=True)
        flash(str(exc), 'danger')
    return redirect(url_for('transactions'))

# --- Transaksi berulang + pengingat tagihan ---
FREQUENCY_LABELS = {'weekly': 'Mingguan', 'monthly': 'Bulanan', 'yearly': 'Tahunan'}


def _advance_due(item):
    """Geser next_due satu periode, menjaga tanggal asal (anchor_day)."""
    import calendar as _cal
    d = item.next_due
    anchor = item.anchor_day or d.day
    if item.frequency == 'weekly':
        return d + timedelta(days=7)
    if item.frequency == 'yearly':
        year, month = d.year + 1, d.month
    else:
        year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    day = min(anchor, _cal.monthrange(year, month)[1])
    return date(year, month, day)


def _due_recurring(user_id, within_days=3):
    today = normalize_wib_storage(now_wib()).date()
    return (RecurringTransaction.query
            .filter_by(user_id=user_id, active=True)
            .filter(RecurringTransaction.next_due <= today + timedelta(days=within_days))
            .order_by(RecurringTransaction.next_due).all())


@app.context_processor
def inject_recurring_due_count():
    if current_user.is_authenticated:
        today = normalize_wib_storage(now_wib()).date()
        count = (RecurringTransaction.query
                 .filter_by(user_id=current_user.id, active=True)
                 .filter(RecurringTransaction.next_due <= today).count())
        return {'recurring_due_count': count}
    return {'recurring_due_count': 0}


def _recurring_form_data():
    """Validasi form transaksi berulang. Mengembalikan dict atau None (+flash)."""
    description = (request.form.get('description') or '').strip()
    type_ = request.form.get('type')
    frequency = request.form.get('frequency')
    if not description or len(description) > 200:
        flash('Nama harus 1-200 karakter', 'danger'); return None
    if type_ not in ('income', 'expense'):
        flash('Tipe harus Pemasukan/Pengeluaran', 'danger'); return None
    if frequency not in FREQUENCY_LABELS:
        flash('Frekuensi tidak valid', 'danger'); return None
    try:
        amount = parse_positive_amount(request.form.get('amount'))
    except ValueError as e:
        flash(str(e), 'danger'); return None
    try:
        next_due = datetime.strptime(request.form.get('next_due') or '', '%Y-%m-%d').date()
    except ValueError:
        flash('Tanggal jatuh tempo tidak valid', 'danger'); return None
    wallet = Wallet.query.filter_by(id=request.form.get('wallet_id', type=int),
                                    user_id=current_user.id).first()
    if not wallet:
        flash('Dompet tidak ditemukan', 'danger'); return None
    category = Category.query.filter_by(id=request.form.get('category_id', type=int),
                                        user_id=current_user.id).first()
    if not category or category.type != type_:
        flash('Kategori tidak sesuai tipe transaksi', 'danger'); return None
    return {'description': description, 'type': type_, 'frequency': frequency,
            'amount': amount, 'next_due': next_due, 'anchor_day': next_due.day,
            'wallet_id': wallet.id, 'category_id': category.id}


@app.route('/recurring')
@login_required
def recurring():
    items = (RecurringTransaction.query.filter_by(user_id=current_user.id)
             .order_by(RecurringTransaction.active.desc(), RecurringTransaction.next_due).all())
    today = normalize_wib_storage(now_wib()).date()
    return render_template(
        'recurring.html', items=items, today=today,
        frequency_labels=FREQUENCY_LABELS,
        wallets=Wallet.query.filter_by(user_id=current_user.id).order_by(Wallet.name).all(),
        categories=Category.query.filter_by(user_id=current_user.id).order_by(Category.name).all())


@app.route('/recurring/add', methods=['POST'])
@login_required
def add_recurring():
    data = _recurring_form_data()
    if data:
        db.session.add(RecurringTransaction(user_id=current_user.id, **data))
        db.session.commit()
        flash('Transaksi berulang ditambahkan')
    return redirect(url_for('recurring'))


@app.route('/recurring/edit/<int:id>', methods=['POST'])
@login_required
def edit_recurring(id):
    item = RecurringTransaction.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    data = _recurring_form_data()
    if data:
        for key, value in data.items():
            setattr(item, key, value)
        db.session.commit()
        flash('Transaksi berulang diperbarui')
    return redirect(url_for('recurring'))


@app.route('/recurring/delete/<int:id>', methods=['POST'])
@login_required
def delete_recurring(id):
    item = RecurringTransaction.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    db.session.delete(item)
    db.session.commit()
    flash('Transaksi berulang dihapus')
    return redirect(url_for('recurring'))


@app.route('/recurring/toggle/<int:id>', methods=['POST'])
@login_required
def toggle_recurring(id):
    item = RecurringTransaction.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    item.active = not item.active
    db.session.commit()
    flash('Pengingat diaktifkan' if item.active else 'Pengingat dijeda')
    return redirect(url_for('recurring'))


@app.route('/recurring/post/<int:id>', methods=['POST'])
@login_required
def post_recurring(id):
    """Catat transaksi berulang sekarang, lalu geser jatuh tempo satu periode."""
    item = RecurringTransaction.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    try:
        create_transaction(current_user.id, item.wallet_id, item.amount,
                           item.category_id, item.description, item.type)
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(request.referrer or url_for('recurring'))
    item.last_posted = normalize_wib_storage(now_wib()).date()
    item.next_due = _advance_due(item)
    db.session.commit()
    flash(f"{item.description} tercatat, berikutnya {item.next_due.strftime('%d %b %Y')}")
    return redirect(request.referrer or url_for('recurring'))


@app.route('/recurring/skip/<int:id>', methods=['POST'])
@login_required
def skip_recurring(id):
    item = RecurringTransaction.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    item.next_due = _advance_due(item)
    db.session.commit()
    flash(f"{item.description} dilewati, berikutnya {item.next_due.strftime('%d %b %Y')}")
    return redirect(request.referrer or url_for('recurring'))


@app.route('/budgets')
@login_required
def budgets():
    budgets = Budget.query.filter_by(user_id=current_user.id).order_by(Budget.start_date.desc(), Budget.id.desc()).all()
    categories = Category.query.filter_by(user_id=current_user.id).all()

    budget_data = []
    for budget in budgets:
        start_date, end_date = _get_budget_period(budget)
        transactions = Transaction.query.filter(
            Transaction.user_id == current_user.id,
            Transaction.category_id == budget.category_id,
            Transaction.date >= start_date,
            Transaction.date < end_date,
        ).all()
        total_expense = sum(
            t.amount for t in transactions
            if t.type == 'expense'
        )
        total_income = sum(
            t.amount for t in transactions
            if t.type == 'income'
        )
        remaining = budget.amount - total_expense
        net = total_income - total_expense
        today = normalize_wib_storage(now_wib()).date()
        days_left = max((end_date - max(today, start_date)).days, 0)
        per_day = (remaining / days_left) if days_left > 0 and remaining > 0 else 0

        budget_data.append({
            'budget': budget,
            'terpakai': float(total_expense),
            'total_expense': float(total_expense),
            'total_income': float(total_income),
            'remaining': float(remaining),
            'net': float(net),
            'start_date': start_date,
            'end_date': end_date,
            'days_left': days_left,
            'per_day': float(per_day),
        })

    return render_template('budgets.html', budget_data=budget_data, categories=categories)

@app.route('/budget/add', methods=['POST'])
@login_required
def add_budget():
    try:
        cat_id = int(request.form['category_id'])
    except (TypeError, ValueError):
        flash(translate('Kategori tidak valid'), 'danger')
        return redirect(url_for('budgets'))
    category = Category.query.get(cat_id)
    if not category or category.user_id != current_user.id:
        flash(translate('Kategori tidak valid'), 'danger')
        return redirect(url_for('budgets'))
    start_date_raw = request.form.get('start_date')
    if not start_date_raw:
        return "Tanggal wajib diisi"

    try:
        start_date = datetime.strptime(start_date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash('Format tanggal tidak valid', 'danger')
        return redirect(url_for('budgets'))

    try:
        amount = parse_positive_amount(request.form.get('amount'))
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('budgets'))

    new_budget = Budget(
        user_id=current_user.id,
        category_id=cat_id,
        amount=amount,
        start_date=start_date,
        month=start_date.month,
        year=start_date.year,
    )
    db.session.add(new_budget)
    db.session.commit()
    flash(translate('Anggaran disimpan'))
    return redirect(url_for('budgets'))

@app.route('/budget/delete/<int:id>', methods=['POST'])
@login_required
def delete_budget(id):
    budget = Budget.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    db.session.delete(budget)
    db.session.commit()
    flash(translate('Anggaran dihapus'))
    return redirect(url_for('budgets'))

@app.route('/api/budget-details/<int:budget_id>')
@login_required
def budget_details(budget_id):
    budget = Budget.query.filter_by(id=budget_id, user_id=current_user.id).first_or_404()
    start_date, end_date = _get_budget_period(budget)
    transactions = Transaction.query.filter(
        Transaction.user_id == current_user.id,
        Transaction.category_id == budget.category_id,
        Transaction.date >= start_date,
        Transaction.date < end_date,
    ).order_by(Transaction.date.desc()).all()

    total_expense = sum(
        t.amount for t in transactions
        if t.type == 'expense'
    )
    total_income = sum(
        t.amount for t in transactions
        if t.type == 'income'
    )
    remaining = budget.amount - total_expense
    net = total_income - total_expense

    data = {
        'budget_category': budget.category.name,
        'budget_amount': budget.amount,
        'start_date': start_date.strftime('%d/%m/%Y'),
        'end_date': (end_date - relativedelta(days=1)).strftime('%d/%m/%Y'),
        'total_expense': float(total_expense),
        'total_income': float(total_income),
        'remaining': float(remaining),
        'net': float(net),
        'transactions': [{
            'date': to_wib(t.date).strftime('%d/%m/%Y'),
            'description': t.description,
            'amount': float(t.amount),
            'wallet': t.wallet.name
        } for t in transactions]
    }
    return jsonify(data)

@app.route('/export/budget-pdf/<int:budget_id>')
@login_required
def export_budget_pdf(budget_id):
    budget = Budget.query.filter_by(id=budget_id, user_id=current_user.id).first_or_404()
    start_date, end_date = _get_budget_period(budget)
    transactions = Transaction.query.filter(
        Transaction.user_id == current_user.id,
        Transaction.category_id == budget.category_id,
        Transaction.date >= start_date,
        Transaction.date < end_date,
    ).order_by(Transaction.date.asc()).all()

    total_expense = sum(
        t.amount for t in transactions
        if t.type == 'expense'
    )
    total_income = sum(
        t.amount for t in transactions
        if t.type == 'income'
    )
    remaining = budget.amount - total_expense
    net = total_income - total_expense
    
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=portrait(letter), 
                            rightMargin=50, leftMargin=50, 
                            topMargin=50, bottomMargin=50)
    elements = []
    
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'TitleStyle',
        parent=styles['Heading1'],
        fontSize=18,
        spaceAfter=20,
        alignment=1, # Center
        textColor=colors.HexColor("#1e40af")
    )
    
    subtitle_style = ParagraphStyle(
        'SubtitleStyle',
        parent=styles['Normal'],
        fontSize=12,
        spaceAfter=12,
        alignment=1, # Center
        textColor=colors.grey
    )
    
    section_title_style = ParagraphStyle(
        'SectionTitle',
        parent=styles['Heading2'],
        fontSize=14,
        spaceBefore=15,
        spaceAfter=10,
        textColor=colors.HexColor("#1e40af"),
        borderPadding=5,
        borderWidth=0,
        borderStyle=None
    )

    normal_style = styles['Normal']
    
    # Header
    elements.append(Paragraph("Laporan Detail Anggaran", title_style))
    elements.append(Paragraph(f"Periode: {start_date.strftime('%d/%m/%Y')} - {(end_date - relativedelta(days=1)).strftime('%d/%m/%Y')}", subtitle_style))
    elements.append(Spacer(1, 0.2 * inch))
    
    # Summary Info
    summary_data = [
        [Paragraph("<b>Kategori</b>", normal_style), f": {budget.category.name}"],
        [Paragraph("<b>Target Anggaran</b>", normal_style), f": Rp {format_rupiah(budget.amount)}"],
        [Paragraph("<b>Total Pengeluaran</b>", normal_style), f": Rp {format_rupiah(total_expense)}"],
        [Paragraph("<b>Total Pemasukan</b>", normal_style), f": Rp {format_rupiah(total_income)}"],
        [Paragraph("<b>Sisa Anggaran</b>", normal_style), f": Rp {format_rupiah(remaining)}"],
        [Paragraph("<b>Selisih (Informasi)</b>", normal_style), f": Rp {format_rupiah(net)}"],
        [Paragraph("<b>Status</b>", normal_style), f": {'Melebihi' if total_expense > budget.amount else 'Aman'}"]
    ]
    
    summary_table = Table(summary_data, colWidths=[1.5*inch, 4*inch])
    summary_table.setStyle(TableStyle([
        ('ALIGN', (0,0), (-1,-1), 'LEFT'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('TEXTCOLOR', (1,2), (1,2), colors.red if total_expense > budget.amount else colors.green),
        ('TEXTCOLOR', (1,3), (1,3), colors.green),
        ('TEXTCOLOR', (1,5), (1,5), colors.green if net >= 0 else colors.red),
        ('FONTNAME', (0,0), (-1,-1), 'Helvetica'),
        ('FONTSIZE', (0,0), (-1,-1), 11),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
    ]))
    elements.append(summary_table)
    elements.append(Spacer(1, 0.3 * inch))
    
    # Transactions Table
    elements.append(Paragraph("Rincian Transaksi", section_title_style))
    
    table_data = [['Tanggal', 'Deskripsi', 'Dompet', 'Jumlah']]
    for t in transactions:
        table_data.append([
            to_wib(t.date).strftime('%d/%m/%Y'),
            Paragraph(xml_escape(t.description or ''), normal_style),
            t.wallet.name,
            f"Rp {format_rupiah(t.amount)}"
        ])
    
    if len(transactions) == 0:
        table_data.append(['-', 'Tidak ada transaksi', '-', '-'])

    t_table = Table(table_data, colWidths=[1.0*inch, 2.5*inch, 1.2*inch, 1.3*inch])
    t_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1e40af")),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('ALIGN', (0,0), (-1,0), 'CENTER'),
        ('ALIGN', (3,1), (3,-1), 'RIGHT'),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE', (0,0), (-1,0), 10),
        ('BOTTOMPADDING', (0,0), (-1,0), 10),
        ('TOPPADDING', (0,0), (-1,0), 10),
        ('GRID', (0,0), (-1,-1), 0.5, colors.grey),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.whitesmoke, colors.white])
    ]))
    elements.append(t_table)
    
    # Footer
    elements.append(Spacer(1, 0.5 * inch))
    footer_text = f"Dicetak pada: {now_wib().strftime('%d/%m/%Y %H:%M:%S')}"
    elements.append(Paragraph(footer_text, ParagraphStyle('Footer', parent=styles['Italic'], alignment=2, fontSize=8)))

    doc.build(elements)
    buffer.seek(0)
    filename = f"Laporan_Anggaran_{budget.category.name}_{start_date.strftime('%Y%m%d')}.pdf"
    return send_file(buffer, download_name=filename, as_attachment=True)

@app.route('/reports')
@login_required
def reports():
    now = normalize_wib_storage(now_wib())
    start_raw = request.args.get('start_date') or now.replace(day=1).strftime('%Y-%m-%d')
    end_raw = request.args.get('end_date') or now.strftime('%Y-%m-%d')
    filters = {'start_date': start_raw, 'end_date': end_raw}
    query = get_filtered_transactions(current_user.id, filters)
    agg = query.with_entities(
        db.func.count(Transaction.id),
        db.func.sum(db.case((Transaction.type == 'income', Transaction.amount), else_=0)),
        db.func.sum(db.case((Transaction.type == 'expense', Transaction.amount), else_=0)),
    ).first()
    totals = {'total_income': float(agg[1] or 0), 'total_expense': float(agg[2] or 0)}
    return render_template(
        'reports.html',
        report_transactions=query.order_by(Transaction.date.desc()).limit(100).all(),
        report_total=agg[0] or 0,
        report_income=totals['total_income'],
        report_expense=totals['total_expense'],
        start_date=start_raw, end_date=end_raw,
    )



def _resolve_via_public_dns(host):
    """Fallback DNS publik (UDP 1.1.1.1) bila resolver lokal gagal."""
    import socket
    import struct
    query = struct.pack('>HHHHHH', 0x1234, 0x0100, 1, 0, 0, 0)
    for part in host.encode().split(b'.'):
        query += bytes([len(part)]) + part
    query += b'\x00' + struct.pack('>HH', 1, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(5)
    try:
        sock.sendto(query, ('1.1.1.1', 53))
        data, _ = sock.recvfrom(2048)
    finally:
        sock.close()
    answers = struct.unpack('>H', data[6:8])[0]
    pos = 12
    while data[pos] != 0:
        pos += data[pos] + 1
    pos += 5
    for _ in range(answers):
        if data[pos] & 0xC0 == 0xC0:
            pos += 2
        else:
            while data[pos] != 0:
                pos += data[pos] + 1
            pos += 1
        rtype, _rclass, _ttl, rdlen = struct.unpack('>HHIH', data[pos:pos + 10])
        pos += 10
        if rtype == 1 and rdlen == 4:
            return socket.inet_ntoa(data[pos:pos + 4])
        pos += rdlen
    return None


def _post_json_https(host, path, payload, headers, timeout=45):
    """POST JSON HTTPS; bila DNS lokal gagal, resolve lewat DNS publik."""
    import http.client
    import socket
    import ssl
    try:
        socket.gethostbyname(host)
        conn = http.client.HTTPSConnection(host, 443, timeout=timeout)
    except OSError:
        ip = _resolve_via_public_dns(host)
        if not ip:
            raise
        raw = socket.create_connection((ip, 443), timeout=timeout)
        wrapped = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        conn = http.client.HTTPSConnection(host, 443, timeout=timeout)
        conn.sock = wrapped
    try:
        conn.request('POST', path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read().decode()
    finally:
        conn.close()

# --- Scan struk AI vision (OpenRouter), fallback OCR di browser ---
_SCAN_MODELS = [
    'openrouter/free',
    'nvidia/nemotron-3.5-super-vl:free',
    'google/gemma-4-26b-a4b-it:free',
    'google/gemma-4-31b-it:free',
    'nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free',
    'particle-ai/particle-1:free',
]

@app.route('/api/scan-receipt', methods=['POST'])
@login_required
def scan_receipt_ai():
    import json as _json
    import urllib.request
    import urllib.error
    api_key = os.environ.get('OPENROUTER_API_KEY', '').strip()
    if not api_key:
        return jsonify({'ok': False, 'error': 'no_key'}), 503
    data = request.get_json(silent=True) or {}
    image = data.get('image') or ''
    if not image.startswith('data:image/') or len(image) > 6_000_000:
        return jsonify({'ok': False, 'error': 'bad_image'}), 400
    prompt = (
        'Gambar ini adalah bukti pembayaran/pembelian dari Indonesia. Bisa berupa '
        'struk kertas toko (Indomaret, Alfamart, supermarket, warung, restoran, SPBU), '
        'screenshot e-receipt, screenshot marketplace (Shopee, Tokopedia, Lazada, TikTok Shop), '
        'screenshot e-wallet (GoPay, OVO, DANA, ShopeePay, LinkAja), m-banking/transfer bank, '
        'QRIS, tagihan (listrik, air, internet, pulsa, e-money), atau riwayat transaksi aplikasi. '
        'Baca dengan teliti, jangan mengarang angka yang tidak terlihat. '
        'Balas HANYA JSON valid tanpa markdown, format: '
        '{"merchant": string|null, "date": "YYYY-MM-DD"|null, "total": number|null, '
        '"items": [{"name": string, "price": number}], "category": string|null}. '
        'merchant: nama toko/penjual/penerima; bila tidak ada, nama aplikasinya. '
        'total: jumlah akhir yang benar-benar dibayar/dipotong dari saldo, setelah diskon, '
        'voucher, ongkir, dan biaya layanan. BUKAN subtotal sebelum diskon, BUKAN harga coret, '
        'BUKAN uang tunai yang diserahkan, BUKAN kembalian, BUKAN sisa saldo, BUKAN limit. '
        'Pada screenshot marketplace, total biasanya berlabel Total Pesanan/Total Pembayaran/'
        'Total Bayar. Pada e-wallet/m-banking, total adalah nominal transaksi keluar. '
        'items: rincian barang/layanan beserta harga akhirnya bila terlihat; kosongkan bila tidak ada. '
        'date: tanggal transaksi; ubah format Indonesia seperti 28 Des 2026 atau 28/12/2026 '
        'menjadi YYYY-MM-DD. category pilih salah satu: Makanan, Belanja, Transportasi, '
        'Kesehatan, Hiburan, Tagihan, Lainnya, berdasarkan isi pembelian. '
        'Angka dalam rupiah tanpa pemisah ribuan, contoh 11000 bukan 11.000. '
        'Bila total tidak terlihat sama sekali, isi total null.'
    )
    last_error = 'ai_failed'
    for model in _SCAN_MODELS:
        payload = _json.dumps({
            'model': model,
            'messages': [{'role': 'user', 'content': [
                {'type': 'text', 'text': prompt},
                {'type': 'image_url', 'image_url': {'url': image}},
            ]}],
            'max_tokens': 800,
            'temperature': 0,
        }).encode()
        try:
            status, text = _post_json_https(
                'openrouter.ai', '/api/v1/chat/completions', payload,
                {'Authorization': 'Bearer ' + api_key,
                 'Content-Type': 'application/json',
                 'X-Title': 'Finance App Scan Struk'})
            if status != 200:
                last_error = 'http_%s' % status
                continue
            body = _json.loads(text)
        except Exception:
            last_error = 'network'
            continue
        try:
            content = body['choices'][0]['message']['content']
            content = re.sub(r'^```(?:json)?|```$', '', content.strip(), flags=re.M)
            parsed = _json.loads(content[content.index('{'):content.rindex('}') + 1])
        except Exception:
            last_error = 'parse'
            continue
        total = parsed.get('total')
        if not isinstance(total, (int, float)) or total <= 0:
            last_error = 'no_total'
            continue
        items = []
        for it in (parsed.get('items') or [])[:30]:
            if isinstance(it, dict) and it.get('name'):
                price = it.get('price')
                items.append({'name': str(it['name'])[:80],
                              'price': float(price) if isinstance(price, (int, float)) else None})
        date = parsed.get('date')
        if not (isinstance(date, str) and re.match(r'^\d{4}-\d{2}-\d{2}$', date)):
            date = None
        return jsonify({'ok': True, 'model': model,
                        'merchant': (str(parsed['merchant'])[:80] if parsed.get('merchant') else None),
                        'date': date, 'total': float(total), 'items': items,
                        'category': parsed.get('category')})
    return jsonify({'ok': False, 'error': last_error}), 502

@app.route('/api/chart-data')
@login_required
def chart_data():
    from sqlalchemy import func, extract
    now = normalize_wib_storage(now_wib())
    data = db.session.query(Category.name, func.sum(Transaction.amount)).\
           join(Transaction).\
           filter(own_scope_filter(current_user.id),
                  Transaction.type == 'expense',
                  extract('month', Transaction.date) == now.month,
                  extract('year', Transaction.date) == now.year).\
           group_by(Category.id).all()
    return jsonify({'labels': [d[0] for d in data], 'values': [float(d[1]) for d in data]})

@app.route('/api/income-expense-data')
@login_required
def income_expense_data():
    from sqlalchemy import func, extract
    now = normalize_wib_storage(now_wib())
    
    # Get monthly income and expense totals
    income = db.session.query(func.sum(Transaction.amount)).\
             filter(own_scope_filter(current_user.id),
                    Transaction.type == 'income',
                    extract('month', Transaction.date) == now.month,
                    extract('year', Transaction.date) == now.year).scalar() or 0
    
    expense = db.session.query(func.sum(Transaction.amount)).\
              filter(own_scope_filter(current_user.id),
                     Transaction.type == 'expense',
                     extract('month', Transaction.date) == now.month,
                     extract('year', Transaction.date) == now.year).scalar() or 0
    
    return jsonify({
        'labels': ['Pemasukan', 'Pengeluaran'],
        'income': float(income),
        'expense': float(expense)
    })

@app.route('/api/income-expense-line')
@login_required
def income_expense_line():
    from sqlalchemy import func, extract
    now = normalize_wib_storage(now_wib())
    labels = []
    incomes = []
    expenses = []
    # last 6 months
    for i in range(5, -1, -1):
        year = now.year
        month = now.month - i
        while month <= 0:
            month += 12
            year -= 1
        label = f"{month}/{year}"
        inc = db.session.query(func.sum(Transaction.amount)).filter(
            Transaction.user_id == current_user.id,
            Transaction.type == 'income',
            extract('month', Transaction.date) == month,
            extract('year', Transaction.date) == year
        ).scalar() or 0
        exp = db.session.query(func.sum(Transaction.amount)).filter(
            Transaction.user_id == current_user.id,
            Transaction.type == 'expense',
            extract('month', Transaction.date) == month,
            extract('year', Transaction.date) == year
        ).scalar() or 0
        labels.append(label)
        incomes.append(float(inc))
        expenses.append(float(exp))
    return jsonify({'labels': labels, 'income': incomes, 'expense': expenses})

@app.route('/api/cashflow-data')
@login_required
def cashflow_data():
    now = normalize_wib_storage(now_wib())
    start = now - timedelta(days=30)
    transactions = Transaction.query.filter(own_scope_filter(current_user.id),
                                         Transaction.date >= start).order_by(Transaction.date).all()
    labels = []
    balances = []
    bal = 0
    for t in transactions:
        if t.type == 'income':
            bal += t.amount
        else:
            bal -= t.amount
        labels.append(to_wib(t.date).strftime('%d/%m'))
        balances.append(bal)
    return jsonify({'labels': labels, 'balance': balances})

@app.route('/export/excel')
@login_required
def export_excel():
    filters = {
        'category_id': request.args.get('category_id', type=int),
        'wallet_id': request.args.get('wallet_id', type=int),
        'start_date': request.args.get('start_date'),
        'end_date': request.args.get('end_date'),
        'type': (request.args.get('type') or '').strip(),
        'search': request.args.get('search', ''),
    }
    transactions = get_filtered_transactions(current_user.id, filters).order_by(Transaction.date.desc()).all()
    
    # Create a new workbook and select the active sheet
    wb = Workbook()
    ws = wb.active
    ws.title = 'Transaksi'
    
    # Define header style
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_alignment = Alignment(horizontal="center", vertical="center")
    
    # Add headers
    headers = ['Tanggal', 'Deskripsi', 'Jumlah', 'Tipe', 'Kategori', 'Dompet']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
    
    # Add data rows
    for row_num, transaction in enumerate(transactions, 2):
        ws.cell(row=row_num, column=1).value = to_wib(transaction.date).strftime('%Y-%m-%d %H:%M')
        ws.cell(row=row_num, column=2).value = safe_spreadsheet_cell(transaction.description)
        ws.cell(row=row_num, column=3).value = transaction.amount
        ws.cell(row=row_num, column=4).value = 'Pemasukan' if transaction.type == 'income' else 'Pengeluaran'
        ws.cell(row=row_num, column=5).value = safe_spreadsheet_cell(transaction.category.name)
        ws.cell(row=row_num, column=6).value = safe_spreadsheet_cell(transaction.wallet.name)
    
    # Adjust column widths
    ws.column_dimensions['A'].width = 18
    ws.column_dimensions['B'].width = 25
    ws.column_dimensions['C'].width = 12
    ws.column_dimensions['D'].width = 12
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 15
    
    # Save to BytesIO
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, download_name='laporan_keuangan.xlsx', as_attachment=True)

@app.route('/export/pdf')
@login_required
def export_pdf():
    filters = {
        'category_id': request.args.get('category_id', type=int),
        'wallet_id': request.args.get('wallet_id', type=int),
        'start_date': request.args.get('start_date'),
        'end_date': request.args.get('end_date'),
        'type': (request.args.get('type') or '').strip(),
        'search': request.args.get('search', ''),
    }
    start_date = filters['start_date']
    end_date = filters['end_date']

    transactions = get_filtered_transactions(current_user.id, filters).order_by(Transaction.date.asc()).all()
    
    # Calculate summary
    totals = calculate_transaction_totals(transactions)
    total_income = totals['total_income']
    total_expense = totals['total_expense']
    net_flow = totals['net_total']

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=portrait(letter),
                            rightMargin=40, leftMargin=40,
                            topMargin=40, bottomMargin=40)
    elements = []
    
    styles = getSampleStyleSheet()
    
    # Custom Styles
    title_style = ParagraphStyle(
        'TitleStyle',
        parent=styles['Heading1'],
        fontSize=20,
        spaceAfter=10,
        alignment=1,  # Center
        textColor=colors.HexColor("#1e40af")
    )
    
    subtitle_style = ParagraphStyle(
        'SubtitleStyle',
        parent=styles['Normal'],
        fontSize=11,
        spaceAfter=20,
        alignment=1,  # Center
        textColor=colors.grey
    )

    header_style = ParagraphStyle(
        'HeaderStyle',
        parent=styles['Heading2'],
        fontSize=14,
        spaceBefore=15,
        spaceAfter=10,
        textColor=colors.HexColor("#1e40af")
    )

    normal_style = styles['Normal']
    
    # 1. Title & Header
    elements.append(Paragraph("LAPORAN KEUANGAN", title_style))
    date_range = "Semua Waktu"
    if start_date and end_date:
        date_range = f"{start_date} s/d {end_date}"
    elif start_date:
        date_range = f"Mulai {start_date}"
    elif end_date:
        date_range = f"Hingga {end_date}"
        
    elements.append(Paragraph(f"Periode: {xml_escape(date_range)}", subtitle_style))
    elements.append(Paragraph(f"User: {xml_escape(current_user.username)}", subtitle_style))
    elements.append(Spacer(1, 0.2 * inch))

    # 2. Summary Card
    elements.append(Paragraph("Ringkasan", header_style))
    summary_data = [
        ["Total Pemasukan", f"Rp {format_rupiah(total_income)}"],
        ["Total Pengeluaran", f"Rp {format_rupiah(total_expense)}"],
        ["Arus Kas Bersih", f"Rp {format_rupiah(net_flow)}"]
    ]
    
    summary_table = Table(summary_data, colWidths=[2.5*inch, 2.5*inch])
    summary_table.setStyle(TableStyle([
        ('ALIGN', (0,0), (0,-1), 'LEFT'),
        ('ALIGN', (1,0), (1,-1), 'RIGHT'),
        ('FONTNAME', (0,0), (-1,-1), 'Helvetica-Bold'),
        ('FONTSIZE', (0,0), (-1,-1), 11),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
        ('LINEBELOW', (0,0), (-1,-1), 0.5, colors.lightgrey),
        ('TEXTCOLOR', (1,2), (1,2), colors.green if net_flow >= 0 else colors.red),
    ]))
    elements.append(summary_table)
    elements.append(Spacer(1, 0.4 * inch))

    # 3. Transactions Table
    elements.append(Paragraph("Rincian Transaksi", header_style))
    
    table_data = [['Tanggal', 'Deskripsi', 'Kategori', 'Tipe', 'Jumlah']]
    for t in transactions:
        table_data.append([
            to_wib(t.date).strftime('%d/%m/%Y'),
            Paragraph(xml_escape(t.description or ''), normal_style),
            t.category.name,
            'Masuk' if t.type == 'income' else 'Keluar',
            f"Rp {format_rupiah(t.amount)}"
        ])
    
    if not transactions:
        table_data.append(['-', 'Tidak ada transaksi ditemukan', '-', '-', '-'])

    t_table = Table(table_data, colWidths=[1.0*inch, 2.4*inch, 1.2*inch, 0.8*inch, 1.5*inch])
    t_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#1e40af")),
        ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
        ('ALIGN', (0,0), (-1,0), 'CENTER'),
        ('ALIGN', (4,1), (4,-1), 'RIGHT'),
        ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE', (0,0), (-1,0), 10),
        ('BOTTOMPADDING', (0,0), (-1,0), 10),
        ('TOPPADDING', (0,0), (-1,0), 10),
        ('GRID', (0,0), (-1,-1), 0.5, colors.grey),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.whitesmoke, colors.white]),
        ('TEXTCOLOR', (3,1), (3,-1), colors.green), # Default column 3 color (Type)
    ]))
    
    # Conditional coloring for type column
    if transactions:
        for i, t in enumerate(transactions, 1):
            if t.type == 'expense':
                t_table.setStyle(TableStyle([
                    ('TEXTCOLOR', (3, i), (3, i), colors.red),
                    ('TEXTCOLOR', (4, i), (4, i), colors.red)
                ]))
            else:
                t_table.setStyle(TableStyle([
                    ('TEXTCOLOR', (3, i), (3, i), colors.green),
                    ('TEXTCOLOR', (4, i), (4, i), colors.green)
                ]))

    elements.append(t_table)
    
    # 4. Footer
    elements.append(Spacer(1, 0.5 * inch))
    footer_text = f"Dicetak pada: {now_wib().strftime('%d/%m/%Y %H:%M:%S')}"
    elements.append(Paragraph(footer_text, ParagraphStyle('Footer', parent=styles['Italic'], alignment=2, fontSize=8, textColor=colors.grey)))

    doc.build(elements)
    buffer.seek(0)
    
    filename = f"Laporan_Keuangan_{current_user.username}_{now_wib().strftime('%Y%m%d')}.pdf"
    return send_file(buffer, download_name=filename, as_attachment=True)

@app.route('/share/wallet', methods=['POST'])
@login_required
def share_wallet():
    try:
        wallet_id = int(request.form.get('wallet_id'))
    except (TypeError, ValueError):
        flash(translate('Dompet tidak valid'), 'danger')
        return redirect(url_for('wallets'))
    username = (request.form.get('username') or '').strip()
    permission = request.form.get('permission')
    if permission not in ('view', 'add'):
        flash(translate('Izin tidak valid'), 'danger')
        return redirect(url_for('wallets'))
    user_to_share = User.query.filter_by(username=username).first()
    if not user_to_share:
        flash(translate('User tidak ditemukan'))
        return redirect(url_for('wallets'))
    if user_to_share.id == current_user.id:
        flash('Tidak dapat membagikan dompet ke diri sendiri', 'danger')
        return redirect(url_for('wallets'))
    # Cek apakah wallet milik current_user
    wallet = Wallet.query.get(wallet_id)
    if not wallet or wallet.user_id != current_user.id:
        flash('Anda hanya dapat membagikan dompet milik sendiri')
        return redirect(url_for('wallets'))
    # Cek apakah sudah ada
    existing = SharedWallet.query.filter_by(wallet_id=wallet_id, shared_with_id=user_to_share.id).first()
    if existing:
        existing.permission = permission
    else:
        share = SharedWallet(wallet_id=wallet_id, shared_with_id=user_to_share.id, permission=permission)
        db.session.add(share)
    db.session.commit()
    flash(translate('Dompet dibagikan'))
    return redirect(url_for('wallets'))

@app.route('/unshare/wallet/<int:id>', methods=['POST'])
@login_required
def unshare_wallet(id):
    share = SharedWallet.query.get_or_404(id)
    # Pastikan yang menghapus adalah pemilik dompet
    if share.wallet.user_id != current_user.id:
        flash('Anda tidak memiliki izin')
        return redirect(url_for('wallets'))
    db.session.delete(share)
    db.session.commit()
    flash(translate('Berbagi dompet dihentikan'))
    return redirect(url_for('wallets'))

# ================== FITUR TRANSFER ==================
@app.route('/transfer', methods=['GET', 'POST'])
@login_required
def transfer():
    wallets = Wallet.query.filter_by(user_id=current_user.id).all()
    if request.method == 'POST':
        try:
            from_wallet_id = int(request.form['from_wallet'])
            to_wallet_id = int(request.form['to_wallet'])
            amount = parse_positive_amount(request.form.get('amount'))
            fee = parse_positive_amount(request.form.get('fee', 0), 'Biaya transfer', allow_zero=True)
        except (TypeError, ValueError) as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('transfer'))

        description = request.form.get('description', 'Transfer')

        try:
            transfer_balance(
                user_id=current_user.id,
                from_wallet_id=from_wallet_id,
                to_wallet_id=to_wallet_id,
                amount=amount,
                fee=fee,
                description=description,
            )
            logger.info(
                f"Transfer completed: user={current_user.id}, from_wallet={from_wallet_id}, to_wallet={to_wallet_id}, amount={amount}, fee={fee}"
            )
            flash('Transfer berhasil')
        except Exception as exc:
            logger.error('Transfer failed', exc_info=True)
            flash(str(exc), 'danger')
            return redirect(url_for('transfer'))

        return redirect(url_for('wallets'))

    return render_template('transfer.html', wallets=wallets)

@app.route('/profile')
@login_required
def profile():
    return render_template('profile.html')

@app.route('/upload_photo', methods=['POST'])
@login_required
def upload_photo():
    if 'photo' not in request.files:
        flash('Tidak ada file yang dipilih')
        return redirect(url_for('profile'))
    
    file = request.files['photo']
    if file.filename == '':
        flash('Tidak ada file yang dipilih')
        return redirect(url_for('profile'))

    if not allowed_file(file.filename):
        flash('Format file tidak didukung. Gunakan JPG, PNG, GIF, atau WEBP')
        return redirect(url_for('profile'))

    try:
        new_relative_path = optimize_and_save_profile_image(file, current_user.id)

        # Hapus foto lama jika ada dan berbeda dengan file baru
        if current_user.photo:
            old_photo_path = safe_static_file_path(current_user.photo)
            new_photo_path = safe_static_file_path(new_relative_path)
            if old_photo_path and os.path.exists(old_photo_path) and old_photo_path != new_photo_path:
                os.remove(old_photo_path)

        # Update database
        current_user.photo = new_relative_path
        db.session.commit()

        flash('Foto profil berhasil diubah')
    except ValueError as e:
        flash(str(e))
    except Exception:
        flash('Gagal memproses foto. Silakan coba gambar lain.')

    return redirect(url_for('profile'))

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS


def safe_static_file_path(relative_path):
    if not relative_path:
        return None

    normalized = relative_path.replace('\\', '/').lstrip('/')
    if normalized.startswith('static/'):
        normalized = normalized[len('static/'):]

    static_root = os.path.abspath(os.path.join(app.root_path, 'static'))
    full_path = os.path.abspath(os.path.join(static_root, normalized))
    if not full_path.startswith(static_root + os.sep) and full_path != static_root:
        return None
    return full_path


def get_profile_photo_url(relative_path):
    file_path = safe_static_file_path(relative_path)
    if not file_path or not os.path.exists(file_path):
        return None

    normalized = relative_path.replace('\\', '/').lstrip('/')
    if normalized.startswith('static/'):
        normalized = normalized[len('static/'):]
    return url_for('static', filename=normalized)


def image_has_transparency(image):
    if image.mode in ('RGBA', 'LA'):
        alpha = image.getchannel('A')
        return alpha.getextrema()[0] < 255
    if image.mode == 'P':
        return 'transparency' in image.info
    return False


def optimize_and_save_profile_image(file_storage, user_id):
    try:
        file_storage.stream.seek(0)
        image = Image.open(file_storage.stream)
        image.verify()
    except (UnidentifiedImageError, OSError):
        raise ValueError('File bukan gambar yang valid')

    try:
        file_storage.stream.seek(0)
        image = Image.open(file_storage.stream)
        image = ImageOps.exif_transpose(image)
    except Exception:
        raise ValueError('Gagal membaca data gambar')

    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError('Ukuran gambar tidak valid')
    if width * height > MAX_PROFILE_IMAGE_PIXELS:
        raise ValueError('Resolusi gambar terlalu besar')

    if max(width, height) > MAX_PROFILE_IMAGE_DIMENSION:
        image.thumbnail((MAX_PROFILE_IMAGE_DIMENSION, MAX_PROFILE_IMAGE_DIMENSION), Image.Resampling.LANCZOS)

    original_ext = file_storage.filename.rsplit('.', 1)[1].lower()
    keep_png = (original_ext == 'png' and image_has_transparency(image))

    if keep_png:
        filename = f"user_{user_id}.png"
        output_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        temp_output = f"{output_path}.tmp"

        if image.mode != 'RGBA':
            image = image.convert('RGBA')

        image.save(temp_output, format='PNG', optimize=True)
        os.replace(temp_output, output_path)
        return f'uploads/{filename}'

    filename = f"user_{user_id}.jpg"
    output_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    temp_output = f"{output_path}.tmp"

    if image.mode not in ('RGB', 'L'):
        image = image.convert('RGB')
    elif image.mode == 'L':
        image = image.convert('RGB')

    image.save(
        temp_output,
        format='JPEG',
        quality=PROFILE_JPEG_QUALITY,
        optimize=True,
        progressive=True,
        subsampling='4:2:0'
    )
    os.replace(temp_output, output_path)
    return f'uploads/{filename}'

@app.route('/change_password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        current_password = request.form['current_password']
        new_password = request.form['new_password']
        confirm_password = request.form['confirm_password']
        
        if not current_user.check_password(current_password):
            flash('Password saat ini salah')
            return redirect(url_for('change_password'))
        
        if len(new_password or '') < 8:
            flash('Password baru minimal 8 karakter')
            return redirect(url_for('change_password'))
        if new_password != confirm_password:
            flash('Password baru tidak cocok')
            return redirect(url_for('change_password'))
        
        current_user.set_password(new_password)  # Hash password baru sebelum menyimpan
        db.session.commit()
        flash(translate('Password berhasil diubah'))
        return redirect(url_for('profile'))
    
    return render_template('change_password.html')

@app.route('/backup')
@login_required
def backup():
    """Backup JSON lengkap: dompet (termasuk kosong + saldo awal), kategori,
    anggaran, dan semua transaksi yang terlihat (termasuk dompet bersama)."""
    import json as _json

    wallets = Wallet.query.filter_by(user_id=current_user.id).order_by(Wallet.id).all()
    categories = Category.query.filter_by(user_id=current_user.id).order_by(Category.id).all()
    budgets = Budget.query.filter_by(user_id=current_user.id).order_by(Budget.id).all()
    recurring_items = RecurringTransaction.query.filter_by(user_id=current_user.id).order_by(RecurringTransaction.id).all()
    transactions = visible_transactions_query(current_user.id).order_by(Transaction.date, Transaction.id).all()

    wallet_names = {w.id: w.name for w in Wallet.query.all()}
    category_map = {c.id: c for c in Category.query.all()}
    user_names = {u.id: u.username for u in User.query.all()}

    # Saldo awal = saldo sekarang - efek bersih semua transaksi di dompet itu,
    # agar restore (saldo awal + transaksi) menghasilkan saldo yang sama.
    net_by_wallet = {}
    for t in Transaction.query.filter(Transaction.wallet_id.in_([w.id for w in wallets] or [-1])).all():
        net_by_wallet[t.wallet_id] = net_by_wallet.get(t.wallet_id, 0.0) + (
            t.amount if t.type == 'income' else -t.amount)

    payload = {
        'app': 'finance-app',
        'version': 2,
        'exported_at': normalize_wib_storage(now_wib()).strftime('%Y-%m-%d %H:%M:%S'),
        'wallets': [{
            'name': w.name, 'type': w.type or 'cash',
            'opening_balance': round((w.balance or 0) - net_by_wallet.get(w.id, 0.0), 2),
            'balance': w.balance or 0,
        } for w in wallets],
        'categories': [{'name': c.name, 'type': c.type} for c in categories],
        'budgets': [{
            'category': category_map[b.category_id].name if b.category_id in category_map else '',
            'category_type': category_map[b.category_id].type if b.category_id in category_map else 'expense',
            'amount': b.amount,
            'start_date': b.start_date.isoformat() if b.start_date else None,
        } for b in budgets],
        'recurring': [{
            'description': r.description, 'amount': r.amount, 'type': r.type,
            'frequency': r.frequency, 'next_due': r.next_due.isoformat(),
            'active': bool(r.active),
            'category': category_map[r.category_id].name if r.category_id in category_map else '',
            'wallet': wallet_names.get(r.wallet_id, ''),
        } for r in recurring_items],
        'transactions': [{
            'date': to_wib(t.date).strftime('%Y-%m-%d %H:%M:%S'),
            'amount': t.amount,
            'description': t.description or '',
            'type': t.type,
            'category': category_map[t.category_id].name if t.category_id in category_map else '',
            'wallet': wallet_names.get(t.wallet_id, ''),
            'added_by': user_names.get(t.user_id, ''),
        } for t in transactions],
    }
    return send_file(
        BytesIO(_json.dumps(payload, ensure_ascii=False, indent=1).encode('utf-8')),
        mimetype='application/json',
        as_attachment=True,
        download_name='finance_backup.json',
    )


def _tx_fingerprint(date, amount, description, type_, category_name, wallet_name):
    return (date.strftime('%Y-%m-%d %H:%M:%S'), round(float(amount), 2),
            (description or '').strip(), type_,
            (category_name or '').strip().lower(), (wallet_name or '').strip().lower())


def _existing_fingerprints(user_id):
    from collections import Counter
    counts = Counter()
    for t in visible_transactions_query(user_id).all():
        counts[_tx_fingerprint(
            to_wib(t.date), t.amount, t.description, t.type,
            t.category.name if t.category else '',
            t.wallet.name if t.wallet else '')] += 1
    return counts


def _import_transactions(rows, wallet_meta=None, category_meta=None, budget_rows=None, recurring_rows=None):
    """Impor transaksi anti-duplikat dengan cek saldo. rows: list dict.
    Mengembalikan (imported, skipped_duplicate, errors)."""
    from collections import Counter

    errors = []
    fingerprints = _existing_fingerprints(current_user.id)

    wallets_by_name = {w.name.lower(): w for w in Wallet.query.filter_by(user_id=current_user.id).all()}
    for meta in (wallet_meta or []):
        name = str(meta.get('name') or '').strip()[:100]
        if not name:
            continue
        if name.lower() in wallets_by_name:
            # Restore ke dompet bawaan yang masih kosong: terapkan saldo awal
            existing = wallets_by_name[name.lower()]
            if not Transaction.query.filter_by(wallet_id=existing.id).first():
                try:
                    existing.balance = (existing.balance or 0) + float(meta.get('opening_balance') or 0)
                except (TypeError, ValueError):
                    pass
            continue
        wtype = meta.get('type') if meta.get('type') in ('cash', 'digital') else 'cash'
        try:
            opening = parse_positive_amount(meta.get('opening_balance', 0), 'Saldo awal', allow_zero=True) \
                if float(meta.get('opening_balance') or 0) >= 0 else float(meta.get('opening_balance'))
        except (TypeError, ValueError):
            opening = 0.0
        wallet = Wallet(name=name, type=wtype, balance=opening, user_id=current_user.id)
        db.session.add(wallet)
        db.session.flush()
        wallets_by_name[name.lower()] = wallet

    categories_by_key = {(c.name.lower(), c.type): c
                         for c in Category.query.filter_by(user_id=current_user.id).all()}
    for meta in (category_meta or []):
        name = str(meta.get('name') or '').strip()[:100]
        ctype = meta.get('type')
        if not name or ctype not in ('income', 'expense'):
            continue
        if (name.lower(), ctype) not in categories_by_key:
            cat = Category(name=name, type=ctype, user_id=current_user.id)
            db.session.add(cat)
            db.session.flush()
            categories_by_key[(name.lower(), ctype)] = cat

    def get_category(name, type_):
        key = (name.lower(), type_)
        if key not in categories_by_key:
            cat = Category(name=name, type=type_, user_id=current_user.id)
            db.session.add(cat)
            db.session.flush()
            categories_by_key[key] = cat
        return categories_by_key[key]

    def get_wallet(name):
        key = name.lower()
        if key not in wallets_by_name:
            wallet = Wallet(name=name, type='cash', balance=0.0, user_id=current_user.id)
            db.session.add(wallet)
            db.session.flush()
            wallets_by_name[key] = wallet
        return wallets_by_name[key]

    imported = skipped = 0
    # Urut kronologis agar cek saldo adil (pemasukan sebelum pengeluaran)
    rows = sorted(rows, key=lambda r: r['_date'])
    for row in rows:
        fp = _tx_fingerprint(row['_date'], row['amount'], row['description'],
                             row['type'], row['category'], row['wallet'])
        if fingerprints.get(fp, 0) > 0:
            fingerprints[fp] -= 1
            skipped += 1
            continue
        wallet = get_wallet(row['wallet'])
        if row['type'] == 'expense' and wallet.balance < row['amount']:
            errors.append(f"Saldo dompet {row['wallet']} tidak cukup untuk "
                          f"{row['description'] or 'transaksi'} Rp{row['amount']:,.0f}".replace(',', '.'))
            continue
        category = get_category(row['category'], row['type'])
        db.session.add(Transaction(
            amount=row['amount'], description=row['description'],
            date=normalize_wib_storage(row['_date']), type=row['type'],
            category_id=category.id, wallet_id=wallet.id, user_id=current_user.id))
        wallet.balance += row['amount'] if row['type'] == 'income' else -row['amount']
        imported += 1

    for brow in (budget_rows or []):
        try:
            cat = get_category(str(brow.get('category') or '').strip()[:100],
                               brow.get('category_type') if brow.get('category_type') in ('income', 'expense') else 'expense')
            amount = parse_positive_amount(brow.get('amount'))
            start = datetime.strptime(str(brow.get('start_date')), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            continue
        exists = Budget.query.filter_by(user_id=current_user.id, category_id=cat.id,
                                        start_date=start, amount=amount).first()
        if not exists:
            db.session.add(Budget(user_id=current_user.id, category_id=cat.id, amount=amount,
                                  start_date=start, month=start.month, year=start.year))
    for rrow in (recurring_rows or []):
        try:
            rtype = rrow.get('type') if rrow.get('type') in ('income', 'expense') else (_ for _ in ()).throw(ValueError())
            freq = rrow.get('frequency') if rrow.get('frequency') in FREQUENCY_LABELS else 'monthly'
            amount = parse_positive_amount(rrow.get('amount'))
            next_due = datetime.strptime(str(rrow.get('next_due')), '%Y-%m-%d').date()
            desc = str(rrow.get('description') or '').strip()[:200]
            if not desc:
                continue
            cat = get_category(str(rrow.get('category') or 'Lainnya').strip()[:100] or 'Lainnya', rtype)
            wallet = get_wallet(str(rrow.get('wallet') or 'Dompet Utama').strip()[:100] or 'Dompet Utama')
        except (TypeError, ValueError):
            continue
        exists = RecurringTransaction.query.filter_by(
            user_id=current_user.id, description=desc, amount=amount,
            next_due=next_due, wallet_id=wallet.id).first()
        if not exists:
            db.session.add(RecurringTransaction(
                user_id=current_user.id, description=desc, amount=amount, type=rtype,
                frequency=freq, next_due=next_due, anchor_day=next_due.day,
                active=bool(rrow.get('active', True)),
                category_id=cat.id, wallet_id=wallet.id))
    db.session.commit()
    return imported, skipped, errors


@app.route('/import_data', methods=['GET', 'POST'])
@login_required
def import_data():
    if request.method == 'POST':
        file = request.files.get('file')
        if not file or file.filename == '':
            flash('Tidak ada file yang dipilih')
            return redirect(request.url)
        filename = file.filename.lower()
        rows, wallet_meta, category_meta, budget_rows, recurring_rows, parse_errors = [], [], [], [], [], []

        try:
            raw = file.read()
            if len(raw) > 16 * 1024 * 1024:
                flash('File terlalu besar (maks 16 MB)', 'danger')
                return redirect(request.url)
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            flash('File tidak bisa dibaca (encoding harus UTF-8)', 'danger')
            return redirect(request.url)

        if filename.endswith('.json'):
            import json as _json
            try:
                payload = _json.loads(text)
            except ValueError:
                flash('File JSON tidak valid', 'danger')
                return redirect(request.url)
            wallet_meta = payload.get('wallets') or []
            category_meta = payload.get('categories') or []
            budget_rows = payload.get('budgets') or []
            recurring_rows = payload.get('recurring') or []
            raw_rows = payload.get('transactions') or []
            if len(raw_rows) > 20000:
                flash('Terlalu banyak baris (maks 20.000)', 'danger')
                return redirect(request.url)
            for i, r in enumerate(raw_rows, start=1):
                try:
                    rows.append({
                        '_date': datetime.strptime(str(r['date']), '%Y-%m-%d %H:%M:%S'),
                        'amount': parse_positive_amount(r['amount']),
                        'description': str(r.get('description') or '')[:200],
                        'type': r['type'] if r.get('type') in ('income', 'expense') else (_ for _ in ()).throw(ValueError()),
                        'category': str(r.get('category') or 'Lainnya').strip()[:100] or 'Lainnya',
                        'wallet': str(r.get('wallet') or 'Dompet Utama').strip()[:100] or 'Dompet Utama',
                    })
                except (KeyError, TypeError, ValueError):
                    parse_errors.append(f'Baris {i}: format tidak valid')
        elif filename.endswith('.csv'):
            import csv
            from io import StringIO
            reader = list(csv.reader(StringIO(text)))
            if len(reader) > 20001:
                flash('Terlalu banyak baris (maks 20.000)', 'danger')
                return redirect(request.url)
            for i, row in enumerate(reader, start=1):
                if not row or all(not c.strip() for c in row):
                    continue
                # Lewati header hanya bila baris pertama bukan data tanggal
                try:
                    date = datetime.strptime(row[0].strip(), '%Y-%m-%d %H:%M:%S')
                except (ValueError, IndexError):
                    if i == 1:
                        continue
                    parse_errors.append(f'Baris {i}: format tanggal tidak valid')
                    continue
                if len(row) != 6:
                    parse_errors.append(f'Baris {i}: format tidak valid')
                    continue
                _, amount_str, description, type_, category_name, wallet_name = [c.strip() for c in row]
                # Buang awalan anti-formula dari backup lama
                if len(description) > 1 and description[0] == "'" and description[1] in '=+-@':
                    description = description[1:]
                try:
                    amount = parse_positive_amount(amount_str)
                    if type_ not in ('income', 'expense'):
                        raise ValueError()
                except ValueError:
                    parse_errors.append(f'Baris {i}: jumlah/tipe tidak valid')
                    continue
                rows.append({
                    '_date': date, 'amount': amount, 'description': description[:200],
                    'type': type_, 'category': category_name[:100] or 'Lainnya',
                    'wallet': wallet_name[:100] or 'Dompet Utama',
                })
        else:
            flash('File harus berformat JSON (backup baru) atau CSV (backup lama)', 'danger')
            return redirect(request.url)

        imported, skipped, errors = _import_transactions(rows, wallet_meta, category_meta, budget_rows, recurring_rows)
        all_errors = parse_errors + errors
        if imported:
            flash(f'Berhasil mengimpor {imported} transaksi')
        if skipped:
            flash(f'{skipped} transaksi duplikat dilewati')
        if all_errors:
            flash(f"{len(all_errors)} baris gagal: " + '; '.join(all_errors[:5]), 'danger')
        if not imported and not skipped and not all_errors:
            flash('Tidak ada data yang diimpor')
        return redirect(url_for('profile'))
    return render_template('import_data.html')
