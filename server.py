import secrets
import functools

from flask import (Flask, jsonify, send_from_directory, send_file, request,
                   redirect, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
import sqlite3
import os
import ssl
import threading
from datetime import datetime, timedelta
import json
import time

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "lost_and_found.db")
IMAGES_DIR = os.path.join(BASE_DIR, "images")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

# 确保目录存在
os.makedirs(IMAGES_DIR, exist_ok=True)

# 读取配置文件
with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
    config = json.load(f)

WEBUI_FILE = config.get('WEBUI_FILE', 'webUI0.03.html')

# ---------- 登录相关配置 ----------
ADMIN_USER = config.get('ADMIN_USER', 'admin')
DEFAULT_PASSWORD = 'lostfound2026'
ADMIN_PASSWORD_HASH = config.get('ADMIN_PASSWORD_HASH')
if not ADMIN_PASSWORD_HASH:
    # 首次启动：写入默认密码的哈希，提示用 set_password.py 修改
    ADMIN_PASSWORD_HASH = generate_password_hash(DEFAULT_PASSWORD)
    config['ADMIN_PASSWORD_HASH'] = ADMIN_PASSWORD_HASH
    with open(CONFIG_PATH, 'w', encoding='utf-8') as _f:
        json.dump(config, _f, indent=2, ensure_ascii=False)
    print(f"[登录] 已初始化默认账号 {ADMIN_USER} / {DEFAULT_PASSWORD}，请尽快修改密码")

SESSION_SECRET = config.get('SESSION_SECRET')
if not SESSION_SECRET:
    SESSION_SECRET = secrets.token_hex(32)
    config['SESSION_SECRET'] = SESSION_SECRET
    with open(CONFIG_PATH, 'w', encoding='utf-8') as _f:
        json.dump(config, _f, indent=2, ensure_ascii=False)

app.secret_key = SESSION_SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)

# 终端设备用的接口：不做浏览器登录校验（终端没有浏览器）
DEVICE_ENDPOINTS = {
    'api_register', 'api_store', 'api_take', 'api_get_lockers',
    'api_face_recognize', 'api_heartbeat', 'api_command_result',
    'get_image',   # 终端取物时要下载物品照片
}


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if session.get('user'):
            return view(*args, **kwargs)
        if request.path.startswith('/api/'):
            return jsonify({'error': '未登录或登录已过期'}), 401
        return redirect(url_for('login', next=request.path))
    return wrapped


@app.before_request
def _require_login():
    endpoint = request.endpoint
    if endpoint in (None, 'login', 'logout', 'static'):
        return None
    if endpoint in DEVICE_ENDPOINTS:
        return None
    if session.get('user'):
        return None
    if request.path.startswith('/api/'):
        return jsonify({'error': '未登录或登录已过期'}), 401
    return redirect(url_for('login', next=request.path))

FACE_DB_PATH = config.get('FACE_DB_PATH', 'face_db_v4.json')
if not os.path.isabs(FACE_DB_PATH):
    FACE_DB_PATH = os.path.join(BASE_DIR, FACE_DB_PATH)
MAX_FACE_IMAGE_BYTES = int(config.get('MAX_FACE_IMAGE_BYTES', 8388608))

_face_recognition_service = None
_face_recognition_lock = threading.Lock()


def get_face_recognition_service():
    """Create the model on the first request so other server APIs remain available."""
    global _face_recognition_service
    if _face_recognition_service is None:
        with _face_recognition_lock:
            if _face_recognition_service is None:
                from face_recognize import FaceRecognitionService

                _face_recognition_service = FaceRecognitionService(
                    FACE_DB_PATH,
                    similarity_threshold=config.get('FACE_SIMILARITY_THRESHOLD', 0.35),
                    det_thresh=config.get('FACE_DET_THRESH', 0.2),
                )
    return _face_recognition_service


