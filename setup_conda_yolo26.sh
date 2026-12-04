#!/usr/bin/env bash
# setup_conda_yolo26.sh —— 安装 Miniconda(aarch64) 并创建 yolo26 环境，装入本项目依赖
# 用法: bash setup_conda_yolo26.sh
set -euo pipefail

CONDA_DIR="$HOME/miniconda3"
MIRROR="https://mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda/Miniconda3-latest-Linux-aarch64.sh"
ENV_NAME="yolo26"
PROJ_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== [1/5] 检查/安装 Miniconda ==="
if [ -x "$CONDA_DIR/bin/conda" ]; then
    echo "Miniconda 已存在: $CONDA_DIR"
else
    cd /tmp
    echo "下载 Miniconda (aarch64, 清华镜像)..."
    wget -q "$MIRROR" -O miniconda.sh
    bash miniconda.sh -b -p "$CONDA_DIR"
    rm -f miniconda.sh
fi
CONDA="$CONDA_DIR/bin/conda"
echo "conda 版本: $("$CONDA" --version)"

echo "=== [2/5] 配置 conda / pip 国内镜像 ==="
"$CONDA" config --system channels --add defaults >/dev/null 2>&1 || true
mkdir -p "$HOME/.pip"
cat > "$HOME/.pip/pip.conf" <<'EOF'
[global]
index-url = https://pypi.tuna.tsinghua.edu.cn/simple
trusted-host = pypi.tuna.tsinghua.edu.cn
EOF

echo "=== [3/5] 初始化 conda 到 ~/.bashrc ==="
if ! grep -q "conda initialize" "$HOME/.bashrc" 2>/dev/null; then
    "$CONDA" init bash
else
    echo "~/.bashrc 已包含 conda 初始化，跳过"
fi

echo "=== [4/5] 创建 conda 环境: $ENV_NAME (python 3.10) ==="
"$CONDA" tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main >/dev/null 2>&1 || true
"$CONDA" tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r >/dev/null 2>&1 || true
if ! "$CONDA" env list | grep -qE "^${ENV_NAME} "; then
    "$CONDA" create -n "$ENV_NAME" python=3.10 -y \
        --override-channels -c https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main
else
    echo "环境 $ENV_NAME 已存在，跳过创建"
fi
PYENV="$CONDA_DIR/envs/$ENV_NAME/bin/python"

echo "=== [5/5] 安装项目依赖 ($PROJ_DIR/requirements.txt) ==="
"$PYENV" -m pip install -r "$PROJ_DIR/requirements.txt"

echo
echo "=== 完成，验证 ==="
"$PYENV" -c "
import flask, paramiko, yaml, sys
print('python :', sys.version.split()[0])
print('flask  :', flask.__version__)
print('paramiko:', paramiko.__version__)
print('pyyaml :', yaml.__version__)
"
echo
echo "使用方法:"
echo "  conda activate $ENV_NAME"
echo "  cd \"$PROJ_DIR\""
echo "  python deploy_ai.py <包名> --dry-run"
