#!/bin/bash
set -e

# 加密货币新闻分析工具 Docker 入口点脚本

# 颜色输出
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# 日志函数
log_info() {
    echo -e "${GREEN}[INFO]${NC} $(date '+%Y-%m-%d %H:%M:%S') - $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $(date '+%Y-%m-%d %H:%M:%S') - $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $(date '+%Y-%m-%d %H:%M:%S') - $1"
}

log_debug() {
    if [[ "${DEBUG:-false}" == "true" ]]; then
        echo -e "${BLUE}[DEBUG]${NC} $(date '+%Y-%m-%d %H:%M:%S') - $1"
    fi
}

run_postgres_migrations() {
    local migration_dir="/app/migrations/postgresql"

    if [[ -z "${DATABASE_URL:-}" ]]; then
        log_error "DATABASE_URL 未设置，无法执行 PostgreSQL 迁移"
        return 1
    fi

    if [[ ! -d "$migration_dir" ]]; then
        log_error "迁移目录不存在: $migration_dir"
        return 1
    fi

    log_info "执行 PostgreSQL schema 迁移: $migration_dir/*.sql"

    python - <<'PY'
from pathlib import Path
import os

import psycopg

migration_dir = Path("/app/migrations/postgresql")
migration_files = sorted(migration_dir.glob("[0-9][0-9][0-9]_*.sql"))
if not migration_files:
    raise RuntimeError(f"No PostgreSQL migrations found in {migration_dir}")

with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    with conn.cursor() as cur:
        for migration_file in migration_files:
            sql = migration_file.read_text(encoding="utf-8")
            cur.execute(sql)
            print(f"Applied PostgreSQL migration: {migration_file}")
PY

    log_info "PostgreSQL schema 迁移执行完成"
}

# 信号处理函数
cleanup() {
    local exit_code=$?
    log_info "接收到停止信号，正在清理资源..."
    
    if [[ -n "$MAIN_PID" ]]; then
        # 发送SIGTERM信号给主进程
        log_info "向主进程 $MAIN_PID 发送SIGTERM信号"
        kill -TERM "$MAIN_PID" 2>/dev/null || true
        
        # 等待主进程退出（最多30秒）
        local wait_count=0
        while kill -0 "$MAIN_PID" 2>/dev/null && [[ $wait_count -lt 30 ]]; do
            sleep 1
            ((wait_count++))
        done
        
        # 如果主进程仍在运行，强制终止
        if kill -0 "$MAIN_PID" 2>/dev/null; then
            log_warn "主进程未在超时时间内退出，发送SIGKILL信号"
            kill -KILL "$MAIN_PID" 2>/dev/null || true
        fi
        
        # 获取主进程的退出状态码
        wait "$MAIN_PID" 2>/dev/null || exit_code=$?
    fi
    
    log_info "清理完成，退出状态码: $exit_code"
    exit $exit_code
}

# 设置信号处理
trap cleanup SIGTERM SIGINT

# 验证RAILWAY_SERVICE_NAME环境变量（Railway拆分架构）
validate_railway_service() {
    if [[ -z "$RAILWAY_SERVICE_NAME" ]]; then
        return 0
    fi

    log_info "检测到Railway服务部署: $RAILWAY_SERVICE_NAME"

    case "$RAILWAY_SERVICE_NAME" in
        "crypto-news-ingestion")
            log_info "Railway服务: ingestion服务（私有）- 仅数据爬取"
            ;;
        "crypto-news-analysis")
            log_info "Railway服务: analysis服务（公共）- HTTP API + Telegram监听（无调度器）"
            ;;
        "crypto-news-console")
            log_info "Railway服务: console服务（个人监控页，可休眠）"
            ;;
        *)
            log_error "不支持的RAILWAY_SERVICE_NAME: $RAILWAY_SERVICE_NAME"
            log_error "期望的值: crypto-news-ingestion, crypto-news-analysis, crypto-news-console"
            return 1
            ;;
    esac
}

# 根据RAILWAY_SERVICE_NAME获取对应的运行模式
get_mode_from_railway_service() {
    case "$RAILWAY_SERVICE_NAME" in
        "crypto-news-ingestion")
            echo "ingestion"
            ;;
        "crypto-news-analysis")
            echo "analysis-service"
            ;;
        "crypto-news-console")
            echo "console"
            ;;
        *)
            echo ""
            ;;
    esac
}

validate_mode() {
    local mode=$1

    case "$mode" in
        "analysis-service"|"api-only"|"ingestion"|"console"|"migrate-postgres")
            return 0
            ;;
        *)
            log_error "未知的运行模式: $mode"
            log_info "支持的常驻服务: analysis-service, api-only, ingestion, console"
            log_info "一次性维护模式: migrate-postgres"
            return 1
            ;;
    esac
}

