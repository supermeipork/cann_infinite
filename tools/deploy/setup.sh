#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m pip install -r requirements.txt
python3 -m playwright install chromium 2>/dev/null || echo "playwright 浏览器安装失败，capture 需手动处理"
[ -f config.yaml ] || cp config.example.yaml config.yaml
chmod +x container/bootstrap.sh
echo "依赖就绪。下一步：python3 -m labctl.cli capture --url https://gitcode.com/user/meipork/notebook/lab"
