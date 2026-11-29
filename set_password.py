# -*- coding: utf-8 -*-
"""修改后台登录密码。

用法（在服务端目录下执行）：
    python set_password.py 新密码
    python set_password.py --show      # 查看当前是否仍为默认密码
"""
import json
import os
import sys

from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DEFAULT_PASSWORD = "lostfound2026"


def main():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)

    current = config.get("ADMIN_PASSWORD_HASH", "")

    if not sys.argv[1:] or sys.argv[1] in ("--show", "-s"):
        user = config.get("ADMIN_USER", "admin")
        using_default = bool(current) and check_password_hash(current, DEFAULT_PASSWORD)
        print("当前账号:", user)
        print("是否仍为默认密码:", "是（请尽快修改）" if using_default else "否")
        print("修改密码: python set_password.py 新密码")
        return 0

    password = sys.argv[1]
    if len(password) < 6:
        print("密码太短，至少 6 位")
        return 2

    config["ADMIN_PASSWORD_HASH"] = generate_password_hash(password)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    print("密码已更新，重启服务端后生效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