# 验证环境变量
validate_environment() {
    log_info "验证环境变量配置..."

    local validation_failed=false

    # 验证Railway服务名称（如果设置）
    validate_railway_service

    # 验证数值类型的环境变量
    if [[ -n "$TIME_WINDOW_HOURS" ]] && ! [[ "$TIME_WINDOW_HOURS" =~ ^[0-9]+$ ]]; then
        log_error "TIME_WINDOW_HOURS 必须是正整数，当前值: $TIME_WINDOW_HOURS"
        validation_failed=true
    fi

    if [[ -n "$EXECUTION_INTERVAL" ]] && ! [[ "$EXECUTION_INTERVAL" =~ ^[0-9]+$ ]]; then
        log_error "EXECUTION_INTERVAL 必须是正整数，当前值: $EXECUTION_INTERVAL"
        validation_failed=true
    fi

    # 验证配置文件路径
    if [[ -n "$CONFIG_PATH" ]] && [[ ! -f "$CONFIG_PATH" ]]; then
        log_warn "配置文件不存在: $CONFIG_PATH，将使用默认配置"
    fi

    # 验证必要目录
    local required_dirs=("/app/data" "/app/logs" "/app/prompts")
    for dir in "${required_dirs[@]}"; do
        if [[ ! -d "$dir" ]]; then
            log_info "创建目录: $dir"
            mkdir -p "$dir"
        fi
    done

    # 验证权限
    if [[ ! -w "/app/data" ]]; then
        log_error "数据目录不可写: /app/data"
        validation_failed=true
    fi

    if [[ ! -w "/app/logs" ]]; then
        log_error "日志目录不可写: /app/logs"
        validation_failed=true
    fi

    if [[ "$validation_failed" == "true" ]]; then
        log_error "环境验证失败，退出"
        exit 1
    fi

    log_info "环境验证通过"
}

# 显示配置信息
show_configuration() {
    log_info "=== 容器配置信息 ==="
    log_info "运行模式: ${1:-analysis-service}"
    log_info "时间窗口: ${TIME_WINDOW_HOURS:-24} 小时"
    log_info "执行间隔: ${EXECUTION_INTERVAL:-3600} 秒"
    log_info "配置文件: ${CONFIG_PATH:-/app/config.jsonc}"
    log_info "Python路径: ${PYTHONPATH:-/app}"
    log_info "用户: $(whoami) (UID: $(id -u))"
    log_info "工作目录: $(pwd)"
    log_info "启动时间: $(date '+%Y-%m-%d %H:%M:%S')"
    log_info "========================"
}

# 记录执行状态
log_execution_state() {
    local state=$1
    local message=$2
    local timestamp=$(date -u '+%Y-%m-%dT%H:%M:%S.%3NZ')
    local log_dir="/app/logs"

    mkdir -p "$log_dir"
    
    echo "{\"timestamp\":\"$timestamp\",\"state\":\"$state\",\"message\":\"$message\"}" >> "$log_dir/execution_state.log"
    
    case "$state" in
        "starting")
            log_info "执行状态: 启动中 - $message"
            ;;
        "running")
            log_info "执行状态: 运行中 - $message"
            ;;
        "completed")
            log_info "执行状态: 已完成 - $message"
            ;;
        "failed")
            log_error "执行状态: 失败 - $message"
            ;;
        "stopped")
            log_info "执行状态: 已停止 - $message"
            ;;
    esac
}

# 检查系统健康状态
health_check() {
    log_debug "执行健康检查..."
    
    # 检查Python环境
    if ! python -c "import sys; print(f'Python {sys.version}')" 2>/dev/null; then
        log_error "Python环境检查失败"
        return 1
    fi
    
    # 检查Node.js环境
    if ! node --version 2>/dev/null; then
        log_error "Node.js环境检查失败"
        return 1
    fi
    
    # 检查npm环境
    if ! npm --version 2>/dev/null; then
        log_error "npm环境检查失败"
        return 1
    fi
    
    log_info "更新bird工具到最新版本..."
    npm install -g @laceletho/bird@latest 2>/dev/null

    if ! bird --version 2>/dev/null; then
        log_warn "bird工具检查失败，可能需要配置认证信息"
    else
        log_info "bird工具可用: $(bird --version 2>/dev/null | tr '\n' ' ')"
    fi
    
    # 检查核心模块
    if ! python -c "from crypto_news_analyzer.main import main" 2>/dev/null; then
        log_error "核心模块导入失败"
        return 1
    fi
    
    log_debug "健康检查通过"
    return 0
}

