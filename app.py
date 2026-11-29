from datetime import date
from typing import Any
import json
import os

import pymysql
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()   # 必须在读取环境变量之前

app = Flask(__name__)

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-chat"
TIMEOUT = 30
MAX_PROMPT_LEN = 2000
MAX_TOOL_ROUNDS = 3   # 防止模型反复调用停不下来

DB_CONFIG: dict[str, Any] = {
    "host": os.getenv("DB_HOST", "localhost"),
    "user": os.getenv("DB_USER", "root"),
    "password": os.getenv("DB_PASSWORD", ""),
    "database": os.getenv("DB_NAME", "test_db"),
    "charset": "utf8mb4",
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_time_records",
            "description": (
                "查询指定日期的时长时间。返回当天最新一条记录（睡眠/学习/娱乐/运动各多少小时）"
                "以及当天总提交次数。用户询问某一天睡了多久、学了多久、总时长时调用，不要凭空回答。"
                "同一天可能有多条记录，以最新一条为准。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "日期，必须是 YYYY-MM-DD 格式，例如 2026-11-28",
                    }
                },
                "required": ["date"],
            },
        },
    }
]

TIME_FIELDS = ("sleep_hours", "study_hours", "fun_hours", "sport_hours")


def query_time_records(target_date: str) -> dict:
    """按日期查询时长，一天多条时取最新一条作为当天最终状态。"""
    try:
        conn = pymysql.connect(**DB_CONFIG)
    except pymysql.MySQLError:
        app.logger.exception("数据库连接失败")
        return {"error": "数据库连接失败，暂时无法查询"}

    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute(
                "SELECT sleep_hours, study_hours, fun_hours, sport_hours, created_at "
                "FROM time_records WHERE DATE(created_at) = %s "
                "ORDER BY created_at DESC",
                (target_date,),
            )
            rows = cur.fetchall()
    except pymysql.MySQLError:
        app.logger.exception("查询 time_records 失败")
        return {"error": "数据库查询失败，暂时无法查询"}
    finally:
        conn.close()

    if not rows:
        return {"date": target_date, "record_count": 0, "note": "该日无记录"}

    latest = rows[0]
    return {
        "date": target_date,
        "record_count": len(rows),
        "latest": {
            "time": latest["created_at"].strftime("%H:%M"),
            **{k: latest[k] for k in TIME_FIELDS},
        },
        "total_hours": round(sum(latest[k] for k in TIME_FIELDS), 1),
        "note": "一天可能有多条记录，以上为当天最新一条",
    }


def build_system_prompt() -> str:
    return (
        "你是一个时间管理助手，回答控制在 300 字以内。"
        "用户询问某天的时长时间，必须先调用 query_time_records 查询，不要凭记忆或推测回答。"
        "date 参数一律使用 YYYY-MM-DD 格式。"
        f"今天是 {date.today().isoformat()}，用户提到「今天」「昨天」时据此换算。"
    )


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/chat', methods=['POST'])
def chat():
    data = request.get_json(silent=True) or {}
    user_prompt = (data.get('prompt') or '').strip()

    if not user_prompt:
        return jsonify({"status": "error", "msg": "Prompt 不能为空"}), 400
    if len(user_prompt) > MAX_PROMPT_LEN:
        return jsonify({"status": "error", "msg": "Prompt 过长"}), 400
    if not DEEPSEEK_API_KEY:
        return jsonify({"status": "error", "msg": "服务端未配置 DEEPSEEK_API_KEY"}), 500

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
    }
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": user_prompt},
    ]
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    for _ in range(MAX_TOOL_ROUNDS):
        payload = {
            "model": MODEL,
            "messages": messages,
            "tools": TOOLS,
            "temperature": 0.7,
        }

        try:
            response = requests.post(
                DEEPSEEK_API_URL, headers=headers, json=payload, timeout=TIMEOUT
            )
        except requests.Timeout:
            return jsonify({"status": "error", "msg": "上游模型响应超时"}), 504
        except requests.RequestException as e:
            return jsonify({"status": "error", "msg": f"上游连接失败: {e}"}), 502

        if response.status_code != 200:
            return jsonify({"status": "error",
                            "msg": f"上游返回 {response.status_code}"}), 502

        result = response.json()
        try:
            usage = result.get("usage") or {}
            for k in usage_total:
                usage_total[k] += usage.get(k, 0)
            message = result["choices"][0]["message"]
        except (KeyError, IndexError):
            return jsonify({"status": "error", "msg": "上游返回格式异常"}), 502

        tool_calls = message.get("tool_calls")
        if not tool_calls:   # 模型没调工具，直接就是最终回答
            return jsonify({
                "status": "success",
                "data": {"reply": message.get("content") or "", "usage": usage_total},
            })

        # 把模型的“申请”记进历史，只保留必要字段
        messages.append({
            "role": "assistant",
            "content": message.get("content") or "",
            "tool_calls": tool_calls,
        })

        for tc in tool_calls:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                tool_result = {"error": "参数不是合法 JSON"}
            else:
                if name == "query_time_records":
                    tool_result = query_time_records(args.get("date", ""))
                else:
                    tool_result = {"error": f"未知工具: {name}"}

            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": json.dumps(tool_result, ensure_ascii=False),
            })

    return jsonify({"status": "error", "msg": "模型调用轮次超限"}), 502


if __name__ == '__main__':
    app.run(debug=True, port=5000)  # debug 仅本地开发