# ---------- 数据库初始化（若没有则创建） ----------
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS item_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_time TEXT NOT NULL,
            terminal_id TEXT NOT NULL,
            photo_name TEXT NOT NULL,
            locker_id INTEGER NOT NULL,
            take_time TEXT,
            taker_name TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS terminals (
            terminal_id TEXT UNIQUE NOT NULL,   -- 终端唯一标识（如设备序列号）
            location TEXT NOT NULL,             -- 终端位置描述
            created_at TEXT NOT NULL
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS terminal_status (
            terminal_id TEXT PRIMARY KEY,
            location TEXT,
            last_seen TEXT,
            ip TEXT,
            lockers TEXT,
            locker_states TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS locker_commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            terminal_id TEXT NOT NULL,
            locker_id INTEGER NOT NULL,
            action TEXT NOT NULL DEFAULT 'open',
            status TEXT NOT NULL DEFAULT 'pending',   -- pending / sent / done / failed
            result TEXT,
            created_at TEXT NOT NULL,
            sent_at TEXT,
            finished_at TEXT
        )
    ''')
    # 老库补列：存物人（SQLite 没有 ADD COLUMN IF NOT EXISTS，先查再加）
    try:
        c.execute("PRAGMA table_info(item_records)")
        columns = {row[1] for row in c.fetchall()}
        if 'store_name' not in columns:
            c.execute("ALTER TABLE item_records ADD COLUMN store_name TEXT")
            print("数据库迁移：item_records 增加 store_name 列")
    except Exception as exc:
        print("数据库迁移失败（忽略）：", exc)

    # 老库补列：终端上报的柜门列表与开关状态
    try:
        c.execute("PRAGMA table_info(terminal_status)")
        columns = {row[1] for row in c.fetchall()}
        for column in ('lockers', 'locker_states'):
            if column not in columns:
                c.execute("ALTER TABLE terminal_status ADD COLUMN %s TEXT" % column)
                print("数据库迁移：terminal_status 增加 %s 列" % column)
    except Exception as exc:
        print("数据库迁移失败（忽略）：", exc)

    conn.commit()
    conn.close()

init_db()

# ---------- 清理功能 ----------
def cleanup_old_records():
    """删除已取且超过清理天数的记录及照片"""
    days = config.get('CLEANUP_DAYS')
    threshold = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
    print(f"执行清理：删除取物时间早于 {threshold} 的记录")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    # 1. 获取待删除记录的 photo_name
    c.execute("SELECT photo_name FROM item_records WHERE take_time IS NOT NULL AND take_time < ?", (threshold,))
    photos = [row[0] for row in c.fetchall()]

    # 2. 删除记录
    c.execute("DELETE FROM item_records WHERE take_time IS NOT NULL AND take_time < ?", (threshold,))
    deleted_count = c.rowcount
    conn.commit()
    conn.close()

    # 3. 删除对应的照片文件
    for photo_name in photos:
        if photo_name:
            photo_path = os.path.join(IMAGES_DIR, photo_name)
            try:
                if os.path.exists(photo_path):
                    os.remove(photo_path)
            except Exception as e:
                print(f"删除照片失败 {photo_path}: {e}")

    print(f"清理完成，删除了 {deleted_count} 条记录和 {len(photos)} 张照片")

def cleanup_loop():
    """循环执行清理（每日一次）"""
    while True:
        cleanup_old_records()
        # 等待 24 小时
        time.sleep(24 * 3600)

def start_cleanup_thread():
    """启动清理后台线程"""
    thread = threading.Thread(target=cleanup_loop, daemon=True)
    thread.start()
    print("清理任务已启动（每天执行一次）")

# ---------- 网页路由（保持不变） ----------
@app.route('/')
def index():
    return send_file(os.path.join(BASE_DIR, WEBUI_FILE))

@app.route('/get_data')
def get_data():
    """供网页前端获取所有记录（含已取），并附带终端位置"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT r.id, r.store_time, r.terminal_id, r.photo_name, r.locker_id,
               r.take_time, r.taker_name, r.store_name,
               t.location AS terminal_location
        FROM item_records AS r
        LEFT JOIN terminals AS t ON r.terminal_id = t.terminal_id
        ORDER BY r.id DESC
    ''')
    columns = [desc[0] for desc in cursor.description]
    rows = cursor.fetchall()
    conn.close()
    data = [dict(zip(columns, row)) for row in rows]
    return jsonify(data)

