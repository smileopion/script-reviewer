#!/usr/bin/env python3
"""
Deterministic audit engine for the script-reviewer assistant.

Extracts objective signals from a script, scores six dimensions against the
selected platform rubric, maps a traffic tier, and returns a three-way verdict
(pass / revise / reject). This engine produces a structured baseline; the
agent refines wording and evidence per references/audit-workflow.md. It does
not call the guard itself; the guard verdict is passed in as a hard gate.

Usage:
    python review_engine.py --text "脚本内容" --platform douyin
    python review_engine.py --file script.txt --platform dongchedi --guard-verdict block
"""

import argparse
import json
import re
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
RUBRIC_PATH = SKILL_DIR / "assets" / "platform_rubric.json"

PLATFORM_ALIASES = {
    "抖音": "douyin", "douyin": "douyin", "dy": "douyin",
    "视频号": "shipinhao", "shipinhao": "shipinhao", "sph": "shipinhao",
    "小红书": "xiaohongshu", "xiaohongshu": "xhs", "xhs": "xiaohongshu", "红书": "xiaohongshu",
    "b站": "bilibili", "B站": "bilibili", "bilibili": "bilibili", "哔哩": "bilibili",
    "懂车帝": "dongchedi", "dongchedi": "dongchedi", "懂车": "dongchedi",
}

HOOK_PATTERNS = ["？", "?", "居然", "没想到", "竟然", "别再", "千万别", "后悔",
                 "踩坑", "为什么", "怎么", "问题", "故障", "痛点", "毛病", "缺点"]
ENDING_WORDS = ["关注", "总结", "总之", "以上", "最后", "希望", "觉得", "评论区"]
INTERACTION_WORDS = ["点赞", "关注", "评论", "收藏", "私信", "点击", "链接", "转发", "留言", "弹幕"]
FILLER_WORDS = ["然后", "就是", "那个", "嗯", "啊", "这个", "对吧"]


def load_rubric() -> dict:
    return json.loads(RUBRIC_PATH.read_text(encoding="utf-8"))


def resolve_platform(name: str, rubric: dict) -> str:
    key = (name or "").strip().lower()
    alias = PLATFORM_ALIASES.get(key) or PLATFORM_ALIASES.get((name or "").strip())
    if alias in rubric["platforms"]:
        return alias
    if key in rubric["platforms"]:
        return key
    return "generic"


def _split_sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[。！？!?\n]+", text) if s.strip()]


def extract_profile(text: str, platform_cfg: dict) -> dict:
    sentences = _split_sentences(text)
    paragraphs = [p.strip() for p in text.splitlines() if p.strip()]
    opening = text.strip()[:40]
    hook_signals = [w for w in HOOK_PATTERNS if w in opening]
    interaction_hits = [w for w in INTERACTION_WORDS if w in text]
    audience_hits = [w for w in platform_cfg.get("audience_keywords", []) if w in text]
    filler = sum(text.count(w) for w in FILLER_WORDS)
    sent_lens = [len(s) for s in sentences]
    avg_len = round(sum(sent_lens) / len(sent_lens), 1) if sent_lens else 0
    longest = max(sent_lens) if sent_lens else 0
    return {
        "chars": len(text.strip()),
        "sentences": len(sentences),
        "paragraphs": len(paragraphs),
        "opening": opening,
        "tail": text.strip()[-40:],
        "hook_signals": hook_signals,
        "interaction_hits": interaction_hits,
        "audience_hits": audience_hits,
        "filler_count": filler,
        "avg_sentence_len": avg_len,
        "longest_sentence": longest,
    }


def score_dimensions(profile: dict, platform_cfg: dict) -> dict:
    scores: dict[str, dict] = {}

    # hook
    if profile["hook_signals"]:
        scores["hook"] = {"score": 82, "note": f"开场含信号：{', '.join(profile['hook_signals'])}"}
    else:
        scores["hook"] = {"score": 55, "note": "前 40 字未见提问/数字/反差/痛点等钩子信号"}

    # structure
    has_ending = any(w in profile["opening"] or w in profile["tail"] for w in ENDING_WORDS)
    segments = max(profile["paragraphs"], profile["sentences"])
    if segments >= 3 and has_ending:
        scores["structure"] = {"score": 80, "note": "段落分工清晰，有收尾表达"}
    elif segments >= 2:
        scores["structure"] = {"score": 66, "note": "有分段，但层次或收尾偏弱"}
    else:
        scores["structure"] = {"score": 55, "note": "内容偏一坨，缺少开场—主体—收尾分工"}

    # dialogue
    if profile["avg_sentence_len"] <= 22 and profile["longest_sentence"] <= 40:
        scores["dialogue"] = {"score": 82, "note": "短句为主，朗读顺口"}
    elif profile["avg_sentence_len"] <= 32:
        scores["dialogue"] = {"score": 70, "note": "句子长度适中，个别长句可拆"}
    else:
        scores["dialogue"] = {"score": 56, "note": f"平均句长 {profile['avg_sentence_len']} 字，偏书面/绕口"}

    # pace
    lo, hi = platform_cfg["expected_chars"]
    chars = profile["chars"]
    if lo <= chars <= hi:
        scores["pace"] = {"score": 80, "note": f"篇幅 {chars} 字，落在平台常见区间 {lo}-{hi}"}
    elif chars <= hi * 1.5 and chars >= lo * 0.6:
        scores["pace"] = {"score": 64, "note": f"篇幅 {chars} 字，略偏离区间 {lo}-{hi}"}
    else:
        scores["pace"] = {"score": 50, "note": f"篇幅 {chars} 字，明显偏离区间 {lo}-{hi}"}

    # audience
    kw = platform_cfg.get("audience_keywords", [])
    if not kw:
        scores["audience"] = {"score": 72, "note": "通用平台，按均衡口径判断"}
    elif len(profile["audience_hits"]) >= 2:
        scores["audience"] = {"score": 80, "note": f"垂类/受众词命中：{', '.join(profile['audience_hits'])}"}
    elif len(profile["audience_hits"]) == 1:
        scores["audience"] = {"score": 64, "note": "受众词命中较少，人群贴合度待加强"}
    else:
        scores["audience"] = {"score": 50, "note": "未见该平台受众/垂类关键词，存在人群错位风险"}

    # interaction
    if profile["interaction_hits"]:
        scores["interaction"] = {"score": 78, "note": f"含互动引导：{', '.join(profile['interaction_hits'])}"}
    else:
        scores["interaction"] = {"score": 54, "note": "缺少点赞/关注/评论/收藏等互动引导"}

    return scores


