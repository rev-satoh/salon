from flask import Flask, request, jsonify, current_app, send_from_directory
from flask_cors import CORS
import requests
import random
from bs4 import BeautifulSoup
import urllib.parse
import re
import time
import os
import json
import datetime
import traceback # エラー詳細ログのためにインポート
import tempfile # 一時ファイル作成用
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException
from PIL import Image
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from feature_page_scraper import check_feature_page_ranking # 新しいスクレイパーをインポート
import threading # ロック機能のためにインポート
from utils import sse_format, get_lat_lng_from_address, expand_meo_tasks # 共通関数をインポート
from hpb_scraper import check_hotpepper_ranking
from meo_scraper import check_meo_ranking
from ubereats_scraper import check_ubereats_ranking
from task_runner import run_scheduled_check, update_history
from driver_manager import get_attached_chrome, get_webdriver, keep_window_open
from excel_generator import create_excel_report # Excel生成関数をインポート
# salon_board_automator は playwright に依存する。playwright はMacローカル運用専用で
# Render等のサーバ環境には入れていないため、トップレベルでimportするとアプリ全体が
# 起動不能になる（2026-09-21 Renderデプロイ失敗の真因）。実際に投稿する時だけ読み込む。
import config # 設定ファイルをインポート

# app.pyと同じ階層にある静的ファイル(css, js, html)を読み込めるように設定
app = Flask(__name__, static_folder='.', static_url_path='')

# --- CORS(Cross-Origin Resource Sharing)の設定 ---
# 本番環境では、特定のオリジンのみを許可することが推奨されます。
# 例: origins=["http://localhost:5001", "https://your-production-domain.com"]
CORS(app, resources={r"/api/*": {"origins": "*"}, r"/*": {"origins": "*"}})

# --- 環境変数の読み込み ---
# config.py内でdotenv.load_dotenv()が呼ばれていることを想定
if not config.GOOGLE_API_KEY:
    app.logger.warning("GOOGLE_API_KEYが.envファイルに設定されていません。MEO計測機能は利用できません。")

SALON_BOARD_SETTINGS_FILE = 'salon_board_settings.json'
# --- グローバル変数と設定 ---

# --- 計測ジョブの同時実行を防ぐためのロック（レーン別） ---
# 🔴 レーン＝同時に走らせてよい計測の単位。レーンが違えば並行計測でき、同じレーンの中は
#    従来どおり1本ずつ（取れなければ busy で弾く）。ブラウザはレーンごとに別
#    （HPB・MEO＝計測ごとに起動するヘッドレスChrome／Uber＝専用Chrome 9225 にアタッチ）。
#    レーンの定義はこの表1か所だけ（task_runner.LANES が正本）。レーンを増減する時はそこを直す。
#    2026-09-27 社長決定：HPB通常＋特集（同じホットペッパー）／MEO／Uber Eats の3本。
from task_runner import LANES, lane_of_task_type
LANE_HPB = 'hpb'
LANE_MEO = 'meo'
LANE_UBEREATS = 'ubereats'
measurement_locks = {lane: threading.Lock() for lane in LANES}
LANE_LABELS = {lane: spec['label'] for lane, spec in LANES.items()}
# 手動計測はキーワード1件ごとに別リクエスト（間に数秒の待ち）で、その隙間はロックが空く。
# 最後の計測が終わってから この秒数は「計測中」とみなし、live_reload の入れ替えを止める。
MEASUREMENT_IDLE_GRACE_SECONDS = 60
_last_measurement_finished_at = 0.0


def release_measurement(lane):
    """レーンのロックを外し、最終計測時刻を記録する（live_reload の猶予判定に使う）。"""
    global _last_measurement_finished_at
    _last_measurement_finished_at = time.monotonic()
    measurement_locks[lane].release()


def acquire_measurement_lanes(lanes):
    """必要なレーンのロックを全部取る。1本でも取れなければ取った分を戻して、使用中のレーンを返す。"""
    acquired = []
    for lane in sorted(lanes):
        if measurement_locks[lane].acquire(blocking=False):
            acquired.append(lane)
        else:
            for got in acquired:
                release_measurement(got)
            return lane
    return None