@app.route('/images/<filename>')
def get_image(filename):
    """供网页和客户端下载照片"""
    return send_from_directory(IMAGES_DIR, filename)

# ---------- 新增：客户端 API 接口 ----------
@app.route('/api/lockers', methods=['GET'])
def api_get_lockers():
    terminal_id = request.args.get('terminal_id')
    if not terminal_id:
        return jsonify({'error': '缺少 terminal_id'}), 400

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    # 查询每个柜子当前是否有未取记录
    cursor.execute('''
        SELECT locker_id, terminal_id, photo_name, store_time, id, store_name
        FROM item_records
        WHERE take_time IS NULL AND terminal_id=?
        ORDER BY id DESC
    ''', (terminal_id,))
    rows = cursor.fetchall()
    conn.close()

    # 该终端上报的柜门列表（未上报则退回 1..8）与柜门开关状态
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT lockers, locker_states FROM terminal_status WHERE terminal_id = ?",
              (terminal_id,))
    status_row = c.fetchone()
    conn.close()

    try:
        locker_ids = json.loads(status_row[0]) if status_row and status_row[0] else None
    except Exception:
        locker_ids = None
    if not isinstance(locker_ids, list) or not locker_ids:
        locker_ids = list(range(1, 13))
    try:
        states = json.loads(status_row[1]) if status_row and status_row[1] else {}
    except Exception:
        states = {}
    if not isinstance(states, dict):
        states = {}

    # 构建返回数据：status 0=空闲 1=已用；同一个柜子有多条记录时取最新一条
    lockers = {int(i): {'status': 0, 'terminal_id': None, 'photo_name': None,
                        'store_time': None, 'record_id': None, 'store_name': None,
                        'door': states.get(str(i), 'unknown')}
               for i in locker_ids}
    for locker_id, row_terminal, photo_name, store_time, record_id, store_name in rows:
        slot = lockers.get(locker_id)
        if slot is None or slot['status'] == 1:
            continue
        slot['status'] = 1
        slot['terminal_id'] = row_terminal
        slot['photo_name'] = photo_name
        slot['store_time'] = store_time
        slot['record_id'] = record_id
        slot['store_name'] = store_name
    return jsonify(lockers)

@app.route('/api/store', methods=['POST'])
def api_store():
    """存物：接收照片和数据，保存到服务端，图片文件名=记录ID"""
    terminal_id = request.form.get('terminal_id')
    locker_id = request.form.get('locker_id')
    store_name = (request.form.get('store_name') or '').strip() or None
    photo = request.files.get('photo')

    if not all([terminal_id, locker_id, photo]):
        return jsonify({'error': '缺少必要参数'}), 400

    # 1. 先保存照片到一个临时文件名（避免重复）
    temp_photo_name = f"temp_{locker_id}_{datetime.now().strftime('%Y%m%d%H%M%S')}.jpg"
    temp_photo_path = os.path.join(IMAGES_DIR, temp_photo_name)
    photo.save(temp_photo_path)

    # 2. 插入数据库记录，photo_name 先用临时文件名占位
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT INTO item_records (store_time, terminal_id, photo_name, locker_id, store_name)"
        " VALUES (datetime('now', 'localtime'), ?, ?, ?, ?)",
        (terminal_id, temp_photo_name, locker_id, store_name)
    )
    record_id = c.lastrowid  # 获取自增ID
    conn.commit()
    conn.close()

    # 3. 用记录ID重命名照片文件
    final_photo_name = f"{record_id}.jpg"
    final_photo_path = os.path.join(IMAGES_DIR, final_photo_name)
    os.rename(temp_photo_path, final_photo_path)

    # 4. 更新数据库中的 photo_name 为最终文件名
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "UPDATE item_records SET photo_name = ? WHERE id = ?",
        (final_photo_name, record_id)
    )
    conn.commit()
    conn.close()

    return jsonify({'message': '存放成功', 'photo_name': final_photo_name,
                    'id': record_id, 'store_name': store_name}), 200

