import time

import requests

from scripts.config import GROQ_API_KEY
from scripts.groq_ratelimit import throttle

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# US-231：Groq 于 2026-08-16 对免费/开发者账号停用 llama-3.3-70b-versatile，之后每次调用都 404，
# 而日志照写「LLM叙事完成」，四个多月没人发现。现在：
#   · 按顺序用：前一个被下架或当天额度用完，自动换下一个
#   · 免费档每个模型每天只有 100 次 / 200K token，三个轮着用才够一轮
MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
MODEL = MODELS[0]
# 推理模型的思考也算进 max_tokens，不多留就会把正文截断
_REASONING_ROOM = 600

_down = {}   # 模型 -> 到什么时刻之前不用它（time.time()；下架的是 inf）
_stats = {"ok": 0, "failed": 0, "last_error": ""}


def _pick_model():
    now = time.time()
    return next((m for m in MODELS if _down.get(m, 0) <= now), None)


def quota_spent() -> bool:
    """有 key，但所有模型都下架或额度用完 —— 再调也是白调，循环应当停下。"""
    return bool(GROQ_API_KEY) and _pick_model() is None


def call_stats() -> dict:
    """本进程到现在成功 / 失败几次、最后一次失败的原因。服务收尾时据此如实报告。"""
    return dict(_stats)


def _fail(why: str):
    _stats["failed"] += 1
    _stats["last_error"] = why
    print(f"    ⚠️ Groq 没有返回正文: {why}")
    return "", ""


def _error_of(resp) -> tuple:
    """(code, message)；响应不是 JSON 时给空串。"""
    try:
        err = resp.json().get("error") or {}
        return str(err.get("code") or ""), str(err.get("message") or "")
    except Exception:
        return "", ""


def _options(model: str, max_tokens: int) -> dict:
    if "gpt-oss" in model:
        return {"max_tokens": max_tokens + _REASONING_ROOM, "reasoning_effort": "low"}
    if "qwen" in model:
        return {"max_tokens": max_tokens, "reasoning_effort": "none"}
    return {"max_tokens": max_tokens}


# 有时间预算的调用方（各 svc）在开跑前设一次；429 兜底要睡过这个点就直接放弃本次调用。
# 不设则维持原行为（睡满 Retry-After）。
# US-140：material scan 名义预算 20 分钟却跑成 60 分钟被 SIGKILL —— 因为预算只在
# 「每只之间」检查，而单只内部一次 429 就 sleep(452s)，闸门形同虚设。
_call_deadline = None


def set_call_deadline(ts: float = None) -> None:
    """ts = time.time() 时刻；None 清除。"""
    global _call_deadline
    _call_deadline = ts