def with_app_context(generator_func):
    """SSEのジェネレータをアプリコンテキスト内で回す。
    🔴 ストリームはリクエスト処理が戻った後に回るため、そのままだとスクレイパー内の
       current_app.logger が "Working outside of application context" で落ちる
       （2026-09-27 手動HPB計測で実測）。全計測ストリームはこれを通す。"""
    def wrapped():
        with app.app_context():
            yield from generator_func()
    return wrapped()


def busy_message(lane):
    return f"現在、{LANE_LABELS[lane]}の計測が実行中です。しばらく待ってから再度お試しください。"


def any_measurement_running():
    return any(lock.locked() for lock in measurement_locks.values())


def measurement_reload_blocked():
    """live_reload 用：どれかのレーンが計測中、または最後の計測から猶予時間内なら入れ替えない。"""
    if any_measurement_running():
        return True
    return (time.monotonic() - _last_measurement_finished_at) < MEASUREMENT_IDLE_GRACE_SECONDS

# 🔴 コードが変わったら自分で入れ替わる（共通部品＝全常駐サーバで同じ1本を使う）。
#    背景＝常駐プロセスは起動時のコードを抱え、直しても画面の再読み込みでは直らない
#    （2026-09-03・管理PLで発生）。ツールごとに別方式を作らない。
#    計測の実行中（どれかのレーンのロック使用中＋最終計測後60秒）は入れ替えない＝走っているSeleniumを殺さない。
#    live_reload はMacローカル開発専用の共通部品（companyリポジトリ内）。Render等の
#    サーバ環境には存在しないため、「使えるときだけ有効化する」（2026-09-21）。
import sys as _sys
from pathlib import Path as _Path

_LIVE_RELOAD_COMMON = _Path(
    os.environ.get(
        "LIVE_RELOAD_COMMON_DIR",
        "/Users/satoudaisuke/anaconda/company/.company/開発部/tools/_common",
    )
)
try:
    if not _LIVE_RELOAD_COMMON.is_dir():
        raise FileNotFoundError(_LIVE_RELOAD_COMMON)
    if str(_LIVE_RELOAD_COMMON) not in _sys.path:
        _sys.path.insert(0, str(_LIVE_RELOAD_COMMON))
    from live_reload import LiveReload  # noqa: E402

    LiveReload(_Path(__file__).resolve().parent, title="順位チェッカー",
               entry=_Path(__file__).resolve(),
               busy=measurement_reload_blocked).install_flask(app)
except (ImportError, FileNotFoundError, OSError) as _live_reload_error:
    # 本番（Render）には共通部品が無い＝自動リロード無しで通常起動する。
    app.logger.info("live_reload を無効化して起動します: %s", _live_reload_error)
# 中断フラグもレーンごと（あるレーンの中断ボタンで他のレーンの計測まで止めない）
cancel_events = {lane: threading.Event() for lane in LANES}


def start_lane(lane):
    """単発計測エンドポイントの入口：レーンのロックを取って中断フラグを下ろす。取れなければ429の応答を返す。"""
    if not measurement_locks[lane].acquire(blocking=False):
        return jsonify({"error": busy_message(lane), "busy": True, "lane": lane}), 429
    cancel_events[lane].clear()
    return None

# --- ヘルパー関数 (ファイルの読み書き) ---
def load_json_file(filename):
    if not os.path.exists(filename):
        return []
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return []

