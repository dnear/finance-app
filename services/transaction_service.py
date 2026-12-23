from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import joinedload

from models import Category, db, SharedWallet, Transaction, Wallet
from utils.datetime_utils import now_wib, to_wib


DATETIME_LOCAL_FORMAT = '%Y-%m-%dT%H:%M'
DATE_INPUT_FORMAT = '%Y-%m-%d'


def normalize_wib_storage(dt):
    converted = to_wib(dt)
    return converted.replace(tzinfo=None) if converted else None


def parse_positive_amount(raw_value, field_name='Nominal', allow_zero=False):
    """Parse nominal dengan format Indonesia: titik ribuan, koma desimal.

    Menolak inf/nan, notasi ilmiah, dan nominal di luar batas wajar agar
    satu input tidak bisa merusak saldo.
    """
    import math
    import re

    if raw_value is None or isinstance(raw_value, bool):
        raise ValueError(f'{field_name} tidak valid')

    if isinstance(raw_value, (int, float)):
        amount = float(raw_value)
    else:
        text = str(raw_value).strip()
        text = re.sub(r'^(?i:rp)\s*', '', text).replace(' ', '')
        if not text:
            raise ValueError(f'{field_name} tidak valid')
        if '.' in text and ',' in text:
            # 1.500.000,50 -> 1500000.50
            text = text.replace('.', '').replace(',', '.')
        elif ',' in text:
            if re.fullmatch(r'\d{1,3}(,\d{3})+', text):
                text = text.replace(',', '')  # ribuan gaya US dari CSV
            else:
                text = text.replace(',', '.')  # 1500,50 -> 1500.50
        elif re.fullmatch(r'\d{1,3}(\.\d{3})+', text):
            text = text.replace('.', '')  # 1.500 / 1.500.000
        if not re.fullmatch(r'\d+(\.\d+)?', text):
            raise ValueError(f'{field_name} tidak valid')
        try:
            amount = float(Decimal(text))
        except (InvalidOperation, ValueError):
            raise ValueError(f'{field_name} tidak valid')

    if not math.isfinite(amount) or amount > 999_999_999_999_999:
        raise ValueError(f'{field_name} tidak valid')
    if allow_zero:
        if amount < 0:
            raise ValueError(f'{field_name} tidak valid')
    elif amount <= 0:
        raise ValueError(f'{field_name} tidak valid')
    return amount


def parse_transaction_datetime(raw_value):
    if not raw_value or not str(raw_value).strip():
        raise ValueError('Tanggal tidak boleh kosong')

    try:
        parsed = datetime.strptime(raw_value.strip(), DATETIME_LOCAL_FORMAT)
    except ValueError:
        raise ValueError('Format tanggal tidak valid')

    return normalize_wib_storage(parsed)


def parse_date_filter(raw_value, end_of_day=False):
    if not raw_value or not str(raw_value).strip():
        raise ValueError('Tanggal tidak boleh kosong')

    try:
        parsed = datetime.strptime(raw_value.strip(), DATE_INPUT_FORMAT)
    except ValueError:
        raise ValueError('Format tanggal tidak valid')

    if end_of_day:
        parsed = parsed + timedelta(days=1)

    return normalize_wib_storage(parsed)



def visible_transactions_query(user_id):
    """Transaksi yang boleh dilihat user: miliknya, di dompet miliknya
    (termasuk yang ditambah penerima izin), dan di dompet yang dibagikan
    kepadanya (izin view/add)."""
    owned = db.session.query(Wallet.id).filter(Wallet.user_id == user_id)
    shared = db.session.query(SharedWallet.wallet_id).filter(
        SharedWallet.shared_with_id == user_id)
    return Transaction.query.options(
        joinedload(Transaction.wallet),
        joinedload(Transaction.category),
    ).filter(db.or_(
        Transaction.user_id == user_id,
        Transaction.wallet_id.in_(owned),
        Transaction.wallet_id.in_(shared),
    ))


def own_scope_filter(user_id):
    """Untuk dashboard: transaksi sendiri + transaksi di dompet sendiri."""
    owned = db.session.query(Wallet.id).filter(Wallet.user_id == user_id)
    return db.or_(Transaction.user_id == user_id, Transaction.wallet_id.in_(owned))

