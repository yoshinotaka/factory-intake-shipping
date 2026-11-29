"""
入荷機能 - サービス層

CSV取り込みなどのビジネスロジック
"""

import csv
import logging
from datetime import datetime, date
from typing import Dict, Optional
from pathlib import Path

from factory_shipping.extensions import db
from factory_shipping.models import Store, IntakeItem, ItemStatus
from factory_shipping.utils import now_jst

# ロガー設定
logger = logging.getLogger(__name__)

# 半蔵「売上台帳(ログ)」CSV の列名。
# 預り日は 2026-11-25 の出力から列名が「預り日」→「預り日時」に変わり、値にも時刻が付いた
# （"2026/11/25 16：45"。時刻の区切りは全角コロン）。古い CSV も読み直すので新旧どちらも受ける。
# 返却 CSV（returns.py）・過去分（historical.py）も同じ列を読むので、ここを共通で使う。
STORE_COLUMNS = ('店舗', '店舗名', 'store_name')
INTAKE_DATE_COLUMNS = ('預り日', '預り日時', '預かり日', 'intake_date')


def intake_date_str_from_row(row: Dict[str, str]) -> str:
    """CSV の 1 行から預り日の文字列を取り出す（列名は新旧どちらでもよい）。無ければ空文字。"""
    for column in INTAKE_DATE_COLUMNS:
        value = (row.get(column) or '').strip()
        if value:
            return value
    return ''


def check_csv_columns(fieldnames) -> None:
    """取り込みに必須の列（店舗・預り日）がヘッダーにあるか確かめる。無ければ ValueError。

    列名が変わると全行が「預かり日が空です」になり、1 件も入らないまま毎晩流れ続ける
    （2026-11-25 に実際に起きた）。1 行ずつエラーにせず、最初に分かる言葉で止める。
    ヘッダー行そのものが無い（データなしの出力）ときは何もしない。行も無いので 0 件で終わる。
    """
    columns = [c for c in (fieldnames or []) if c]
    if not columns:
        return
    missing = []
    if not any(c in columns for c in STORE_COLUMNS):
        missing.append('店舗')
    if not any(c in columns for c in INTAKE_DATE_COLUMNS):
        missing.append('預り日（預り日時）')
    if missing:
        raise ValueError(
            'CSV の列が想定と違います（半蔵の出力書式が変わった可能性があります）。'
            f'見つからない列: {"、".join(missing)} ／ CSV の列: {", ".join(columns)}'
        )


def import_hanjow_csv(file_path: str) -> Dict[str, int]:
    """
    hanjow CSV ファイルを読み込み、IntakeItem に取り込む

    重複チェック:
        store_code + intake_date + tag_number + slip_number の組み合わせで既存レコードをチェック。
        重複の場合はスキップする。

    Args:
        file_path (str): CSV ファイルのパス

    Returns:
        dict: 取り込み結果
            {
                'created': 新規作成件数,
                'skipped': スキップ件数,
                'errors': エラー件数,
                'total_rows': 総行数
            }

    Raises:
        FileNotFoundError: ファイルが存在しない場合
        Exception: その他のエラー
    """
    # ファイル存在チェック
    if not Path(file_path).exists():
        raise FileNotFoundError(f"CSV ファイルが見つかりません: {file_path}")

    stats = {
        'created': 0,
        'skipped': 0,
        'errors': 0,
        'total_rows': 0
    }

    logger.info(f"CSV 取り込み開始: {file_path}")

    # エンコーディングの自動検出（複数のエンコーディングを試行）
    encodings = ['utf-8', 'shift_jis', 'cp932', 'euc-jp', 'iso-2022-jp', 'latin-1', 'windows-1252']
    file_encoding = None

    # エンコーディングを試行（より多くのサンプルを読み込んで検証）
    # まず厳密にチェック、失敗した場合は柔軟にチェック
    for encoding in encodings:
        try:
            # ファイルを開いてより多くのバイトを読み込んでエンコーディングを確認
            with open(file_path, 'rb') as test_file:
                test_bytes = test_file.read(8192)  # より多くのバイトを読み込む
            
            # まず厳密にチェック
            try:
                decoded = test_bytes.decode(encoding, errors='strict')
                file_encoding = encoding
                logger.info(f"エンコーディング検出（厳密）: {encoding}")
                break
            except (UnicodeDecodeError, UnicodeError):
                # 厳密にチェックできなかった場合、柔軟にチェック
                # エラーが少ない場合はそのエンコーディングを使用
                decoded = test_bytes.decode(encoding, errors='replace')
                # 置換文字（\ufffd）の数をカウント
                replacement_count = decoded.count('\ufffd')
                # 置換文字が少ない（5%未満）場合はそのエンコーディングを使用
                if replacement_count < len(decoded) * 0.05:
                    file_encoding = encoding
                    logger.info(f"エンコーディング検出（柔軟）: {encoding} (置換文字: {replacement_count}個)")
                    break
                continue
        except (UnicodeDecodeError, UnicodeError, LookupError):
            continue
        except Exception as e:
            logger.warning(f"エンコーディング {encoding} の試行中にエラー: {e}")
            continue

    if file_encoding is None:
        raise ValueError("CSVファイルのエンコーディングを検出できませんでした。UTF-8、Shift-JIS、CP932、EUC-JP、ISO-2022-JP、Latin-1、Windows-1252のいずれかで保存してください。")

    try:
        # エンコーディングエラーが発生した場合、エラーを無視または置換して読み込む
        with open(file_path, 'r', encoding=file_encoding, errors='replace') as f:
            # CSV ファイルの構造:
            # 1-7行目: メタ情報（スキップ）
            # 8行目: ヘッダー行
            # 9行目以降: データ行
            
            # 最初の7行をスキップ
            for _ in range(7):
                try:
                    next(f)
                except StopIteration:
                    break
            
            # CSV リーダーを作成（ヘッダー行から）
            reader = csv.DictReader(f)

            # 必須の列が無ければここで止める（全行エラーのまま「完了」にしない）
            check_csv_columns(reader.fieldnames)

            # バッチ内重複検知用: (store_code, intake_date, tag_number, slip_number) の集合
            # 同一CSV内に同じ4-tupleの行が複数あった場合や、並行プロセスとの
            # TOCTOUレースで2行目が DB に届く前に検査される事故を防ぐ。
            seen_in_batch = set()

            for row_num, row in enumerate(reader, start=9):  # ヘッダーが8行目なので9から
                stats['total_rows'] += 1

                try:
                    # CSV から IntakeItem を作成
                    result = _create_intake_item_from_csv_row(row, seen_in_batch)

                    if result == 'created':
                        stats['created'] += 1
                    elif result == 'skipped':
                        stats['skipped'] += 1

                except Exception as e:
                    stats['errors'] += 1
                    logger.error(f"行 {row_num} の処理中にエラー: {e}")
                    logger.debug(f"問題の行データ: {row}")

        # 処理完了後にコミット
        db.session.commit()
        logger.info(f"CSV 取り込み完了: 作成={stats['created']}, スキップ={stats['skipped']}, エラー={stats['errors']}")

    except Exception as e:
        db.session.rollback()
        logger.error(f"CSV 取り込み中に予期しないエラーが発生: {e}")
        raise

    return stats


