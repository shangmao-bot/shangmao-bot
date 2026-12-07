#!/usr/bin/env bash
# 啄客AI 零依赖本机环境前置体检脚本（macOS / Linux）
# 只读检测，绝不自动安装软件、不修改用户全局配置、不输出主机名/用户名/环境变量明文。
set -euo pipefail

have_cmd() { command -v "$1" >/dev/null 2>&1 && printf "true" || printf "false"; }

port_in_use() {
  local port="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); rc=s.connect_ex(('127.0.0.1',int(sys.argv[1]))); s.close(); sys.exit(0 if rc==0 else 1)" "$port" 2>/dev/null
    return $?
  elif command -v lsof >/dev/null 2>&1; then
    lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
    return $?
  fi
  return 1
}

find_free_port() {
  local p="$1"
  local max_tries=20
  local i=0
  while [ "$i" -lt "$max_tries" ]; do
    if ! port_in_use "$p"; then
      printf "%s" "$p"
      return 0
    fi
    p=$((p + 1))
    i=$((i + 1))
  done
  printf "%s" "$1"
}

probe_url() {
  local url="$1"
  if command -v curl >/dev/null 2>&1; then
    if curl -fsSI --connect-timeout 4 --max-time 6 "$url" >/dev/null 2>&1; then
      printf "true"
      return 0
    fi
  fi
  printf "false"
}

OS_NAME="$(uname -s 2>/dev/null || echo unknown)"
ARCH_NAME="$(uname -m 2>/dev/null || echo unknown)"

HAS_GIT="$(have_cmd git)"
HAS_PYTHON="$(have_cmd python3)"
HAS_UV="$(have_cmd uv)"
HAS_DOCKER="$(have_cmd docker)"
HAS_PG_DUMP="$(have_cmd pg_dump)"
HAS_PSQL="$(have_cmd psql)"
HAS_NODE="$(have_cmd node)"
HAS_GH="$(have_cmd gh)"
HAS_CLOUDFLARED="$(have_cmd cloudflared)"

DOCKER_RUNNING="false"
if [ "$HAS_DOCKER" = "true" ]; then
  if docker info >/dev/null 2>&1; then
    DOCKER_RUNNING="true"
  fi
fi

PYTHON_VERSION=""
PYTHON_OK="false"
if [ "$HAS_PYTHON" = "true" ]; then
  PYTHON_VERSION="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo "")"
  if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PYTHON_OK="true"
  fi
fi

PG_5433_BUSY="false"
if port_in_use 5433; then PG_5433_BUSY="true"; fi
WEB_8000_BUSY="false"
if port_in_use 8000; then WEB_8000_BUSY="true"; fi
SUGGEST_PG_PORT="$(find_free_port 5433)"
SUGGEST_WEB_PORT="$(find_free_port 8000)"

HAS_PYTHONPATH="false"
if [ -n "${PYTHONPATH:-}" ] || [ -n "${PYTHONHOME:-}" ]; then
  HAS_PYTHONPATH="true"
fi

NET_GITHUB="$(probe_url "https://github.com")"
NET_PYPI="$(probe_url "https://pypi.org/simple/")"
NET_TUNA="$(probe_url "https://pypi.tuna.tsinghua.edu.cn/simple/")"
PG_MAVEN_ARTIFACT="embedded-postgres-binaries-linux-amd64"
case "${OS_NAME}:${ARCH_NAME}" in
  Darwin:arm64|Darwin:aarch64)
    PG_MAVEN_ARTIFACT="embedded-postgres-binaries-darwin-arm64v8"
    ;;
  Darwin:x86_64|Darwin:amd64)
    PG_MAVEN_ARTIFACT="embedded-postgres-binaries-darwin-amd64"
    ;;
  Linux:aarch64|Linux:arm64)
    PG_MAVEN_ARTIFACT="embedded-postgres-binaries-linux-arm64v8"
    ;;
  Linux:x86_64|Linux:amd64)
    PG_MAVEN_ARTIFACT="embedded-postgres-binaries-linux-amd64"
    ;;
