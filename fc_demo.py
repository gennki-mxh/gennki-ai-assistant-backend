# fc_demo.py —— Function Calling 接真实 MySQL
import json
import os
from typing import Any

import pymysql
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("DEEPSEEK_API_KEY")
URL = "https://api.deepseek.com/chat/completions"
HEADERS = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}

DB_CONFIG: dict[str, Any] = {
    "host": os.getenv("DB_HOST", "localhost"),
    "user": os.getenv("DB_USER", "root"),
    "password": os.getenv("DB_PASSWORD", ""),
    "database": os.getenv("DB_NAME", "test_db"),
    "charset": "utf8mb4",
}


def query_time_records(date: str) -> dict:
    """按日期查询时长记录，date 形如 2026-11-28。"""
    conn = pymysql.connect(**DB_CONFIG)
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute(
                "SELECT sleep_hours, study_hours, fun_hours, sport_hours, created_at "
                "FROM time_records WHERE DATE(created_at) = %s ORDER BY created_at",
                (date,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    if not rows:
        return {"date": date, "records": [], "total_hours": 0, "note": "该日无记录"}

    # datetime 不能直接 json.dumps，转字符串
    records = [
        {
            "time": r["created_at"].strftime("%H:%M"),
            "sleep_hours": r["sleep_hours"],
            "study_hours": r["study_hours"],
            "fun_hours": r["fun_hours"],
            "sport_hours": r["sport_hours"],
        }
        for r in rows
    ]
    totals = {
        k: round(sum(r[k] for r in rows), 1)
        for k in ("sleep_hours", "study_hours", "fun_hours", "sport_hours")
    }
    return {
        "date": date,
        "records": records,
        "totals": totals,
        "total_hours": round(sum(totals.values()), 1),
    }


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_time_records",
            "description": (
                "查询指定日期的时长记录。返回当天每条记录（含时间点、睡眠/学习/娱乐/运动小时数）"
                "以及当天各分类合计。用户询问某一天睡了多久、学了多久、总时长时调用，不要凭记忆回答。"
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


def chat(user_text: str) -> str:
    messages = [
        {
            "role": "system",
            "content": "你是时间管理助手。回答时长问题前必须先查记录。date 参数一律使用 YYYY-MM-DD 格式。",
        },
        {"role": "user", "content": user_text},
    ]

    for _ in range(3):
        resp = requests.post(
            URL,
            headers=HEADERS,
            json={"model": "deepseek-chat", "messages": messages, "tools": TOOLS},
            timeout=30,
        )
        resp.raise_for_status()
        msg = resp.json()["choices"][0]["message"]

        calls = msg.get("tool_calls")
        if not calls:
            return msg["content"]

        messages.append(
            {"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}
        )

        for tc in calls:
            args = json.loads(tc["function"]["arguments"])
            print(f"[工具调用] {tc['function']['name']}({args})")
            result = query_time_records(**args)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    return "（达到最大调用轮次，已中止）"


if __name__ == "__main__":
    print(chat("11 月 28 号我学习和娱乐各花了多久？"))