@app.route('/api/take', methods=['POST'])
def api_take():
    """取物：更新记录，标记已取"""
    data = request.get_json()
    terminal_id = data.get('terminal_id')
    locker_id = data.get('locker_id')
    taker_name = data.get('taker_name')

    if not all([terminal_id, locker_id, taker_name]):
        return jsonify({'error': '缺少必要参数'}), 400

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # 更新该柜子最近一条未取记录（假设同一柜子不会同时有两个未取物品）
    c.execute(
        "UPDATE item_records SET take_time = datetime('now', 'localtime'), taker_name = ? WHERE locker_id = ? AND take_time IS NULL AND terminal_id = ?",
        (taker_name, locker_id, terminal_id)
    )
    affected = c.rowcount
    conn.commit()
    conn.close()

    if affected == 0:
        return jsonify({'error': '该柜子没有可取的物品'}), 404
    return jsonify({'message': '取物成功'}), 200

@app.route('/api/register', methods=['POST'])
def api_register():
    """终端信息更新"""
    data = request.get_json()
    terminal_id = data.get('terminal_id')
    location = data.get('location')

    if not terminal_id:
        return jsonify({'error': '缺少 terminal_id'}), 400

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute('''
        INSERT INTO terminals (terminal_id, location, created_at) VALUES (?, ?, datetime('now', 'localtime'))
        ON CONFLICT(terminal_id) DO UPDATE SET location = excluded.location
    ''', (terminal_id, location))
    conn.commit()
    conn.close()

    return jsonify({
        'message': '终端同步成功',
        'terminal_id': terminal_id,
        'location': location
    }), 200


@app.route('/api/face-recognize', methods=['POST'])
def api_face_recognize():
    """Recognize a camera frame using the server's private face database."""
    image = request.files.get('image')
    if image is None or not image.filename:
        return jsonify({'error': '缺少图片参数 image'}), 400

    image_bytes = image.stream.read(MAX_FACE_IMAGE_BYTES + 1)
    if len(image_bytes) > MAX_FACE_IMAGE_BYTES:
        return jsonify({'error': '图片过大'}), 413

    try:
        service = get_face_recognition_service()
    except FileNotFoundError:
        return jsonify({'error': '服务器人脸库未配置'}), 503
    except Exception:
        app.logger.exception('无法初始化人脸识别服务')
        return jsonify({'error': '服务器人脸识别服务未就绪'}), 503

    try:
        detail = service.recognize_detail(image_bytes)
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    except Exception:
        app.logger.exception('处理人脸图片失败')
        return jsonify({'error': '服务器处理人脸图片失败'}), 500

    return jsonify(dict(detail, recognized=detail.get('name') is not None)), 200

# ---------- 登录 ----------
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET':
        if session.get('user'):
            return redirect(url_for('index'))
        return send_file(os.path.join(BASE_DIR, 'login.html'))

    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    if username == ADMIN_USER and check_password_hash(ADMIN_PASSWORD_HASH, password):
        session.permanent = True
        session['user'] = username
        return jsonify({'ok': True, 'user': username}), 200
    time.sleep(0.4)      # 轻微延时，降低暴力尝试速度
    return jsonify({'error': '用户名或密码错误'}), 401


@app.route('/logout', methods=['GET', 'POST'])
def logout():
    session.clear()
    if request.path.startswith('/api/') or request.is_json:
        return jsonify({'ok': True}), 200
    return redirect(url_for('login'))


@app.route('/api/me', methods=['GET'])
def api_me():
    return jsonify({
        'user': session.get('user'),
        'default_password': check_password_hash(ADMIN_PASSWORD_HASH, DEFAULT_PASSWORD),
    }), 200


