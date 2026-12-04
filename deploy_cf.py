#!/usr/bin/env python3
"""Cloudflare Workers 一键部署：金价实时监测。
用法:
  python3 deploy_cf.py <API_TOKEN> <ACCOUNT_ID>
  python3 deploy_cf.py <API_TOKEN> <ACCOUNT_ID> --check   # 仅验证凭证
API Token 需要权限: Account:Workers Scripts:Edit + Account:Workers KV Storage:Edit
"""
import sys, json, time, requests

CA = "/etc/ssl/certs/ca-certificates.crt"
BASE = "https://api.cloudflare.com/client/v4"
SCRIPT_NAME = "gold-monitor"
KV_NAME = "gold-monitor-state"


def api(method, path, token, **kw):
    h = {"Authorization": "Bearer " + token}
    last = None
    for i in range(4):  # CF API今天不稳定(502/超时/HTML响应), 退避重试
        try:
            r = requests.request(method, BASE + path, headers=h, timeout=30, verify=CA, **kw)
            if r.status_code >= 500 or (r.text and not r.text.strip().startswith(("{", "["))):
                last = RuntimeError(f"HTTP {r.status_code} 非JSON响应: {r.text[:80]}")
                time.sleep(3 * (i + 1)); continue
            return r
        except requests.RequestException as e:
            last = e; time.sleep(3 * (i + 1))
    raise last if last else RuntimeError("api重试耗尽")


def main():
    if len(sys.argv) < 3:
        print("用法: python3 deploy_cf.py <API_TOKEN> <ACCOUNT_ID> [--check]")
        sys.exit(1)
    token, acc = sys.argv[1], sys.argv[2]
    check_only = "--check" in sys.argv

    # 0. 验证凭证
    r = api("GET", "/user/tokens/verify", token)
    print("[0] 凭证验证:", r.status_code, r.json().get("result", {}).get("status"))
    if r.status_code != 200:
        print("   凭证无效:", r.text[:300]); sys.exit(1)
    if check_only:
        print("   凭证有效，仅检查模式结束。")
        return

    # 1. 找或建 KV namespace
    r = api("GET", f"/accounts/{acc}/storage/kv/namespaces", token)
    ns_id = None
    if r.status_code == 200:
        for ns in r.json().get("result", []):
            if ns.get("title") == KV_NAME:
                ns_id = ns["id"]; break
    if not ns_id:
        r = api("POST", f"/accounts/{acc}/storage/kv/namespaces", token,
                json={"title": KV_NAME})
        print("[1] 创建 KV:", r.status_code)
        if r.status_code == 200:
            ns_id = r.json()["result"]["id"]
    else:
        print("[1] 复用 KV:", ns_id)
    if not ns_id:
        print("   KV 创建失败:", r.text[:300]); sys.exit(1)

    # 2+3. 一次完成: ES模块格式上传 + KV绑定(metadata multipart, 模块part必须用 application/javascript+module)
    code = open("/workspace/worker.js", encoding="utf-8").read()
    metadata = {
        "main_module": "worker.js",
        "compatibility_date": "2025-01-01",
        "workers_dev": True,
        "keep_bindings": ["kv_namespace"],
        "bindings": [{"type": "kv_namespace", "name": "GOLD_STATE", "namespace_id": ns_id}],
    }
    boundary = "----goldboundary"
    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"; filename=\"metadata.json\"\r\nContent-Type: application/json\r\n\r\n".encode() + json.dumps(metadata).encode() + b"\r\n")
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"worker.js\"; filename=\"worker.js\"\r\nContent-Type: application/javascript+module\r\n\r\n".encode() + code.encode() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    r = requests.put(
        f"{BASE}/accounts/{acc}/workers/scripts/{SCRIPT_NAME}",
        headers={"Authorization": "Bearer " + token, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        data=body, timeout=30, verify=CA,
    )
    print("[2] 上传脚本+KV绑定:", r.status_code, r.text[:200] if r.status_code != 200 else "OK")
    if r.status_code not in (200, 201):
        print("   上传失败:", r.text[:400]); sys.exit(1)

    # 4. 设置 Cron 触发器：每分钟（端点为 /schedules, 请求体为 [{"cron":...}]）
    r = api("PUT", f"/accounts/{acc}/workers/scripts/{SCRIPT_NAME}/schedules", token)
    r = requests.put(f"{BASE}/accounts/{acc}/workers/scripts/{SCRIPT_NAME}/schedules",
                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                     data=json.dumps([{"cron": "* * * * *"}]), timeout=30, verify=CA)
    print("[4] Cron(每分钟):", r.status_code, json.dumps(r.json().get("result", {}), ensure_ascii=False)[:150])
    if r.status_code != 200:
        print("   Cron 设置失败:", r.text[:400]); sys.exit(1)

    # 5. 手动触发一次测试
    r = api("POST", f"/accounts/{acc}/workers/scripts/{SCRIPT_NAME}/triggers/cron/run", token)
    print("[5] 手动测试触发:", r.status_code)

    print("\n=== 部署完成 ===")
    print(f"Worker: {SCRIPT_NAME}")
    print(f"KV: {KV_NAME} ({ns_id})")
    print("触发: 每分钟一次 (7×24)")
    print(f"测试URL: https://{SCRIPT_NAME}.{acc}.workers.dev  (需先启用 workers.dev 路由)")


if __name__ == "__main__":
    main()