def _create_intake_item_from_csv_row(row: Dict[str, str], seen_in_batch: Optional[set] = None) -> str:
    """
    CSV の1行から IntakeItem を作成する

    Args:
        row (dict): CSV の1行（辞書形式）
        seen_in_batch (set, optional): バッチ内で既に処理済みの
            (store_code, intake_date, tag_number, slip_number) を記録する集合。
            渡された場合、同一バッチ内重複を検知してスキップする。

    Returns:
        str: 'created' または 'skipped'

    Raises:
        ValueError: 必須フィールドが不足している場合
    """
    # 実際のCSVの列名に合わせて取得
    # CSV列名: "店舗","伝票No","タグ","入荷","出荷","顧客ｺｰﾄﾞ","顧客名","商品ｺｰﾄﾞ","商品名","単価","売価","未・外","預り日","仕上日","返却日時","画像","サイ
    store_name_full = (row.get('店舗') or row.get('店舗名') or row.get('store_name') or '').strip()
    slip_number = (row.get('伝票No') or row.get('伝票番号') or row.get('slip_number') or '').strip()
    tag_number = (row.get('タグ') or row.get('タグ番号') or row.get('tag_number') or '').strip()
    # 預り日は列名が新旧 2 通りある（"預り日" / 2026-11-25 からの "預り日時"）。INTAKE_DATE_COLUMNS 参照
    intake_date_str = intake_date_str_from_row(row)
    customer_name = (row.get('顧客名') or row.get('customer_name') or '').strip()
    customer_code = (row.get('顧客ｺｰﾄﾞ') or row.get('customer_code') or '').strip() or None
    product_name = (row.get('商品名') or row.get('product_name') or '').strip()
    amount_str = (row.get('売価') or row.get('金額') or row.get('amount') or '').strip()
    
    # 店舗名から店舗コードを抽出（例: "0002:オザム日の出店" → "0002"）
    store_code = ''
    store_name = ''
    if store_name_full:
        if ':' in store_name_full:
            parts = store_name_full.split(':', 1)
            store_code = parts[0].strip()
            store_name = parts[1].strip() if len(parts) > 1 else store_name_full
        else:
            # コロンがない場合は、先頭の数字を店舗コードとして扱う
            import re
            match = re.match(r'^(\d+)', store_name_full)
            if match:
                store_code = match.group(1)
                store_name = store_name_full
            else:
                store_code = store_name_full[:10]  # フォールバック
                store_name = store_name_full

    # 必須フィールドチェック
    if not store_code:
        raise ValueError(f"店舗コードが空です（店舗名: {store_name_full}）")
    if not intake_date_str:
        raise ValueError("預かり日が空です")

    # 日付パース
    intake_date = _parse_date(intake_date_str)

    # 金額パース（数値に変換）
    amount = _parse_amount(amount_str) if amount_str else None

    # 店舗マスタから店舗を取得（存在しない場合は作成）
    store = _get_or_create_store(store_code, store_name)

    # バッチ内重複の早期スキップ
    dedup_key = (store_code, intake_date, tag_number, slip_number if slip_number else None)
    if seen_in_batch is not None and dedup_key in seen_in_batch:
        logger.debug(f"バッチ内重複をスキップ: {store_code}/{slip_number}/{tag_number}/{intake_date}")
        return 'skipped'

    # 未コミットの add() が後続の query から見えるよう flush し、
    # その上で DB 上の既存レコードをチェックする
    db.session.flush()
    existing = IntakeItem.query.filter_by(
        store_code=store_code,
        intake_date=intake_date,
        tag_number=tag_number,
        slip_number=slip_number if slip_number else None
    ).first()

    if existing:
        if seen_in_batch is not None:
            seen_in_batch.add(dedup_key)
        logger.debug(f"重複データをスキップ: {store_code}/{slip_number}/{tag_number}/{intake_date}")
        return 'skipped'

    # 入荷状態を取得（初期状態）
    received_status = ItemStatus.query.filter_by(status_code='received').first()

    # 新規作成
    intake_item = IntakeItem(
        store_id=store.id,
        store_code=store_code,
        store_name=store_name or store.store_name,
        slip_number=slip_number if slip_number else None,
        tag_number=tag_number,
        intake_date=intake_date,
        customer_name=customer_name,
        customer_code=customer_code,
        product_name=product_name,
        amount=amount,
        status_id=received_status.id if received_status else None,  # 初期状態を設定
        imported_at=now_jst(),  # CSV取り込み日時を記録
        # 後方互換性のため旧フィールドにもコピー
        item_code=tag_number,
        item_name=product_name,
    )

    db.session.add(intake_item)
    if seen_in_batch is not None:
        seen_in_batch.add(dedup_key)
    logger.debug(f"新規作成: {store_code}/{tag_number}/{intake_date}")

    return 'created'