# 主函数
main() {
    local mode="${1:-}"

    # Railway服务拆分：如果设置了RAILWAY_SERVICE_NAME，优先使用它
    if [[ "$mode" != "migrate-postgres" && -n "${RAILWAY_SERVICE_NAME:-}" ]]; then
        local railway_mode
        railway_mode=$(get_mode_from_railway_service)
        if [[ -n "$railway_mode" ]]; then
            mode="$railway_mode"
            log_info "使用Railway服务模式: $RAILWAY_SERVICE_NAME -> $mode"
        else
            log_error "不支持的RAILWAY_SERVICE_NAME: $RAILWAY_SERVICE_NAME"
            log_info "支持的Railway服务: crypto-news-analysis, crypto-news-ingestion, crypto-news-console"
            log_execution_state "failed" "不支持的RAILWAY_SERVICE_NAME: $RAILWAY_SERVICE_NAME"
            exit 1
        fi
    fi

    if [[ -z "$mode" ]]; then
        mode="analysis-service"
        log_info "未显式指定模式，默认使用拆分服务运行模式: $mode"
    fi

    if ! validate_mode "$mode"; then
        log_execution_state "failed" "未知的运行模式: $mode"
        exit 1
    fi

    log_info "启动加密货币新闻分析工具容器"
    log_info "容器版本: 1.0.0"

    # 记录启动状态
    log_execution_state "starting" "容器启动，模式: $mode"

    # 验证环境
    validate_environment

    # 显示配置
    show_configuration "$mode"

    # console 需要尽快监听端口。bird/npm 检查会把冷启动拖过 Railway 的唤醒等待。
    if [[ "$mode" == "console" ]]; then
        log_info "console 模式跳过 bird/npm 检查，尽快监听端口"
    elif ! health_check; then
        log_error "健康检查失败，退出"
        log_execution_state "failed" "健康检查失败"
        exit 1
    fi

    # 设置配置文件路径参数
    local config_arg=""
    if [[ -n "${CONFIG_PATH:-}" ]] && [[ -f "$CONFIG_PATH" ]]; then
        config_arg="--config $CONFIG_PATH"
    fi

    # 记录运行状态
    log_execution_state "running" "主进程启动，模式: $mode"

    # 根据模式执行
    case "$mode" in
        "ingestion")
            log_info "启动数据摄取服务模式（Railway ingestion服务）"
            log_info "调度间隔: ${EXECUTION_INTERVAL:-3600} 秒"
            python -m crypto_news_analyzer.main --mode ingestion $config_arg &
            MAIN_PID=$!
            ;;
        "analysis-service")
            log_info "启动公网分析服务模式（Railway analysis服务，API + Telegram，无调度器）"
            log_info "API 监听地址: ${API_HOST:-0.0.0.0}:${API_PORT:-8080}"
            python -m crypto_news_analyzer.main --mode analysis-service $config_arg &
            MAIN_PID=$!
            ;;
        "api-only")
            log_info "启动隔离的API服务器模式（Railway analysis服务，无调度器/监听）"
            log_info "API 监听地址: ${API_HOST:-0.0.0.0}:${API_PORT:-8080}"
            python -m crypto_news_analyzer.main --mode api-only $config_arg &
            MAIN_PID=$!
            ;;
        "console")
            log_info "启动个人监控服务（无调度器，可休眠）"
            log_info "API 监听地址: ${API_HOST:-0.0.0.0}:${API_PORT:-8080}"
            python -m crypto_news_analyzer.main --mode console $config_arg &
            MAIN_PID=$!
            ;;
        "migrate-postgres")
            log_info "启动 PostgreSQL 迁移模式（单次执行，不启动常驻服务）"
            if run_postgres_migrations; then
                log_execution_state "completed" "PostgreSQL schema 迁移完成"
                return 0
            fi

            log_execution_state "failed" "PostgreSQL schema 迁移失败"
            return 1
            ;;
        *)
            log_error "未知的运行模式: $mode"
            log_info "支持的常驻服务: analysis-service, api-only, ingestion, console"
            log_info "一次性维护模式: migrate-postgres"
            log_execution_state "failed" "未知的运行模式: $mode"
            exit 1
            ;;
    esac
    
    # 等待主进程
    log_info "主进程 PID: $MAIN_PID"
    log_info "等待主进程完成..."
    
    # 等待主进程并捕获退出状态码
    wait "$MAIN_PID"
    local exit_code=$?
    
    # 根据退出状态码输出不同的日志
    case $exit_code in
        0)
            log_info "主进程正常退出，状态码: $exit_code"
            log_execution_state "completed" "执行成功，状态码: $exit_code"
            ;;
        1)
            log_error "主进程退出，配置错误，状态码: $exit_code"
            log_execution_state "failed" "配置错误，状态码: $exit_code"
            ;;
        2)
            log_error "主进程退出，执行失败，状态码: $exit_code"
            log_execution_state "failed" "执行失败，状态码: $exit_code"
            ;;
        3)
            log_error "主进程退出，异常错误，状态码: $exit_code"
            log_execution_state "failed" "异常错误，状态码: $exit_code"
            ;;
        130)
            log_info "主进程被中断信号终止 (SIGINT)"
            log_execution_state "stopped" "用户中断 (SIGINT)"
            exit_code=0  # 用户中断视为正常退出
            ;;
        143)
            log_info "主进程被终止信号终止 (SIGTERM)"
            log_execution_state "stopped" "优雅关闭 (SIGTERM)"
            exit_code=0  # 优雅关闭视为正常退出
            ;;
        *)
            log_error "主进程异常退出，状态码: $exit_code"
            log_execution_state "failed" "异常退出，状态码: $exit_code"
            ;;
    esac
    
    log_info "容器退出，最终状态码: $exit_code"
    exit $exit_code
}

# 如果脚本被直接执行
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