def save_json_file(filename, data):
    with open(filename, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

# --- エラーハンドリング ---
@app.errorhandler(400)
def bad_request(error):
    return jsonify({"error": "Bad Request", "message": str(error)}), 400

@app.errorhandler(404)
def not_found(error):
    return jsonify({"error": "Not Found", "message": "リソースが見つかりません。"}), 404

@app.errorhandler(500)
def internal_server_error(error):
    return jsonify({"error": "Internal Server Error", "message": "サーバー内部でエラーが発生しました。"}), 500

@app.route('/')
def index():
    return app.send_static_file('index.html')

# --- スクリーンショット配信用エンドポイント ---
@app.route('/screenshots/<path:filename>')
def serve_screenshot(filename):
    """screenshotsディレクトリから画像を配信する"""
    return send_from_directory(config.SCREENSHOT_DIR, filename)

# 追加: OneDrive内のスクリーンショットフォルダを配信するルート
@app.route('/Users/satoudaisuke/Library/CloudStorage/OneDrive-合同会社リビジョン/画像/salon/screenshots/<path:filename>')
def serve_onedrive_screenshots(filename):
    # 実際の保存先ディレクトリ
    directory = '/Users/satoudaisuke/Library/CloudStorage/OneDrive-合同会社リビジョン/画像/salon/screenshots'
    return send_from_directory(directory, filename)

@app.route('/api/cancel-measurement', methods=['POST'])
def cancel_measurement_api():
    # lane 指定（LANES のキー）があればそのレーンだけ中断。無ければ両方（旧画面互換）。
    data = request.get_json(silent=True) or {}
    lane = data.get('lane') or request.args.get('lane')
    lanes = [lane] if lane in cancel_events else list(cancel_events)
    for target in lanes:
        cancel_events[target].set()
    return jsonify({"status": "cancel_requested", "lanes": lanes}), 200

@app.route('/check-ranking', methods=['GET', 'POST'])
def check_ranking_api():
    save_screenshot = True
    if request.method == 'POST':
        data = request.get_json()
        save_screenshot = data.get('save_screenshot', True)
    else: # GETリクエストの場合
        data = {
            'serviceKeyword': request.args.get('serviceKeyword'),
            'salonName': request.args.get('salonName'),
            'areaCodes': json.loads(request.args.get('areaCodes', '{}'))
        }
        if request.args.get('save_screenshot'):
            save_screenshot = request.args.get('save_screenshot').lower() == 'true'

    serviceKeyword = data['serviceKeyword']
    salonName = data['salonName']
    areaCodes = data['areaCodes']
    
    app.logger.info(f"check_ranking_api called. save_screenshot={save_screenshot}")

    busy = start_lane(LANE_HPB)
    if busy:
        return busy

    def generate_stream():
        try:
            try:
                yield sse_format({"status": "ブラウザを起動しています..."})
                with get_webdriver() as driver:
                    try:
                        for message in check_hotpepper_ranking(driver, serviceKeyword, salonName, areaCodes, save_screenshot=save_screenshot):
                            if cancel_events[LANE_HPB].is_set():
                                yield sse_format({"cancelled": True, "status": "計測を中断しました。"})
                                return
                            yield message
                    except TypeError as e:
                        if "unexpected keyword argument 'save_screenshot'" in str(e):
                            app.logger.warning("check_hotpepper_rankingはsave_screenshot引数をサポートしていません。引数なしで実行します。")
                            yield from check_hotpepper_ranking(driver, serviceKeyword, salonName, areaCodes)
                        else:
                            raise e
            except Exception as e:
                app.logger.error(f"手動計測中にエラー: {e}\n{traceback.format_exc()}")
                yield sse_format({"error": f"計測中にエラーが発生しました: {str(e)}"})
        finally:
            release_measurement(LANE_HPB) # ストリームが終了したら必ずロックを解放

    # ストリーミングレスポンスを返す
    return app.response_class(with_app_context(generate_stream), mimetype='text/event-stream')

@app.route('/check-meo-ranking', methods=['GET'])
def check_meo_ranking_api():
    keyword = request.args.get('keyword')
    location = request.args.get('location')

    busy = start_lane(LANE_MEO)
    if busy:
        return busy

    def generate_stream():
        try:
            try:
                with get_webdriver() as driver:
                    for message in check_meo_ranking(driver, keyword, location):
                        if cancel_events[LANE_MEO].is_set():
                            yield sse_format({"cancelled": True, "status": "計測を中断しました。"})
                            return
                        yield message
            except Exception as e:
                app.logger.error(f"MEO計測でのWebDriver生成中にエラー: {e}")
                yield sse_format({"error": "ブラウザの起動に失敗しました。"})
        finally:
            release_measurement(LANE_MEO)

    return app.response_class(with_app_context(generate_stream), mimetype='text/event-stream')

@app.route('/check-ubereats-ranking', methods=['GET'])
def check_ubereats_ranking_api():
    store_name = request.args.get('storeName', '').strip()
    keyword = request.args.get('keyword', '').strip()
    address = request.args.get('address', '').strip()
    address_label = request.args.get('addressLabel', '').strip() or address
    if not store_name or not keyword or not address:
        return jsonify({"error": "店舗名、検索キーワード、配達先住所が必要です。"}), 400

    busy = start_lane(LANE_UBEREATS)
    if busy:
        return busy

    def generate_stream():
        try:
            yield sse_format({"status": "Uber Eats計測用Chromeに接続しています..."})
            with app.app_context():
                with get_attached_chrome(
                    port=config.UBER_EATS_REMOTE_DEBUGGING_PORT,
                    user_data_dir=config.UBER_EATS_CHROME_PROFILE_DIR,
                    close_when_done=True,  # 正常に終わった時だけ窓を閉じる（画像認証・エラー・中断は残す）
                ) as driver:
                    for message in check_ubereats_ranking(driver, keyword, store_name, address):
                        if cancel_events[LANE_UBEREATS].is_set():
                            keep_window_open(driver)
                            yield sse_format({"cancelled": True, "status": "計測を中断しました。"})
                            return
                        yield message
        except Exception as e:
            app.logger.error(f"Uber Eats計測でのWebDriver生成中にエラー: {e}\n{traceback.format_exc()}")
            yield sse_format({"error": f"ブラウザの起動またはUber Eats計測に失敗しました: {str(e)}"})
        finally:
            release_measurement(LANE_UBEREATS)

    return app.response_class(with_app_context(generate_stream), mimetype='text/event-stream')

# --- 特集ページ一括計測API ---
@app.route('/api/run-feature-page-tasks', methods=['GET'])
def run_feature_page_tasks_api():
    feature_page_url = request.args.get('featurePageUrl')
    salon_names_json = request.args.get('salonNames')

    salon_names = json.loads(salon_names_json)

    busy = start_lane(LANE_HPB)
    if busy:
        return busy

    def generate_stream():
        try:
            try:
                with get_webdriver() as driver:
                    # 特集ページ用のスクレイパーを呼び出す
                    yield from check_feature_page_ranking(driver, feature_page_url, salon_names)
            except Exception as e:
                app.logger.error(f"特集ページ一括計測でのWebDriver生成中にエラー: {e}")
                yield sse_format({"error": "ブラウザの起動に失敗しました。"})
        finally:
            release_measurement(LANE_HPB)

    return app.response_class(with_app_context(generate_stream), mimetype='text/event-stream')

# --- 特集ページ順位計測API ---
@app.route('/check-feature-page-ranking', methods=['GET'])
def check_feature_page_ranking_api():
    feature_page_url = request.args.get('featurePageUrl')
    salon_name = request.args.get('salonName')

    busy = start_lane(LANE_HPB)
    if busy:
        return busy

    def generate_stream():
        try:
            try:
                yield sse_format({"status": "ブラウザを起動しています..."})
                with get_webdriver() as driver:
                    # 特集ページ用のスクレイパーを呼び出す
                    yield from check_feature_page_ranking(driver, feature_page_url, [salon_name])
            except Exception as e:
                app.logger.error(f"特集ページ計測でのWebDriver生成中にエラー: {e}")
                yield sse_format({"error": "ブラウザの起動に失敗しました。"})
        finally:
            release_measurement(LANE_HPB)

    return app.response_class(with_app_context(generate_stream), mimetype='text/event-stream')


@app.route('/api/auto-tasks', methods=['GET', 'POST'])
def handle_auto_tasks():
    if request.method == 'GET':
        # ファイルが存在しない場合や空の場合のハンドリングを追加
        tasks = load_json_file(config.TASKS_FILE)
        return jsonify(tasks)
    if request.method == 'POST':
        tasks = request.get_json()
        # Googleマップのカンマ区切り（地点・キーワード）は組合せごとの個別タスクへ展開して保存する
        if isinstance(tasks, list):
            tasks = expand_meo_tasks(tasks)
        save_json_file(config.TASKS_FILE, tasks)
        return jsonify({"message": "設定を保存しました"}), 200

@app.route('/api/salon-board/settings', methods=['GET', 'POST'])
def handle_salon_board_settings():
    if request.method == 'GET':
        return jsonify(load_json_file(SALON_BOARD_SETTINGS_FILE))
    elif request.method == 'POST':
        data = request.get_json()
        save_json_file(SALON_BOARD_SETTINGS_FILE, data)
        return jsonify({"message": "設定を保存しました"}), 200

@app.route('/api/save-auto-history-entry', methods=['POST'])
def save_auto_history_entry():
    """手動実行された自動計測タスクの結果を1件保存する"""
    data = request.get_json()
    if not data or 'task' not in data or 'result' not in data:
        return "タスク情報と結果が必要です", 400

    task = data['task']
    result = data['result']
    task_id = task['id']
    today = datetime.date.today().strftime('%Y/%m/%d')
    
    # --- タスクタイプに応じた履歴ファイル名を取得 ---
    history_filename = config.HISTORY_FILES.get(task.get('type', 'normal'))
    if not history_filename:
        app.logger.warning(f"不明なタスクタイプの履歴は保存できません: {task.get('type')}")
        return jsonify({"error": "不明なタスクタイプです"}), 400

    history = load_json_file(history_filename)
    
    # update_history関数を呼び出す
    update_history(history, task, today, result.get('rank', '圏外'), result.get('screenshot_path'), result.get('food_rank'))

    save_json_file(history_filename, history)
    return jsonify({"message": f"タスク '{task_id}' の履歴を保存しました。"}), 200

@app.route('/api/auto-history', methods=['GET'])
def get_auto_history():
    # --- 3つの履歴ファイルをマージして返す ---
    all_history = []
    for filename in config.HISTORY_FILES.values():
        all_history.extend(load_json_file(filename))
    return jsonify(all_history)

@app.route('/api/schedule', methods=['GET', 'POST'])
def handle_schedule():
    if request.method == 'GET':
        return jsonify(load_scheduler_config())

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        hour = data.get('hour')
        minute = data.get('minute')
        enabled = data.get('enabled')

        if not (isinstance(hour, int) and 0 <= hour <= 23 and isinstance(minute, int) and 0 <= minute <= 59):
            return "無効な時間です", 400
        if not isinstance(enabled, bool):
            return "enabled（自動計測ON/OFF）を true/false で指定してください", 400

        save_json_file(config.SCHEDULER_CONFIG_FILE, {"hour": hour, "minute": minute, "enabled": enabled})
        # 時刻の変更は再起動なしで反映する（ON/OFFは実行時に設定ファイルを読み直して判定）
        scheduler.reschedule_job(SCHEDULED_JOB_ID, trigger='cron', hour=hour, minute=minute)
        if enabled:
            message = f"保存しました。毎日 {hour:02d}:{minute:02d} に自動計測を実行します。"
        else:
            message = "保存しました。自動計測はOFFです（定時の計測は実行しません）。"
        return jsonify({"message": message}), 200

@app.route('/api/measured-today', methods=['POST'])
def measured_today_api():
    """指定タスクのうち「本日の履歴が既に記録されているもの」を返す。

    フロント側が回線断からストリームへ再接続する際、二重計測を避けて
    未計測タスクだけを再開するために使う（切断されたストリームはサーバ側でも
    GeneratorExitで停止するが、完了済みタスクの結果は履歴へ逐次保存済み）。
    """
    data = request.get_json(silent=True) or {}
    task_ids = data.get('task_ids') or []
    if not isinstance(task_ids, list):
        return bad_request('task_idsは配列で指定してください。')

    today = datetime.date.today().strftime('%Y/%m/%d')
    all_tasks = load_json_file(config.TASKS_FILE)
    task_type_by_id = {t.get('id'): t.get('type', 'normal') for t in all_tasks}

    # 履歴ファイルは種別ごとに分かれているため、必要なものだけ読む
    history_cache = {}

    def measured(task_id):
        task_type = task_type_by_id.get(task_id, 'normal')
        history_key = task_type if task_type in config.HISTORY_FILES else 'normal'
        if history_key not in history_cache:
            history_cache[history_key] = load_json_file(config.HISTORY_FILES[history_key])
        entry = next((h for h in history_cache[history_key] if h.get('id') == task_id), None)
        if not entry:
            return False
        return any(log.get('date') == today for log in entry.get('log', []))

    completed = [tid for tid in task_ids if measured(tid)]
    completed_set = set(completed)
    remaining = [tid for tid in task_ids if tid not in completed_set]

    return jsonify({
        "date": today,
        "completed": completed,
        "remaining": remaining,
        "measuring": any_measurement_running(),
        "measuring_lanes": {lane: lock.locked() for lane, lock in measurement_locks.items()},
    })


@app.route('/api/run-tasks-manually', methods=['GET', 'POST'])
def run_tasks_manually():
    """
    フロントエンドから手動でトリガーされた複数のタスクを、ストリーミングで実行・進捗報告するAPI。
    ブラウザの起動を一度に抑えることで、リソース消費を削減する。
    """
    save_screenshot = True
    if request.method == 'POST':
        data = request.get_json()
        task_ids = data.get('task_ids')
        save_screenshot = data.get('save_screenshot', True)
    else:
        # GETリクエストの場合（旧バージョンとの互換性のため）
        task_ids_json = request.args.get('task_ids')
        task_ids = json.loads(task_ids_json) if task_ids_json else None
        if request.args.get('save_screenshot'):
            save_screenshot = request.args.get('save_screenshot').lower() == 'true'

    app.logger.info(f"run_tasks_manually called. save_screenshot={save_screenshot}")

    # --- ストリーム開始前に、選ばれたタスクの種類に必要なレーンのロックを全部取る ---
    #     （種類→レーンは LANES の表で決まる。混在なら複数。1本でも使用中なら busy）
    lanes = lanes_for_task_ids(task_ids)
    busy_lane = acquire_measurement_lanes(lanes)
    if busy_lane:
        # すぐにエラーレスポンスを返すためのダミーのストリーム
        def error_stream():
            yield sse_format({
                "error": busy_message(busy_lane),
                "busy": True,
                "lane": busy_lane,
            })
        return app.response_class(error_stream(), mimetype='text/event-stream')
    held = set(lanes)
    for lane in lanes:
        cancel_events[lane].clear()

    def cancelled():
        return any(cancel_events[lane].is_set() for lane in held)

    def release_lane_early(lane):
        # 混在実行で先に終わったレーンは、残りのレーンの実行中に空けておく
        if lane in held:
            held.discard(lane)
            release_measurement(lane)

    def generate_stream():
        try:
            with app.app_context():
                # run_scheduled_check と同様のロジックだが、進捗をyieldで返す
                try:
                    for message in run_scheduled_check(task_ids_to_run=task_ids, stream_progress=True, save_screenshot=save_screenshot, on_lane_done=release_lane_early):
                        if cancelled():
                            yield sse_format({"cancelled": True, "status": "計測を中断しました。"})
                            return
                        yield message
                except TypeError as e:
                    if "unexpected keyword argument 'save_screenshot'" in str(e):
                        app.logger.warning("run_scheduled_checkはsave_screenshot引数をサポートしていません。引数なしで実行します。")
                        for message in run_scheduled_check(task_ids_to_run=task_ids, stream_progress=True, on_lane_done=release_lane_early):
                            if cancelled():
                                yield sse_format({"cancelled": True, "status": "計測を中断しました。"})
                                return
                            yield message
                    else:
                        raise e
        except Exception as e:
            app.logger.error(f"run_tasks_manually error: {e}\n{traceback.format_exc()}")
            yield sse_format({"error": f"システムエラーが発生しました: {str(e)}"})
        finally:
            for lane in list(held):
                release_measurement(lane) # ストリームが終了したら必ずロックを解放

    return app.response_class(with_app_context(generate_stream), mimetype='text/event-stream')


def lanes_for_task_ids(task_ids):
    """実行対象タスクの種類から、必要なレーンの集合を返す（task_ids が空＝全タスク）。"""
    all_tasks = load_json_file(config.TASKS_FILE)
    if task_ids:
        wanted = set(task_ids)
        all_tasks = [t for t in all_tasks if t.get('id') in wanted]
    lanes = {lane_of_task_type(t.get('type', 'normal')) for t in all_tasks}
    return lanes or {LANE_HPB}


@app.route('/api/run-auto-check-now', methods=['POST'])
def run_auto_check_now_api():
    """【旧API・互換性のため残置】手動で自動計測ジョブをトリガーするAPI"""
    data = request.get_json()
    task_ids = data.get('task_ids') if data else None

    # --- 必要なレーンのロックを全部取る ---
    lanes = lanes_for_task_ids(task_ids)
    busy_lane = acquire_measurement_lanes(lanes)
    if busy_lane:
        return jsonify({"error": busy_message(busy_lane), "busy": True, "lane": busy_lane}), 429

    try:
        app.logger.info("手動での自動計測ジョブを開始します。")
        # run_scheduled_checkはジェネレータなので、ループで回して実行させる
        for _ in run_scheduled_check(task_ids_to_run=task_ids):
            pass
        return jsonify({"message": f"{len(task_ids or [])}件のタスクを実行しました。ページをリロードして結果を確認してください。"}), 200
    finally:
        for lane in lanes:
            release_measurement(lane)

@app.route('/download_excel', methods=['POST'])
def download_excel():
    """
    フロントエンドからデータを受け取り、excel_generatorモジュールを使って
    グラフ付きのExcelファイルを生成して返す。
    """
    data = request.get_json()

    try:
        # Excel生成ロジックを外部モジュールに委譲
        excel_output = create_excel_report(
            data['groupKey'], data['groupData'], data['activeSearchType']
        )
        # ファイルをレスポンスとして返す
        return app.response_class(
            excel_output.read(),
            headers={
                "Content-Disposition": f"attachment; filename={urllib.parse.quote(data['groupKey'])}.xlsx",
                "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            }
        )
    except Exception as e:
        app.logger.error(f"Excelファイル生成中にエラー: {e}\n{traceback.format_exc()}")
        return jsonify({"error": f"Excelファイルの生成に失敗しました: {e}"}), 500

@app.route('/api/post-blog', methods=['POST'])
def post_blog_api():
    """
    フロントエンドからブログ投稿リクエストを受け取り、自動化処理を呼び出すAPI。
    """
    # playwright未導入の環境（Render等）では投稿機能は利用できない
    try:
        from salon_board_automator import post_blog_to_store
    except ImportError as e:
        app.logger.error(f"salon_board_automatorの読み込みに失敗（playwright未導入の可能性）: {e}")
        return jsonify({
            "status": "error",
            "message": "この環境ではサロンボード自動投稿は利用できません（playwright未導入）。Macのターミナルから実行してください。"
        }), 503

    # フォームデータとファイルを受け取る
    store_ids_json = request.form.get('store_ids')
    title = request.form.get('title')
    content = request.form.get('content')
    category = request.form.get('category')
    publish_status = request.form.get('publish_status', 'publish') # 'publish' or 'draft'
    image_file = request.files.get('image')

    if not store_ids_json:
         return jsonify({"status": "error", "message": "店舗IDが指定されていません。"}), 400
    
    try:
        store_ids = json.loads(store_ids_json)
    except json.JSONDecodeError:
        return jsonify({"status": "error", "message": "店舗IDの形式が不正です。"}), 400

    if not all([store_ids, title, content, category]):
        return jsonify({"status": "error", "message": "必須項目（店舗ID, タイトル, 本文, カテゴリ）が不足しています。"}), 400

    # 順位チェック実行中の警告ログ
    if any_measurement_running():
        app.logger.warning("現在、順位チェック等の計測タスクが実行中です。PCの負荷が高まり、ブログ投稿処理が遅延またはタイムアウトする可能性があります。")

    # 画像ファイルがある場合、一時ファイルとして保存
    temp_image_path = None
    try:
        if image_file:
            # 拡張子を取得
            _, ext = os.path.splitext(image_file.filename)
            # 一時ファイルを作成 (delete=Falseにして、後で手動で削除する)
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as temp_f:
                image_file.save(temp_f)
                temp_image_path = temp_f.name

        # 複数店舗対応を想定し、ループで処理する
        results = []
        for store_id in store_ids:
            try:
                # Step2で作成する自動化ロジックを呼び出す
                result = post_blog_to_store(
                    store_id=store_id,
                    title=title,
                    content=content,
                    category=category,
                    publish_status=publish_status,
                    image_path=temp_image_path
                )
                results.append(result)
            except Exception as e:
                app.logger.error(f"ブログ投稿処理中にエラー (store_id: {store_id}): {e}\n{traceback.format_exc()}")
                results.append({"store_id": store_id, "status": "error", "message": f"サーバー側で予期せぬエラーが発生しました: {e}"})

        # 1件でも成功があれば全体としては成功として返す（詳細はresults内で確認）
        has_success = any(r.get('status') == 'success' for r in results)
        if has_success:
            return jsonify({"status": "completed", "results": results}), 200
        else:
            return jsonify({"status": "failed", "results": results}), 500
            
    finally:
        # 一時ファイルの削除 (成功・失敗に関わらず必ず実行)
        if temp_image_path and os.path.exists(temp_image_path):
            try:
                os.remove(temp_image_path)
            except Exception as e:
                app.logger.warning(f"一時ファイルの削除に失敗しました: {e}")

# --- アプリケーションの起動とスケジューラの設定 ---
scheduler = BackgroundScheduler(daemon=True)

def scheduled_job_wrapper():
    """スケジューラから呼び出されるラッパー関数"""
    # ON/OFFは実行のたびに設定ファイルを読み直して判定する（再起動なしで効かせるため）
    if not load_scheduler_config().get('enabled'):
        app.logger.info("自動計測ジョブ：自動計測がOFFのため、定時の計測をスキップします。")
        return
    # レーンごとに取れた分だけ実行する（どれかのレーンが手動計測中でも、他のレーンの定時計測は走らせる）。
    lanes = set()
    for lane in LANES:
        if measurement_locks[lane].acquire(blocking=False):
            lanes.add(lane)
        else:
            app.logger.warning(f"自動計測ジョブ：{LANE_LABELS[lane]}の計測が実行中のため、{LANE_LABELS[lane]}分はスキップします。")
    if not lanes:
        return
    with app.app_context():
        try:
            # run_scheduled_checkはジェネレータなので、ループで回して実行させる
            for _ in run_scheduled_check(lanes=lanes):
                pass
        finally:
            for lane in lanes:
                release_measurement(lane)

SCHEDULED_JOB_ID = 'daily_auto_measure'

def load_scheduler_config():
    """スケジューラ設定を読み込む。設定ファイルが無い・壊れている・enabled が無い場合は OFF 扱い。"""
    result = {"hour": 9, "minute": 0, "enabled": False}
    if os.path.exists(config.SCHEDULER_CONFIG_FILE):
        try:
            saved = load_json_file(config.SCHEDULER_CONFIG_FILE)
            if isinstance(saved, dict):
                result.update({k: saved[k] for k in ("hour", "minute", "enabled") if k in saved})
        except Exception:
            pass
    result["enabled"] = result.get("enabled") is True
    return result

# 設定ファイルから実行時間を読み込む
scheduler_setting = load_scheduler_config() # 修正: 汎用関数を呼び出す
run_hour = scheduler_setting.get('hour', 9)
run_minute = scheduler_setting.get('minute', 0)

# 毎日指定された時間にジョブを実行
scheduler.add_job(
    scheduled_job_wrapper,
    'cron',
    id=SCHEDULED_JOB_ID,
    hour=run_hour,
    minute=run_minute,
    misfire_grace_time=3600  # 実行予定時刻から1時間以内なら、遅れても実行する
)

# --- 起動時に一度だけ実行するデータ移行処理 ---
def migrate_meo_history_ids():
    """
    古い形式のMEO履歴IDを新しい `[google]-` プレフィックス付きのIDに移行する。
    この関数はアプリケーション起動時に一度だけ実行される。
    """
    with app.app_context():
        history_meo = load_json_file(config.HISTORY_FILES['google'])
        updated = False
        for item in history_meo:
            task = item.get('task', {})
            task_id = item.get('id')
            # IDが '[google]-' プレフィックスを持たず、かつタイプが 'google' のものを対象とする
            if task.get('type') == 'google' and task_id and not task_id.startswith('[google]-'):
                app.logger.info(f"古いMEO履歴IDを移行します: {task_id}")
                # IDを分解して再構築する
                parts = task_id.split('-')
                if len(parts) >= 3:
                    salon_name = parts[0]
                    search_location = parts[1]
                    keyword = '-'.join(parts[2:]) # キーワードにハイフンが含まれる場合を考慮
                    new_id = f"[google]-{salon_name}-{search_location}-{keyword}"
                    item['id'] = new_id
                    task['id'] = new_id
                    updated = True
                else:
                    app.logger.warning(f"古いMEO履歴IDの形式が不正です。スキップします: {task_id}")
        
        if updated:
            save_json_file(config.HISTORY_FILES['google'], history_meo)
            app.logger.info("MEO履歴IDの移行が完了しました。")

migrate_meo_history_ids()

scheduler.start()
app.logger.info(f"スケジューラを起動しました。毎日{run_hour:02d}:{run_minute:02d}に定時ジョブを起動します（自動計測{'ON' if scheduler_setting.get('enabled') else 'OFF＝実行時にスキップ'}・猶予時間: 1時間）。")

if __name__ == '__main__':
    # Flaskアプリを起動
    app.run(debug=True, port=5001, use_reloader=False) # use_reloader=Falseが重要
