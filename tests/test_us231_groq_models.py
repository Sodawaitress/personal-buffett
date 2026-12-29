"""US-231：Groq 模型下架 / 额度用完时自动换，全失败时如实报错。跑法：python3 tests/test_us231_groq_models.py"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import buffett_groq as g
from scripts import groq_ratelimit


class Resp:
    def __init__(self, status, text="", code="", message="", finish="stop", headers=None):
        self.status_code, self.headers = status, headers or {}
        self._j = ({"choices": [{"message": {"content": text}, "finish_reason": finish}]} if status == 200
                   else {"error": {"code": code, "message": message}})

    def json(self):
        return self._j

    def raise_for_status(self):
        if self.status_code >= 400:
            raise g.requests.HTTPError(f"{self.status_code}")


@pytest.fixture
def groq(monkeypatch):
    """answers: 模型 -> 响应。返回 (设置函数, 实际请求列表)。"""
    sent, answers = [], {}
    monkeypatch.setattr(g, "GROQ_API_KEY", "test-key")
    monkeypatch.setattr(g, "_down", {})
    monkeypatch.setattr(g, "_stats", {"ok": 0, "failed": 0, "last_error": ""})
    monkeypatch.setattr(g, "throttle", lambda *a, **k: 0)
    monkeypatch.setattr(g.time, "sleep", lambda s: None)

    def post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        return answers[json["model"]]

    monkeypatch.setattr(g.requests, "post", post)
    return answers, sent


GONE = Resp(404, code="model_not_found", message="does not exist")
DAY = Resp(429, code="rate_limit_exceeded", message="Rate limit reached on tokens per day (TPD)", headers={"retry-after": "900"})


def test_retired_model_is_replaced_and_not_asked_again(groq):
    answers, sent = groq
    answers.update({g.MODELS[0]: GONE, g.MODELS[1]: Resp(200, "信")})
    assert g._call_groq("s", "u") == "信"
    assert g._call_groq("s", "u") == "信"
    assert [x["model"] for x in sent] == [g.MODELS[0], g.MODELS[1], g.MODELS[1]]


def test_daily_quota_moves_to_next_model(groq):
    answers, sent = groq
    answers.update({g.MODELS[0]: DAY, g.MODELS[1]: Resp(200, "信")})
    assert g._call_groq("s", "u") == "信"
    assert g.call_stats()["ok"] == 1


def test_everything_down_is_reported(groq):
    answers, _ = groq
    answers.update({g.MODELS[0]: GONE, g.MODELS[1]: DAY, g.MODELS[2]: GONE})
    assert g._call_groq("s", "u") == ""
    assert g.quota_spent()
    assert g.call_stats()["failed"] == 1 and g.call_stats()["last_error"]


def test_reasoning_gets_extra_room_and_empty_text_is_a_failure(groq):
    answers, sent = groq
    answers[g.MODELS[0]] = Resp(200, "", finish="length")
    assert g._call_groq("s", "u", max_tokens=500) == ""
    assert sent[0]["max_tokens"] > 500 and sent[0]["reasoning_effort"] == "low"
    assert g.call_stats()["failed"] == 1


def test_bad_key_is_not_mistaken_for_a_retired_model(groq):
    answers, sent = groq
    answers[g.MODELS[0]] = Resp(401, code="invalid_api_key")
    assert g._call_groq("s", "u") == "" and len(sent) == 1 and not g.quota_spent()


def test_no_retired_model_in_use():
    assert not any(m.startswith("llama-3") for m in g.MODELS)


def test_each_model_has_its_own_pace(monkeypatch):
    monkeypatch.setattr(groq_ratelimit, "_buckets", {})
    groq_ratelimit.throttle("s", "u", 7000, model="a")
    t = time.monotonic()
    groq_ratelimit.throttle("s", "u", 7000, model="b")
    assert time.monotonic() - t < 1


def test_service_fails_only_when_nothing_was_written():
    from scripts.svc_analyze import letters_all_failed
    assert letters_all_failed(5, {"ok": 0})
    assert not letters_all_failed(5, {"ok": 1})
    assert not letters_all_failed(1, {"ok": 0})


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