def _tail_text(text: str) -> str:
    return text.strip()[-40:]


def composite_score(scores: dict, weights: dict) -> float:
    total = sum(scores[d]["score"] * weights[d] for d in weights)
    return round(total, 1)


def tier_for(composite: float, tiers: list[dict]) -> dict:
    for tier in tiers:
        if composite >= tier["min"]:
            return tier
    return tiers[-1]


def decide(composite: float, scores: dict, rubric: dict, guard_verdict: str) -> tuple[str, list[str]]:
    d = rubric["decision"]
    blockers: list[str] = []
    if scores["hook"]["score"] < 60:
        blockers.append("开场钩子不足，前 3 秒留人能力弱")
    if scores["audience"]["score"] < 55:
        blockers.append("受众/垂类契合不足，存在人群错位")
    if scores["interaction"]["score"] < 60:
        blockers.append("缺少自然的互动或转化引导")
    if scores["structure"]["score"] < 60:
        blockers.append("结构不清晰，段落分工缺失")

    if guard_verdict == "block":
        return "reject", ["命中合规硬伤，按守卫结论打回，不做流量美化"] + blockers
    if composite < d["reject_below"]:
        return "reject", blockers or ["综合分低于打回阈值，自然流量风险高"]
    if composite < d["pass_min"]:
        return "revise", blockers or ["综合分处于观察区间，需针对性优化"]
    if blockers:
        return "revise", blockers
    return "pass", []


def review(text: str, platform: str, guard_verdict: str = "pass") -> dict:
    rubric = load_rubric()
    plat_key = resolve_platform(platform, rubric)
    plat_cfg = rubric["platforms"][plat_key]
    profile = extract_profile(text, plat_cfg)
    scores = score_dimensions(profile, plat_cfg)
    weights = plat_cfg["weights"]
    composite = composite_score(scores, weights)
    tier = tier_for(composite, rubric["tiers"])
    verdict, blockers = decide(composite, scores, rubric, guard_verdict)

    strengths = [f"{dim}: {scores[dim]['note']}" for dim in scores if scores[dim]["score"] >= 78]
    suggestions = _suggestions(scores, plat_key)

    return {
        "platform": plat_key,
        "platform_label": plat_cfg["label"],
        "composite": composite,
        "tier": tier["id"],
        "tier_label": tier["label"],
        "verdict": verdict,
        "dimensions": scores,
        "strengths": strengths,
        "blockers": blockers,
        "suggestions": suggestions,
        "profile": {k: v for k, v in profile.items() if not k.startswith("_")},
        "disclaimer": "档位与分数为基于脚本要素的预估倾向，不代表真实播放量或流量保证。",
    }


def _suggestions(scores: dict, plat_key: str) -> list[str]:
    tips = []
    if scores["hook"]["score"] < 60:
        tips.append("把提问、数字、反差或痛点提到第一句，删掉开场寒暄铺垫")
    if scores["structure"]["score"] < 60:
        tips.append("按开场—主体—收尾分段，明确每段要讲的一件事")
    if scores["dialogue"]["score"] < 60:
        tips.append("拆长句为短句，改用口语表达，减少书面连接堆叠")
    if scores["pace"]["score"] < 60:
        tips.append("对照平台常见篇幅，删减注水重复内容或补充信息缺口")
    if scores["audience"]["score"] < 60:
        tips.append(f"补充{plat_key}受众关心的话题与垂类用词，或考虑更换更匹配的平台")
    if scores["interaction"]["score"] < 60:
        tips.append("在收尾加入自然的点赞/关注/评论/收藏引导")
    return tips


def main() -> int:
    parser = argparse.ArgumentParser(description="Script-reviewer audit engine")
    parser.add_argument("--text", help="Script text")
    parser.add_argument("--file", help="File containing the script")
    parser.add_argument("--platform", default="generic", help="Target platform key or label")
    parser.add_argument("--guard-verdict", default="pass",
                        choices=["pass", "review", "block", "error"])
    args = parser.parse_args()

    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    else:
        text = sys.stdin.read()

    report = review(text, args.platform, args.guard_verdict)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