def get_filtered_transactions(user_id, filters):
    category_filter = filters.get('category_id')
    wallet_filter = filters.get('wallet_id')
    start_date = filters.get('start_date')
    end_date = filters.get('end_date')
    tx_type = filters.get('type')
    search = filters.get('search')

    query = visible_transactions_query(user_id)

    if category_filter:
        try:
            query = query.filter_by(category_id=int(category_filter))
        except (TypeError, ValueError):
            pass

    if wallet_filter:
        try:
            query = query.filter(Transaction.wallet_id == int(wallet_filter))
        except (TypeError, ValueError):
            pass

    if start_date:
        try:
            query = query.filter(Transaction.date >= parse_date_filter(start_date))
        except ValueError:
            pass

    if end_date:
        try:
            query = query.filter(Transaction.date < parse_date_filter(end_date, end_of_day=True))
        except ValueError:
            pass

    if tx_type in {'income', 'expense'}:
        query = query.filter(Transaction.type == tx_type)

    if search:
        search = search.strip()
        if search:
            query = query.filter(Transaction.description.ilike(f'%{search}%'))

    return query


def calculate_transaction_totals(transactions):
    total_income = sum(t.amount for t in transactions if t.type == 'income')
    total_expense = sum(t.amount for t in transactions if t.type == 'expense')
    return {
        'total_income': total_income,
        'total_expense': total_expense,
        'net_total': total_income - total_expense,
    }


def validate_category(user_id, category_id, transaction_type):
    """Kategori harus milik user dan tipenya sesuai tipe transaksi."""
    if transaction_type not in ('income', 'expense'):
        raise ValueError('Tipe transaksi tidak valid')
    category = Category.query.get(category_id)
    if not category or category.user_id != user_id:
        raise ValueError('Kategori tidak valid')
    if category.type != transaction_type:
        raise ValueError('Tipe kategori tidak sesuai dengan tipe transaksi')
    return category


def create_transaction(user_id, wallet_id, amount, category_id, description, transaction_type, date=None):
    from services.wallet_service import apply_transaction_effect, get_wallet_for_transaction

    try:
        validate_category(user_id, category_id, transaction_type)
        transaction_date = date or normalize_wib_storage(now_wib())
        wallet = get_wallet_for_transaction(user_id, wallet_id, require_add_permission=True)
        apply_transaction_effect(wallet, amount, transaction_type)

        transaction = Transaction(
            user_id=user_id,
            wallet_id=wallet_id,
            amount=amount,
            category_id=category_id,
            description=description,
            type=transaction_type,
            date=transaction_date,
        )

        db.session.add(transaction)
        db.session.commit()
        return transaction
    except Exception:
        db.session.rollback()
        raise


def update_transaction(transaction, user_id, wallet_id, amount, category_id, description, transaction_type, date):
    from services.wallet_service import (
        apply_transaction_effect,
        get_wallet_for_transaction,
        revert_transaction_effect,
    )

    _wallet = Wallet.query.get(transaction.wallet_id)
    if transaction.user_id != user_id and not (_wallet and _wallet.user_id == user_id):
        raise ValueError('Anda tidak memiliki akses')

    try:
        # Selalu ambil ulang transaksi lama agar kalkulasi edit konsisten.
        old_tx = Transaction.query.get(transaction.id)
        if not old_tx:
            raise ValueError('Transaksi tidak ditemukan')

        try:
            validate_category(user_id, category_id, transaction_type)
        except ValueError:
            validate_category(old_tx.user_id, category_id, transaction_type)

        # 1) Revert efek transaksi lama terlebih dulu.
        old_wallet = Wallet.query.get(old_tx.wallet_id)
        if not old_wallet:
            raise ValueError('Dompet lama tidak ditemukan')
        revert_transaction_effect(old_wallet, old_tx.amount, old_tx.type)

        # 2) Ambil dompet tujuan (bisa sama / bisa berbeda), lalu apply nilai baru.
        new_wallet = get_wallet_for_transaction(user_id, wallet_id, require_add_permission=True)
        apply_transaction_effect(new_wallet, amount, transaction_type)

        for affected in {old_wallet.id: old_wallet, new_wallet.id: new_wallet}.values():
            if affected.balance < 0:
                raise ValueError('Saldo dompet akan menjadi negatif, perubahan dibatalkan')

        # 3) Simpan data transaksi terbaru.
        old_tx.amount = amount
        old_tx.description = description
        old_tx.type = transaction_type
        old_tx.category_id = category_id
        old_tx.wallet_id = wallet_id
        old_tx.date = date

        db.session.commit()
        return old_tx
    except Exception:
        db.session.rollback()
        raise


def delete_transaction(transaction, user_id):
    from services.wallet_service import revert_transaction_effect

    wallet = Wallet.query.get(transaction.wallet_id)
    if transaction.user_id != user_id and not (wallet and wallet.user_id == user_id):
        raise ValueError('Anda tidak memiliki akses')

    try:
        revert_transaction_effect(wallet, transaction.amount, transaction.type)
        if wallet.balance < 0:
            raise ValueError('Saldo dompet akan menjadi negatif, transaksi tidak dapat dihapus')
        db.session.delete(transaction)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise