"""Verify credentials and trace ingestion on the project's Langfuse v3 server."""

from __future__ import annotations

import argparse
import os
import time
from uuid import uuid4

from langfuse import Langfuse


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wait-seconds", type=int, default=30, help="Maximum wait for trace readback."
    )
    args = parser.parse_args()
    if args.wait_seconds <= 0:
        parser.error("--wait-seconds must be positive")

    required = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        print("缺少环境变量：" + ", ".join(missing))
        print("请先加载 .gcoder/langfuse.env；脚本不会自动读取该文件。")
        return 2

    client = Langfuse(
        base_url=os.environ["LANGFUSE_BASE_URL"].strip().rstrip("/"),
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"].strip(),
        secret_key=os.environ["LANGFUSE_SECRET_KEY"].strip(),
        tracing_enabled=True,
        sample_rate=1.0,
        timeout=10,
    )
    try:
        return check_trace(client, args.wait_seconds)
    except Exception as exc:
        # Error responses may contain sensitive data; print only type and status.
        status = getattr(exc, "status_code", None)
        print(f"验证失败：{type(exc).__name__}，HTTP 状态：{status or '未知'}")
        print("请检查服务地址、项目密钥和 Langfuse 服务状态。")
        return 1
    finally:
        client.shutdown()


def check_trace(client: Langfuse, wait_seconds: int) -> int:
    if not client.auth_check():
        print("项目密钥认证未通过。")
        return 1
    print("[1/3] 项目密钥认证通过。")

    run_id = uuid4().hex
    message = "  你好，Langfuse！  "
    with client.start_as_current_observation(
        name="gcoder-langfuse-smoke-test",
        as_type="span",
        input={"message": message},
        metadata={"purpose": "connection-check", "run_id": run_id},
    ) as root:
        with client.start_as_current_observation(
            name="prepare-message", as_type="span", input={"message": message}
        ) as child:
            output = {"message": message.strip()}
            child.update(output=output)
        root.update(output=output)
        trace_id = root.trace_id

    client.flush()
    print("[2/3] 已结束两个执行节点，并完成 flush；正在确认服务端入库。")
    print(f"Trace ID: {trace_id}")

    expected_names = {"gcoder-langfuse-smoke-test", "prepare-message"}
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            # This read endpoint is supported by our self-hosted Langfuse v3.
            # Langfuse v4 uses a different observations query API.
            trace = client.api.trace.get(
                trace_id,
                request_options={"max_retries": 0, "timeout_in_seconds": 5},
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status in (401, 403):
                raise
            if status not in (404, 429, 500, 502, 503, 504):
                raise
        else:
            observations = trace.observations or []
            by_name = {observation.name: observation for observation in observations}
            if expected_names <= by_name.keys():
                root_observation = by_name["gcoder-langfuse-smoke-test"]
                child_observation = by_name["prepare-message"]
                if child_observation.parent_observation_id == root_observation.id:
                    print("[3/3] 已从服务端读回同一条 trace，确认两个节点及父子关系。")
                    print("验证成功：未调用模型，也未产生模型费用。")
                    print(f"打开轨迹：{client.get_trace_url(trace_id=trace_id)}")
                    return 0
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2, remaining))

    print(f"已发送，但在 {wait_seconds} 秒内未读到完整轨迹，尚不能确认成功。")
    print("请检查 Langfuse worker、队列和存储服务，或稍后重新查询此 Trace ID。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