def _retry_after_seconds(resp) -> float:
    """从 429 响应头算等待秒数：优先 retry-after，其次 token/请求 reset。兜底 30s。"""
    for header in ("retry-after", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
        raw = resp.headers.get(header)
        if not raw:
            continue
        try:
            return max(float(raw), 1.0) + 2
        except (TypeError, ValueError):
            # 形如 "1m26.4s" / "185ms"
            secs, num = 0.0, ""
            for ch in raw:
                if ch.isdigit() or ch == ".":
                    num += ch
                elif ch == "m" and num:
                    secs += float(num) * 60; num = ""
                elif ch == "s" and num:
                    secs += float(num); num = ""
            if secs:
                return secs + 2
    return 30.0


def _call_groq(system: str, user_msg: str, max_tokens: int = 300) -> str:
    """返回正文。截断与否见 `last_finish_reason()`（US-152）。"""
    text, _ = call_groq_meta(system, user_msg, max_tokens)
    return text


# 最近一次调用的 finish_reason。Groq 撞 max_tokens 时是 "length"，
# 正常收尾是 "stop"。原来这个信号被整个丢掉，半句话的分析被当成完整结果
# 直接写进 DB —— 08-14 快照实测 210 只里有 70 只（33%）的 reasoning
# 停在半句上，例如 AAPL 停在「基于以上，」。
_LAST_FINISH_REASON = ""


def last_finish_reason() -> str:
    return _LAST_FINISH_REASON


def call_groq_meta(system: str, user_msg: str, max_tokens: int = 300):
    """同 _call_groq，但额外返回 finish_reason。

    返回 (text, finish_reason)。调用失败/无 key 时返回 ("", "")。
    """
    global _LAST_FINISH_REASON
    _LAST_FINISH_REASON = ""
    return _call_groq_impl(system, user_msg, max_tokens)


def _call_groq_impl(system: str, user_msg: str, max_tokens: int = 300):
    global _LAST_FINISH_REASON
    if not GROQ_API_KEY:
        return "", ""

    req_timeout = 90 if max_tokens > 500 else 45
    attempt = 0
    while attempt < 3:
        model = _pick_model()
        if model is None:
            return _fail("所有模型都已下架或当天额度用完")
        opts = _options(model, max_tokens)
        # 主动配速：按每个模型自己的 TPM / RPM 投放，绝大多数情况下不会撞 429。
        waited = throttle(system, user_msg, opts["max_tokens"], model=model)
        if waited > 1:
            print(f"    ⏳ 配速等待 {waited:.1f}s（TPM 预算）")
        try:
            resp = requests.post(
                GROQ_URL,
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.25,
                    **opts,
                },
                timeout=req_timeout,
            )
            if resp.status_code in (400, 404):
                code, msg = _error_of(resp)
                if resp.status_code == 404 or code in ("model_not_found", "model_decommissioned"):
                    _down[model] = float("inf")
                    print(f"    🔁 {model} 用不了（{resp.status_code} {code}），换下一个模型")
                    continue
                return _fail(f"{model} {resp.status_code} {code} {msg[:120]}")
            # 429 分两种：当天额度用完 → 换模型；每分钟限流 → 按响应头等。
            if resp.status_code == 429:
                _, msg = _error_of(resp)
                wait = _retry_after_seconds(resp)
                if "per day" in msg:
                    _down[model] = time.time() + max(wait, 1800)
                    print(f"    🔁 {model} 当天额度用完，换下一个模型")
                    continue
                if attempt >= 2:
                    return _fail(f"{model} 限流重试耗尽")
                if _call_deadline and time.time() + wait > _call_deadline:
                    left = max(_call_deadline - time.time(), 0)
                    return _fail(f"{model} 限流需等 {wait:.0f}s，但预算只剩 {left:.0f}s，放弃本次调用")
                print(f"    ⏳ Groq 限流兜底，等待 {wait:.1f}s 后重试（第{attempt+1}次）...")
                time.sleep(wait)
                attempt += 1
                continue
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage", {})
            if usage:
                print(
                    f"    📊 Groq token用量: 输入{usage.get('prompt_tokens','?')} + "
                    f"输出{usage.get('completion_tokens','?')} = {usage.get('total_tokens','?')}（{model}）"
                )
            choice = (data.get("choices") or [{}])[0]
            _LAST_FINISH_REASON = choice.get("finish_reason", "") or ""
            if _LAST_FINISH_REASON == "length":
                print(f"    ✂️ Groq 撞 max_tokens={opts['max_tokens']} 被截断（finish_reason=length）")
            text = (choice.get("message", {}).get("content") or "").strip()
            if not text:
                return _fail(f"{model} 返回空正文（finish_reason={_LAST_FINISH_REASON}）")
            _stats["ok"] += 1
            return text, _LAST_FINISH_REASON
        except requests.Timeout:
            attempt += 1
            print(f"    ⏳ Groq 超时，等待 {attempt * 5}s 后重试（第{attempt}次）...")
            time.sleep(attempt * 5)
        except Exception as e:
            return _fail(f"{model} {type(e).__name__}: {str(e)[:160]}")
    return _fail("重试 3 次都超时")