def _get_or_create_store(store_code: str, store_name: Optional[str] = None) -> Store:
    """
    店舗コードから店舗を取得、存在しない場合は作成する

    Args:
        store_code (str): 店舗コード
        store_name (str, optional): 店舗名

    Returns:
        Store: 店舗オブジェクト
    """
    store = Store.query.filter_by(store_code=store_code).first()

    if not store:
        # 店舗が存在しない場合は新規作成
        store = Store(
            store_code=store_code,
            store_name=store_name or f"店舗{store_code}",
            is_active=True
        )
        db.session.add(store)
        db.session.flush()  # ID を取得するため
        logger.info(f"新しい店舗を作成: {store_code} - {store.store_name}")

    return store


def _parse_date(date_str: str) -> date:
    """
    日付文字列をパースする

    対応フォーマット:
        - YYYY-MM-DD
        - YYYY/MM/DD
        - YYYYMMDD
        - 上のいずれかに時刻が付いたもの（"2026/11/25 16：45"）。日付の部分だけを読む

    Args:
        date_str (str): 日付文字列

    Returns:
        date: 日付オブジェクト

    Raises:
        ValueError: パースできない形式の場合
    """
    # 時刻つきは空白より前（日付の部分）だけを見る。
    # 半蔵の CSV は 2026-11-25 から「預り日時」= "YYYY/MM/DD HH：MM"（全角コロン）になった。
    parts = (date_str or '').split()
    day = parts[0] if parts else ''

    try:
        # ハイフン区切り
        if '-' in day:
            return datetime.strptime(day, '%Y-%m-%d').date()

        # スラッシュ区切り
        if '/' in day:
            return datetime.strptime(day, '%Y/%m/%d').date()

        # 区切りなし（8桁）
        if len(day) == 8 and day.isdigit():
            return datetime.strptime(day, '%Y%m%d').date()
    except ValueError:
        pass

    raise ValueError(f"日付のパースに失敗: {date_str}")


def _parse_amount(amount_str: str) -> Optional[int]:
    """
    金額文字列をパースする

    カンマ、円記号、空白を除去して数値に変換

    Args:
        amount_str (str): 金額文字列（例: "1,234円", "1234", "￥1,234"）

    Returns:
        int: 金額（円単位）、パースできない場合は None
    """
    if not amount_str:
        return None

    # カンマ、円記号、￥、空白を除去
    cleaned = amount_str.replace(',', '').replace('円', '').replace('￥', '').replace(' ', '')

    try:
        return int(cleaned)
    except ValueError:
        logger.warning(f"金額のパースに失敗: {amount_str}")
        return None
