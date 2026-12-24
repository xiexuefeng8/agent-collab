"""Independent judgement and deterministic, task-specific perspectives."""
from __future__ import annotations

import re
from ac_request import digest

RULE = (
    "[独立判断] 以用户的真实目标和可核实证据为准。主助手的观点和多数意见都可能有误，"
    "不要附和，也不要为制造分歧而反对。可质疑问题定义、隐含假设和既有取舍。"
    "区分事实、推断、预测和未知。重要结论给出依据、最强反证或会让你改变判断的条件。"
    "有充分证据时保留少数意见，认同时说明理由。不得自行扩大任务或权限，遵守本场景输出格式。"
)

CATALOG = {
    'strategy': '长期战略。追问目标是否值得投入，考察一年后的机会成本、依赖和退出条件。',
    'premise': '第一性原理。剥离方案假设，重新定义用户问题，考虑维持现状或直接消除需求。',
    'architecture': '系统架构。追踪跨模块和上下游的连锁影响，找出局部最优与全局目标的冲突。',
    'challenge': '反方论证。先准确陈述最强支持理由，再寻找能推翻它的实际反例或最小实验。',
    'user': '用户价值。站在新用户、维护者和受影响者的立场检验收益、理解成本与意外负担。',
    'cost': '成本与资源。估算全生命周期成本、规模变化和资源上限，寻找更简洁的替代方案。',
    'failure': '失败推演。假设半年后目标落空，倒推原因、早期信号、触发条件和恢复路径。',
    'evolution': '演进与维护。考察兼容、迁移、可逆性、退出成本及下一次需求变化的代价。',
    'transfer': '跨领域借鉴。找出其他领域可迁移的机制，说明类比失效的边界，缺乏来源时标为假设。',
    'opportunity': '创新与机会。探索截然不同的解法和被忽略的收益，提出小成本验证方法。',
}

# Prefer complementary pairs. No provider has a fixed role.
_THEMES = (
    (r'架构|解耦|系统设计|architect|system design', ('architecture', 'evolution')),
    (r'产品|体验|客户|用户|product|usability', ('user', 'opportunity')),
    (r'成本|费用|预算|性能|cost|budget|performance', ('cost', 'premise')),
    (r'故障|失败|可靠|恢复|failure|reliab|recover', ('failure', 'architecture')),
    (r'迁移|兼容|升级|migrat|compatib|upgrade', ('evolution', 'failure')),
    (r'战略|长期|路线|roadmap|strateg', ('strategy', 'premise')),
    (r'创新|跨领域|innovati', ('transfer', 'opportunity')),
)


def instruction(key=None):
    if key is None:
        return RULE
    if key not in CATALOG:
        raise ValueError('未知视角，可用 ' + ', '.join(CATALOG))
    return (RULE + '\n[重点视角 ' + key + '] ' + CATALOG[key]
            + ' 同时保留其他影响决策的重要发现。')


def metadata(key):
    return dict(perspective=key, judgment_digest=digest(instruction(key)))


def assign(scene, task, members, specified=None):
    """Return assignments aligned with --to, reproducible at preview and dispatch."""
    if scene not in ('ask', 'plan', 'check', 'deliberate'):
        if specified is not None:
            raise ValueError('当前批次不支持差异化视角，审核与执行保留共同任务')
        return [None] * len(members)
    if specified == 'shared' or (specified is None and len(members) == 1):
        return [None] * len(members)
    if specified not in (None, 'auto'):
        keys = [key.strip() for key in specified.split(',')]
        if len(keys) != len(members) or len(set(keys)) != len(keys):
            raise ValueError('视角须按 --to 顺序逐一指定且不重复')
        for key in keys:
            instruction(key)
        return keys
    default = ('challenge', 'failure') if scene == 'check' else ('premise', 'strategy')
    pair = next((keys for pattern, keys in _THEMES if re.search(pattern, task, re.I)), default)
    pool = list(dict.fromkeys((*pair, *default, *CATALOG)))
    # Rotate both the untargeted lenses and the assignment across members.
    seed = int(digest([scene, task])[:8], 16)
    rest = pool[2:]
    start = seed % len(rest)
    pool = pool[:2] + rest[start:] + rest[:start]
    return [pool[(i + seed) % len(members) % len(pool)] for i in range(len(members))]
