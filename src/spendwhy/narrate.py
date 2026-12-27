"""Optional: have an LLM write a short paragraph from the finished, deterministic result.

Off unless you pass --narrate AND an API key is set (ANTHROPIC_API_KEY or OPENAI_API_KEY). The
model only sees the numbers spendwhy already computed; it never queries data. Every money figure
in its paragraph is checked against those numbers, and any figure that is not there is flagged.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

PROMPT = ("You write for a FinOps lead. In at most 4 plain sentences, explain why spend changed, using ONLY "
          "the numbers in this JSON (round to cents; write amounts with the JSON's currency, $ for USD). Say whether it is usage or price driven. "
          "Do not invent causes.\n\n")


def facts(r: dict) -> dict:
    return {"category": r["category"], "currency": r.get("currency") or "USD", "week": r["week"], "prev_week": r["prev_week"], "total": r["total"],
            "drill": [{k: s[k] for k in ("dim", "item", "change")} for s in r["drill"] if s["dim"] != "sku"],
            "top_skus": [{k: l[k] for k in ("label", "change", "qty_prev", "qty_cur", "unit")} for l in r["leaf"]],
            "volume_rate": {k: v for k, v in r["volume_rate"].items() if k != "q"},
            "by_charge_category": {i["item"]: i["change"] for i in r["breakdowns"]["charge_category"]["items"]}}


def allowed_numbers(obj) -> set[str]:
    out: set[str] = set()

    def walk(x):
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, (int, float)) and not isinstance(x, bool):
            out.add(f"{abs(x):,.2f}")
            out.add(f"{abs(x):,.0f}")
            out.add(f"{abs(x):.2f}")
    walk(obj)
    return out


def unverified(text: str, r: dict) -> list[str]:
    ok = allowed_numbers(facts(r))
    # any amount written with a currency sign or a 3-letter code, before or after the number
    codes = "|".join(sorted({"USD", "EUR", "GBP", r.get("currency") or "USD"}))
    pat = (rf"(?:[$€£¥]|\b(?:{codes})\s?)(-?[\d,]+(?:\.\d+)?)"
           rf"|(-?[\d,]+(?:\.\d+)?)\s?(?:\b(?:{codes})\b|[€£])")
    found = [a or b for a, b in re.findall(pat, text)]
    return [m for m in found if m.lstrip("-") not in ok]


def _post(url: str, headers: dict, body: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=60) as f:
        return json.loads(f.read())


def narrate(r: dict) -> dict:
    payload = PROMPT + json.dumps(facts(r), default=str)
    if os.environ.get("ANTHROPIC_API_KEY"):
        j = _post("https://api.anthropic.com/v1/messages",
                  {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
                  {"model": os.environ.get("SPENDWHY_MODEL", "claude-sonnet-4-5"), "max_tokens": 300,
                   "messages": [{"role": "user", "content": payload}]})
        text = "".join(c.get("text", "") for c in j.get("content", []))
    elif os.environ.get("OPENAI_API_KEY"):
        j = _post("https://api.openai.com/v1/chat/completions",
                  {"authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
                  {"model": os.environ.get("SPENDWHY_MODEL", "gpt-4o-mini"),
                   "messages": [{"role": "user", "content": payload}]})
        text = j["choices"][0]["message"]["content"]
    else:
        return {"skipped": "no ANTHROPIC_API_KEY or OPENAI_API_KEY set; the deterministic answer above is complete"}
    return {"text": text.strip(), "unverified_numbers": unverified(text, r)}