esac
# 阿里云 Maven 根目录 /repository/public/ 禁用目录浏览固定返回 404，必须探测具体元数据文件
NET_ALIYUN_MAVEN="$(probe_url "https://maven.aliyun.com/repository/public/io/zonky/test/postgres/${PG_MAVEN_ARTIFACT}/maven-metadata.xml")"

DISK_FREE_GB="-1"
if command -v df >/dev/null 2>&1; then
  DISK_KB="$(df -Pk . 2>/dev/null | awk 'NR==2 {print $4}' || echo "")"
  if [ -n "$DISK_KB" ]; then
    DISK_FREE_GB="$((DISK_KB / 1024 / 1024))"
  fi
fi

RECOMMEND_MIRROR="false"
if [ "$NET_PYPI" = "false" ] && [ "$NET_TUNA" = "true" ]; then
  RECOMMEND_MIRROR="true"
fi

cat <<JSON
{
  "schema_version": "1.1",
  "read_only_preflight": true,
  "os": "${OS_NAME}",
  "arch": "${ARCH_NAME}",
  "disk_free_gb": ${DISK_FREE_GB},
  "database_modes": {
    "recommended": "embedded_pg16",
    "docker_required": false,
    "admin_uac_required": false
  },
  "tools": {
    "git": ${HAS_GIT},
    "python3": ${HAS_PYTHON},
    "python_version": "${PYTHON_VERSION}",
    "python_ge_311": ${PYTHON_OK},
    "uv": ${HAS_UV},
    "docker": ${HAS_DOCKER},
    "docker_daemon_running": ${DOCKER_RUNNING},
    "pg_dump": ${HAS_PG_DUMP},
    "psql": ${HAS_PSQL},
    "node": ${HAS_NODE},
    "gh": ${HAS_GH},
    "cloudflared": ${HAS_CLOUDFLARED}
  },
  "ports": {
    "default_pg_5433_occupied": ${PG_5433_BUSY},
    "default_web_8000_occupied": ${WEB_8000_BUSY},
    "suggested_pg_port": ${SUGGEST_PG_PORT},
    "suggested_web_port": ${SUGGEST_WEB_PORT}
  },
  "env_hygiene": {
    "pythonpath_or_pythonhome_set": ${HAS_PYTHONPATH},
    "advice": "若为 true，请在每次执行 uv sync / uv run 命令前运行 unset PYTHONPATH PYTHONHOME __PYVENV_LAUNCHER__"
  },
  "network": {
    "github_reachable": ${NET_GITHUB},
    "pypi_reachable": ${NET_PYPI},
    "tsinghua_pypi_reachable": ${NET_TUNA},
    "aliyun_maven_reachable": ${NET_ALIYUN_MAVEN},
    "recommend_cn_pypi_mirror": ${RECOMMEND_MIRROR},
    "cn_pypi_env": "UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple"
  },
  "install_hints": {
    "macos_missing_core": "经老板确认后可执行：brew install uv（已内置免 Docker PostgreSQL 16，无需安装 Docker Desktop；如需 git 可再装 git）",
    "next_steps": [
      "1. 确认已安装 uv（无需安装、也无需启动 Docker Desktop）",
      "2. 执行 uv sync（国内慢时临时加 UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple）",
      "3. 执行 uv run smb setup-security --pg-port ${SUGGEST_PG_PORT} --skip-db-alter",
      "4. 执行 uv run smb db start --pg-port ${SUGGEST_PG_PORT}（首次自动从阿里云下载并校验便携 PG16）",
      "5. 执行 uv run smb setup-security --pg-port ${SUGGEST_PG_PORT} && uv run smb db upgrade && uv run smb init && uv run smb doctor"
    ]
  }
}
JSON