# ---------- 终端在线状态 / 远程开柜 ----------
ONLINE_WINDOW_SEC = 45      # 心跳间隔 10 秒，45 秒没心跳即视为离线


def _terminal_is_online(last_seen):
    if not last_seen:
        return False, None
    try:
        age = time.time() - time.mktime(time.strptime(last_seen, '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return False, None
    return age <= ONLINE_WINDOW_SEC, int(age)


@app.route('/api/heartbeat', methods=['POST'])
def api_heartbeat():
    """终端心跳：刷新在线时间，并取回待执行的开柜指令。"""
    data = request.get_json(silent=True) or {}
    terminal_id = data.get('terminal_id')
    if not terminal_id:
        return jsonify({'error': '缺少 terminal_id'}), 400

    location = data.get('location')
    lockers = data.get('lockers')
    locker_states = data.get('locker_states')
    lockers_json = json.dumps(lockers, ensure_ascii=False) if isinstance(lockers, list) else None
    states_json = json.dumps(locker_states, ensure_ascii=False) if isinstance(locker_states, dict) else None

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT INTO terminal_status (terminal_id, location, last_seen, ip, lockers, locker_states)
        VALUES (?, ?, datetime('now', 'localtime'), ?, ?, ?)
        ON CONFLICT(terminal_id) DO UPDATE SET
            location = COALESCE(excluded.location, terminal_status.location),
            last_seen = excluded.last_seen,
            ip = excluded.ip,
            lockers = COALESCE(excluded.lockers, terminal_status.lockers),
            locker_states = COALESCE(excluded.locker_states, terminal_status.locker_states)
    """, (terminal_id, location, request.remote_addr, lockers_json, states_json))

    c.execute("SELECT id, locker_id, action FROM locker_commands "
              "WHERE terminal_id = ? AND status = 'pending' ORDER BY id", (terminal_id,))
    rows = c.fetchall()
    if rows:
        c.executemany("UPDATE locker_commands SET status = 'sent', sent_at = datetime('now', 'localtime') "
                      "WHERE id = ?", [(row[0],) for row in rows])
    conn.commit()
    conn.close()

    return jsonify({
        'ok': True,
        'online_window': ONLINE_WINDOW_SEC,
        'commands': [{'id': row[0], 'action': row[2], 'locker_id': row[1]} for row in rows],
    }), 200


@app.route('/api/command-result', methods=['POST'])
def api_command_result():
    """终端回报指令执行结果。"""
    data = request.get_json(silent=True) or {}
    command_id = data.get('id')
    if not command_id:
        return jsonify({'error': '缺少 id'}), 400

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE locker_commands SET status = ?, result = ?, finished_at = datetime('now', 'localtime') "
              "WHERE id = ?",
              ('done' if data.get('ok') else 'failed',
               str(data.get('message') or '')[:200], command_id))
    conn.commit()
    conn.close()
    return jsonify({'ok': True}), 200


@app.route('/api/terminals', methods=['GET'])
def api_terminals():
    """所有终端的状态：在线与否、每个柜子是否有物品、最近指令。"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute("SELECT terminal_id, location, last_seen, ip, lockers, locker_states "
              "FROM terminal_status")
    status_rows = c.fetchall()

    c.execute("SELECT terminal_id, location, created_at FROM terminals")
    known = {row[0]: {'location': row[1], 'created_at': row[2]} for row in c.fetchall()}

    c.execute("SELECT terminal_id, locker_id, photo_name, store_time FROM item_records WHERE take_time IS NULL")
    occupied = {}
    for terminal_id, locker_id, photo_name, store_time in c.fetchall():
        occupied.setdefault(terminal_id, {})[int(locker_id)] = {
            'photo_name': photo_name, 'store_time': store_time,
        }

    c.execute("SELECT id, terminal_id, locker_id, status, result, created_at FROM locker_commands "
              "ORDER BY id DESC LIMIT 20")
    commands = [{
        'id': row[0], 'terminal_id': row[1], 'locker_id': row[2],
        'status': row[3], 'result': row[4], 'created_at': row[5],
    } for row in c.fetchall()]
    conn.close()

    terminals = []
    seen = set()
    for terminal_id, location, last_seen, ip, lockers_json, states_json in status_rows:
        seen.add(terminal_id)
        online, age = _terminal_is_online(last_seen)

        try:
            locker_list = json.loads(lockers_json) if lockers_json else None
        except Exception:
            locker_list = None
        try:
            state_map = json.loads(states_json) if states_json else {}
        except Exception:
            state_map = {}
        if not isinstance(locker_list, list) or not locker_list:
            locker_list = list(range(1, 13))
        if not isinstance(state_map, dict):
            state_map = {}

        lockers = {}
        for locker_id in locker_list:
            item = occupied.get(terminal_id, {}).get(int(locker_id))
            lockers[str(locker_id)] = {
                'occupied': bool(item),
                'photo_name': (item or {}).get('photo_name'),
                'store_time': (item or {}).get('store_time'),
                'door': state_map.get(str(locker_id), 'unknown'),
            }

        terminals.append({
            'terminal_id': terminal_id,
            'location': location or known.get(terminal_id, {}).get('location'),
            'online': online,
            'last_seen': last_seen,
            'seen_seconds_ago': age,
            'ip': ip,
            'lockers': lockers,
        })

    # 注册过但从未心跳的终端也列出来（离线）
    for terminal_id, info in known.items():
        if terminal_id in seen:
            continue
        terminals.append({
            'terminal_id': terminal_id,
            'location': info.get('location'),
            'online': False,
            'last_seen': None,
            'seen_seconds_ago': None,
            'ip': None,
            'lockers': {str(i): occupied.get(terminal_id, {}).get(i) for i in range(1, 13)},
        })

    terminals.sort(key=lambda item: (not item['online'], str(item['terminal_id'])))
    return jsonify({'terminals': terminals, 'commands': commands, 'online_window': ONLINE_WINDOW_SEC}), 200


@app.route('/api/open-locker', methods=['POST'])
def api_open_locker():
    """网页端下发开柜指令，终端下次心跳时取走执行。"""
    data = request.get_json(silent=True) or {}
    terminal_id = data.get('terminal_id')
    try:
        locker_id = int(data.get('locker_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'locker_id 无效'}), 400
    if not terminal_id or not 1 <= locker_id <= 8:
        return jsonify({'error': '参数不完整（terminal_id / locker_id 1-8）'}), 400

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT last_seen FROM terminal_status WHERE terminal_id = ?", (terminal_id,))
    row = c.fetchone()
    online, _age = _terminal_is_online(row[0] if row else None)

    c.execute("INSERT INTO locker_commands (terminal_id, locker_id, action, status, created_at) "
              "VALUES (?, ?, 'open', 'pending', datetime('now', 'localtime'))",
              (terminal_id, locker_id))
    command_id = c.lastrowid
    conn.commit()
    conn.close()

    return jsonify({'ok': True, 'id': command_id, 'online': online,
                    'message': '指令已排队，终端在线将立即执行' if online else '终端当前离线，上线后会自动执行'}), 200


# ---------- 人脸库注册 ----------
@app.route('/api/face-register', methods=['POST'])
def api_face_register():
    """注册人脸：支持一次上传多张（自动拍照采集的连续帧），提取多组特征。"""
    name = request.form.get('name')
    files = request.files.getlist('images')
    if not files:
        single = request.files.get('image')
        if single is not None:
            files = [single]
    files = [f for f in files if f is not None and f.filename]

    if not name or not files:
        return jsonify({'error': '缺少姓名或照片'}), 400

    payloads = []
    total = 0
    for item in files[:10]:
        data = item.stream.read(MAX_FACE_IMAGE_BYTES + 1)
        if len(data) > MAX_FACE_IMAGE_BYTES:
            return jsonify({'error': '单张图片过大'}), 413
        total += len(data)
        if total > MAX_FACE_IMAGE_BYTES * 3:
            break
        payloads.append(data)

    try:
        service = get_face_recognition_service()
    except Exception:
        app.logger.exception('人脸服务初始化失败')
        return jsonify({'error': '服务器人脸识别服务未就绪'}), 503

    try:
        record = service.register(name, payloads)
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    except Exception:
        app.logger.exception('注册人脸失败')
        return jsonify({'error': '注册失败'}), 500

    return jsonify(dict(record, message='注册成功')), 200


@app.route('/api/faces', methods=['GET'])
def api_faces():
    try:
        service = get_face_recognition_service()
    except Exception:
        app.logger.exception('人脸服务初始化失败')
        return jsonify({'error': '服务器人脸识别服务未就绪'}), 503
    return jsonify(service.list_faces()), 200


@app.route('/api/faces/<face_id>', methods=['DELETE'])
def api_face_delete(face_id):
    try:
        service = get_face_recognition_service()
    except Exception:
        app.logger.exception('人脸服务初始化失败')
        return jsonify({'error': '服务器人脸识别服务未就绪'}), 503
    if not service.delete(face_id):
        return jsonify({'error': '未找到该记录'}), 404
    return jsonify({'ok': True}), 200


# ---------- HTTPS 证书 ----------
def resolve_config_path(value, default):
    """Resolve a config path against BASE_DIR; absolute paths are kept as-is."""
    path = value or default
    if not os.path.isabs(path):
        path = os.path.join(BASE_DIR, path)
    return os.path.normpath(path)


def build_ssl_context():
    """Load and validate the certificate/key pair configured in config.json."""
    cert_file = resolve_config_path(config.get('SSL_CERT_FILE'), 'cert.pem')
    key_file = resolve_config_path(config.get('SSL_KEY_FILE'), 'key.pem')

    for label, path in (('证书', cert_file), ('私钥', key_file)):
        if not os.path.isfile(path):
            raise FileNotFoundError(
                f"HTTPS {label}文件不存在：{path}\n"
                f"请检查 config.json 中的 SSL_CERT_FILE / SSL_KEY_FILE"
            )

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert_file, key_file)
    except (ssl.SSLError, OSError) as error:
        raise RuntimeError(
            f"HTTPS 证书或私钥无法加载（{cert_file} / {key_file}）：{error}"
        ) from error
    return context, cert_file, key_file


def main():
    """Start the HTTPS server using the certificate pair from config.json."""
    host = config.get('SERVER_HOST', '0.0.0.0')
    port = int(config.get('SERVER_PORT', 5000))
    debug = bool(config.get('DEBUG', False))

    ssl_context, cert_file, key_file = build_ssl_context()
    print(f"使用证书：{cert_file}")
    print(f"使用私钥：{key_file}")
    print(f"监听地址：https://{host}:{port}")

    start_cleanup_thread()

    # 用 cheroot：每个连接独立线程、TLS 握手也在线程内完成，
    # 空闲/预连接不会被卡住整个服务（Werkzeug 的 TLS 实现会被 Safari 的预连接卡死）
    try:
        from cheroot.ssl.builtin import BuiltinSSLAdapter
        from cheroot.wsgi import Server as CherootServer
    except ImportError:
        print("[警告] 未安装 cheroot，回退 Flask 开发服务器（TLS 下空闲连接可能阻塞）")
        app.run(host=host, port=port, ssl_context=ssl_context, debug=debug)
        return

    server = CherootServer((host, port), app, numthreads=24)
    server.ssl_adapter = BuiltinSSLAdapter(cert_file, key_file)
    server.timeout = 15          # 空闲连接 15 秒自动断开（浏览器预连接会被回收）
    print("使用 cheroot 启动：24 线程，空闲连接 15s 超时")
    try:
        server.start()
    except KeyboardInterrupt:
        print("收到中断，正在停止…")
    finally:
        server.stop()
        print("服务已停止")


# ---------- 启动服务 ----------
if __name__ == '__main__':
    try:
        main()
    except (FileNotFoundError, RuntimeError) as error:
        print(f"[启动失败] {error}")
        raise SystemExit(1)
