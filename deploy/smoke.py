"""Check a running release API using synthetic requests and measured SSE timings."""

import argparse
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen

from deploy.verify_public import post_chat


def chat(base, session, messages, *, stream=False):
    body = json.dumps(
        {
            "model": "meal-agent",
            "session_id": session,
            "messages": [{"role": "user", "content": message} for message in messages],
            "stream": stream,
        },
        ensure_ascii=False,
    ).encode()
    result = post_chat(base, None, stream=stream, raw_body=body)
    if result["status"] != 200 or not result["text"] or result["error"]:
        raise RuntimeError("对话未返回有效内容")
    return result


def smoke(base, expect_llm):
    with urlopen(f"{base}/healthz", timeout=5) as response:
        health = json.load(response)
    if not health["ready"] or health["source"] not in ("rule", "rule+llm"):
        raise RuntimeError("方案引擎未就绪")
    with urlopen(f"{base}/v1/models", timeout=5) as response:
        models = json.load(response)
    if not any(model["id"] == "meal-agent" for model in models["data"]):
        raise RuntimeError("模型列表未包含 meal-agent")

    prefix = f"release-smoke-{uuid.uuid4().hex[:8]}"
    tracked = f"{prefix}-shared"
    first = "两个人吃晚饭，我对虾过敏"
    chat(base, tracked, [first])
    histories = [
        (tracked, [first, "再清淡一点"]),
        (tracked, ["三个人吃晚饭", "再清淡一点"]),
        (f"{prefix}-a", ["四个人吃晚饭"]),
        (f"{prefix}-b", ["五个人吃晚饭"]),
    ]
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(chat, base, session, messages, stream=True)
            for session, messages in histories
        ]
        results = [future.result() for future in futures]
    for people, result in enumerate(results, start=2):
        if f"{people}人的晚餐" not in result["text"]:
            raise RuntimeError("并发会话串线")
        if result["ttft"] is None or "data: [DONE]" not in result["sse"]:
            raise RuntimeError("SSE 未正常结束")
        if expect_llm and "搭配说明：" not in result["text"]:
            raise RuntimeError("模型说明未生成")
        print(
            f"{people}人并发会话，首个有效内容 {result['ttft']:.3f}s，完整响应 {result['elapsed']:.3f}s"
        )
    if (
        "按当前过敏和忌口条件筛选" not in results[0]["text"]
        or "按当前过敏和忌口条件筛选" in results[1]["text"]
    ):
        raise RuntimeError("同一会话 ID 的不同历史共享了过敏条件")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="待验证服务地址，例如 http://127.0.0.1:8000")
    parser.add_argument("--expect-llm", action="store_true", help="要求模型搭配说明生成成功")
    args = parser.parse_args()
    smoke(args.base.rstrip("/"), args.expect_llm)


if __name__ == "__main__":
    main()
