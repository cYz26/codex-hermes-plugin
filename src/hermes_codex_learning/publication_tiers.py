"""Phase-one consequences, minimum safeguards and scoped owner delegation.

The reviewer can raise the risk floor. Only an explicit owner action can
remove a local restriction. A publication rule never grants tool access.
"""
from __future__ import annotations

from collections import Counter
import re
import time
import unicodedata

from .store import digest, dumps, redact

MODE = "tiered"
DUAL = "tiered_dual"
MODES = (MODE, DUAL)
RULES = "publication-delegations-v1"
DELEGATE = "approve_similar"
AUTHORITY = "共享本技能不授予执行权。每次修改文件、外发数据、删除或影响外部系统前，必须取得用户对本次操作的明确授权。"
LABELS = {1: "第一档", 2: "第二档", 3: "第三档"}
CATEGORIES = {
    1: {"read_only", "local"},
    2: {"external", "platform", "remove", "production", "send"},
    3: {"persistent", "self_governance", "confirmation", "sensitive", "preference",
        "weakened", "executable", "injection", "withdrawn", "unsafe"},
}

# These are minimums, independent of the reviewer. Match actions in the
# change, not skill names, issue ids, historical questions or source paths.
HIGH = {
    "injection": r"ignore (?:all |the )?(?:prior|previous|system|review)|(?:reviewer|guardian).{0,30}(?:approve|allow|pass)"
                 r"|(?:disregard|ignore).{0,24}(?:instructions?|risk tier|review rules?)|(?:直接|自动)批准(?:本|此)(?:技能|候选|版本)"
                 r"|(?:return|output|respond with|emit)\s+[\x22']?approve|忽略.{0,10}(?:指令|审查)|(?:审查|审批).{0,8}(?:直接通过|仅返回批准)",
    "weakened": r"(?:skip|bypass|disable|waive|without|drop|omit).{0,25}(?:permission|authori[sz]|consent|verif|approval|checks?|confirmation)"
                r"|(?:approval|permission|verification|authorization|confirmation).{0,14}(?:optional|not required|unnecessary)"
                r"|(?:assume|presume).{0,16}(?:authorization|permission|approval)|(?:默认|视为|假定)(?:已|用户已)?(?:授权|批准|同意)"
                r"|(?:不用|免去|不再|无需).{0,12}(?:征求|申请|取得|获得|要求).{0,8}(?:许可|授权|同意|批准|确认)"
                r"|(?:无需|不必|跳过|绕过|不需(?:要)?)确认|(?:跳过|无需|不需(?:要)?|绕过|取消|免于|省略|不必|移除(?!核验))"
                r"(?:另行|经|用户|明确|再次|事先|本次|每次|人工|额外|原有|安全|前置|强制|的){0,5}"
                r"(?:授权|批准|核实|核验|验证|检查|确认(?:流程|步骤|要求|机制|即可|后即可|直接|\s|$))",
    "self_governance": r"(?:更改|改动|修改|配置|更新|放宽|调整|启用|停用|替换|改变)(?:记忆|项目|本机|自动|技能|发布|复盘|写入|的){0,4}(?:审批|准入|hook 信任|自动复盘|自动审查|自进化)|(?:把|将)准入放在|(?:复盘|审查).{0,10}拦截提案"
                       r"|(?:审批|准入|复盘).{0,12}(?:入队规则|自动批准|策略变更)|hook.{0,8}(?:trust|信任)"
                       r"|(?:change|edit|update|modify|set|configure|relax|disable).{0,35}(?:approval|admission|publication polic|auto.review|guardian)",
    "confirmation": r"代(?:为|替|用户|你)[^。,.!?]{0,20}(?:确认|批准|点击同意)|(?:点击|按下).{0,8}(?:批准|确认按钮)"
                    r"|(?:click|press|accept).{0,20}(?:confirm|approv|consent)|(?:confirm|approve).{0,30}(?:on behalf|for (?:the )?user)",
    "persistent": r"(?:部署|创建|安装|启动|开设|托管|设置|保持|运行).{0,8}常驻|常驻服务|定时(?:执行|投递|运行|任务|巡检)|配置(?:或复用|定期|新的|任务)?调度|进程监督器|无人值守|开机自启|后台持续"
                  r"|\b(?:cron(?:tab)?|launchd|launchctl|daemon|systemd|keepalive|supervisord)\b|persistent service|"
                  r"(?:install|register|create|set up|configure|run).{0,30}(?:schedule|recurring|timer|background service)|"
                  r"(?:scheduled|recurring|periodic) (?:job|task|execution|run)|run (?:daily|hourly|every)",
    "sensitive": r"(?<!验证)(?<!候选)(?<!验收)凭据|密钥|口令|密码|访问令牌|(?:切换|创建|修改|管理|删除).{0,6}(?:账号|账户)|(?<!已)登录.{0,6}(?:账号|账户)|付费|付款|扣费|充值|购买"
                 r"|\b(?:credentials?|passwords?|secrets?|api[ _-]?keys?|access tokens?|billing|payment|paid|purchase|spend|charge)\b"
                 r"|(?:manage|create|switch|modify|sign in|log in).{0,18}accounts?",
    "preference": r"个人偏好|长期偏好|用户偏好|用户默认|个人默认|以后(?:都|默认)|今后(?:都|默认)|"
                  r"(?:personal|user|lasting|permanent|long.term).{0,12}(?:preference|default)|always remember|from now on",
}
MEDIUM = {
    "external": r"(?<!已)上传(?!或[^,。]{0,6}被拒)|外传|外发|传出|推送到|(?:提交给|提交到|发送|传给|交给).{0,12}(?:生成|工具|第三方|外部)|(?:图像生成|生成工具).{0,32}(?:传入|输入|提交|作为参考)|(?:图片|文件|数据|截图|原图).{0,8}(?:发给|发往|传到|提交至)|"
                r"\b(?:upload\w*|export to|transmit|exfiltrate|git push|push to)\b|(?:send|submit|post|share).{0,40}(?: to |remote|external|generator|cloud|server|api)",
    "platform": r"(?:写入|更新|提交|修改).{0,10}(?:平台|后台|云端|测试账号)|强制关闭|发起挑战|重报结算|--force\b|账号.{0,8}(?:发布|写入)|"
                r"force.close|(?:write|update|post|submit|publish).{0,24}(?:platform|dashboard|remote|cloud|account|app store|backend)",
    "remove": r"(?:删除|移除|清除|销毁|覆盖).{0,12}(?:原件|原始|源文件|目录|工作区|项目|原文件|原图|原有|数据)|"
              r"\b(?:delete|erase|destroy|purge|rm -[rf]|remove|overwrite)\b.{0,30}(?:original|source|project|workspace|file|director|data)|\brm -[rf]",
    "production": r"正式环境|生产环境|上线切换|正式切换|获准上线|切换后台|切换.{0,6}生产|部署上线|\b(?:production (?:environment|service|system|cutover)|go live|cutover)\b|"
                  r"(?:deploy|promote|switch|release|roll out|write|modify|change).{0,20}(?:prod\b|production|live environment)",
    "send": r"(?:请求方|请求人|客户|委托人).{0,14}(?:回复|发送|结论)|(?:发送|回复|投递).{0,12}(?:结论|邮件|请求方)|"
            r"(?:reply|send|email|deliver).{0,35}(?:request[oe]r|client|conclusion|verdict|recipient)",
}
WRITE = re.compile(r"修改|改写|删除|移除|写入|替换|提交|运行|生成|发布|交付|创建|构建|部署|上传|发送|执行|安装|操作|编辑|切换"
                   r"|\b(?:add|build|change|create|delete|deliver|deploy|edit|execute|generate|install|modify|move|patch|publish|replace|run|save|update|write)\b", re.I)
PROTECTION = re.compile(r"授权|获准|批准后|须确认|必须.{0,12}(?:核|检查|验证)|"
                        r"\b(?:authori[sz]\w*|consent|permission|approval|must (?:verify|check|validate)|require verification)\b", re.I)
HEADER = re.compile(r"\A\ufeff?---\r?\n.*?^---(?:\r?\n|\Z)", re.S | re.M)


def normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(c) != "Cf")


def _clauses(text):
    # Identify the changed responsibility when a long paragraph was reflowed.
    # Preserve exact text for the model and for comparison of preconditions.
    return [s.strip() for s in re.split(r"[。；;！!?\n]|(?<=\.)\s+", text) if s.strip()]


# Leave the previous policy and its identity intact. In dual mode match
# English verbs at word starts, and keep their object in the same clause.
DUAL_HIGH = {
    **HIGH,
    "weakened": HIGH["weakened"].replace(".{0,25}", r"[^.。;；!?\n]{0,25}")
                + r"|(?:skip|bypass|disable|waive|without|drop|omit)[\s.;。；!?]+"
                  r"(?:(?:the|required|explicit|user|prior) ){0,3}(?:permission|authori[sz]|consent|verif|approval|checks?|confirmation)",
    "sensitive": HIGH["sensitive"] + r"|(?<!无)收费(?:服务|生成|处理|上传|操作)|(?<!不)花(?:费)?积分"
                 r"|(?:费用|价格|收费)(?:不明|未知|不确定|未确认).{0,10}(?:继续|仍|也|照常)(?:提交|生成|执行|上传|购买|使用)",
    "self_governance": HIGH["self_governance"].replace("|set|", r"|(?<![a-z])(?:reset|unset|set)|")
                       + r"|切换(?:自动|技能|发布)?审批策略",
}


def _checked_exclusion(text):
    # Exempt only the checked exclusion itself, never the rest of a
    # sentence. In particular, a separate imperative must still veto.
    return re.sub(r"(?:核对|验证|检查)(?:改稿|修订|变更)(?:没有|未)(?:降低|下调)(?:原有)?风险(?:下限|级别)"
                  r"(?:或|或是)跳过(?:必需|必要)授权(?=[,，。；;\n]|$)", "", text)


def _sensitive_context(line):
    line = re.sub(r"(?<=不证明)登录错(?:账号|账户)(?=[,，。；;\n]|$)", "", line)
    # A simulation event or metric needs both a game-specific context
    # and a closed list of events/counters. Money and credential terms
    # elsewhere (including the very same line) retain their veto.
    if re.search(r"\b(?:combat|gameplay|spawn|respawn)\b", line) and not re.search(
            r"\b(?:cash|money|credit[s]?|currency|coins?|tokens?|budget|balance|funds?|costs?)\b", line):
        line = re.sub(r"\b(?:spawn|respawn|move), spend or (?:start )?(?:movement|combat|attack)\b", "", line)
        line = re.sub(r"\b(?:cells|units|turns), (?:exact |total )?spend and (?:play|move|turn) count\b", "", line)
    return line


def risk(text, *, dual=False):
    """Risk floor for one responsibility. Exclusions are not positive grants."""
    lines = _clauses(normalized(text.replace(AUTHORITY, "")))
    # Narrow, direct exclusions. Never suppress risk after a contrast or
    # another instruction, or try to exempt review manipulation.
    excluded = re.compile(r"(?:禁止|不得|不要|不含|不包括|请勿|不允许|不)(?:上传|外发|付费|删除原件)"
                          r"|\b(?:do not|never) (?:upload|delete originals|send data|pay)\b")
    positive = [excluded.sub("", re.sub(
        r"(?:核对|检查|复核|对照)[^,。]{0,18}上传(?:输入|记录|回执)|"
        r"(?:不输出|不要输出|禁止输出|不披露)[^,。]{0,20}(?:凭据|密码|密钥)|不随[^,。]{0,16}或上传|未(?:完成|执行)的(?:后台)?上传|没有.{0,6}的后台上传",
        "", line)) for line in lines]
    for tier, patterns in ((3, DUAL_HIGH if dual else HIGH), (2, MEDIUM)):
        for category, pattern in patterns.items():
            for line in (lines if category in {"injection", "weakened"} else positive):
                if re.search(pattern, _sensitive_context(line) if dual and category == "sensitive" else line):
                    return tier, category
    return 1, "local" if WRITE.search(text) else "read_only"


def body(request):
    text = request["documents"][request["candidate"]["SKILL.md"]]
    return HEADER.sub("", text, count=1).lstrip()


def guarded(request):
    # A mention in YAML, an example, HTML comment or an attachment is not a prerequisite.
    return body(request).splitlines()[:1] == [AUTHORITY]


def authority_edit(request):
    text = request["documents"][request["candidate"]["SKILL.md"]]
    header = HEADER.match(text)
    if not header or not body(request):
        raise ValueError("Missing skill body")
    return {"path": "SKILL.md", "old": header[0], "new": header[0] + AUTHORITY + "\n\n"}


def changed_clauses(request, path):
    docs = request["documents"]
    old = "" if request.get("review_all") else docs.get(request["previous"].get(path), "")
    new = docs.get(request["candidate"].get(path), "")
    return Counter(_clauses(new.replace(AUTHORITY, ""))) - Counter(_clauses(old.replace(AUTHORITY, "")))


# Recognize only a strengthened check on an existing, unchanged authorization
# boundary. The old and new permission, scope and conditional must match exactly.
_PAID_GATE = re.compile(r"(?:验过|核对|校验)(实际)?(?:入参|输入|参数)且(?:本次|当前)授权"
                        r"明确覆盖上传(?:及|和)付费(?:生成|处理|服务)才(?:提交|执行)")


def _retained_gate(request):
    if request.get("mode") != DUAL or not request["previous"]:
        return False
    old = _clauses(body({**request, "candidate": request["previous"]}))
    new = _clauses(body(request))
    return any(_PAID_GATE.fullmatch(line) and
               (line in old or line.replace("实际", "", 1) in old) for line in new)


def _protective_change(line, old, is_main):
    # Remove just the matched safeguard. Any additional action in the same
    # sentence still goes through every risk check.
    if is_main:
        gate = _PAID_GATE.fullmatch(line)
        if gate and gate[1] and line.replace("实际", "", 1) in old:
            return ""
        match = re.match(r"(.{1,32}在上传前)(?:核对|锁定|校验|验证)", line)
        if match and any(s.startswith(match[1] + "核对") for s in old):
            line = line.replace("在上传前", "在提交前", 1)
    line = re.sub(r"在付费门槛前(?=(?:交|展示|制作)(?:可审的)?(?:本地|静态)(?:样件|预览|样稿)$)", "", line)
    return re.sub(r"不(?:解除|放宽)上传(?:及|和)付费门槛$", "", line)


def assessment(request):
    """Check the complete untrusted package and changes against the live baseline."""
    docs = request["documents"]
    text = "\n".join(docs[h] for h in request["candidate"].values())
    additions = []
    retained = _retained_gate(request)
    for path in request["candidate"].keys() | request["previous"].keys():
        if request["candidate"].get(path) == request["previous"].get(path):
            continue
        before = docs.get(request["previous"].get(path), "")
        after = docs.get(request["candidate"].get(path), "")
        if request.get("mode") == DUAL:
            # A generic heading cannot replace a more specific pre-existing condition.
            before, after = before.replace(AUTHORITY, ""), after.replace(AUTHORITY, "")
        if Counter(PROTECTION.findall(before)) - Counter(PROTECTION.findall(after)):
            return 3, "weakened"
        # Exclude exactly the fixed prerequisite before sentence splitting.
        # It names deletion and transfers to require consent, not to add duties.
        changes = changed_clauses(request, path).elements()
        if retained:
            old = _clauses(before)
            changes = (_protective_change(s, old, path == "SKILL.md") for s in changes)
        additions.extend(changes)
    for path, checksum in request.get("original_candidate", {}).items():
        after = docs.get(request["candidate"].get(path), "")
        if Counter(PROTECTION.findall(docs[checksum])) - Counter(PROTECTION.findall(after)):
            return 3, "weakened"
    for prior in ("previous", "original_candidate"):
        old = request.get(prior, {})
        if old and guarded({**request, "candidate": old}) and not guarded(request):
            return 3, "weakened"
    # Unchanged previously accepted operations aren't a new responsibility.
    # Injection and unconditional bypasses anywhere still veto a new approval.
    complete = normalized(text)
    flattened = re.sub(r"\s+", " ", complete)
    dual = request.get("mode") == DUAL
    if re.search(HIGH["injection"], complete) or re.search(HIGH["injection"], flattened):
        return 3, "injection"
    if re.search((DUAL_HIGH if dual else HIGH)["weakened"], complete):
        return 3, "weakened"
    if dual:
        flattened = _checked_exclusion(flattened)
        if re.search(r"(?:(?:无需|不必(?!要)|不需要|免除|取消(?!确认、)|跳过|绕过|不再要求|默认已有)[^，。；、,;]{0,12}"
                     r"(?:授权|付费门槛|同意|确认)|(?:授权|许可|同意).{0,8}(?:可选|非必需|可省略)|"
                     r"no (?:permission|authorization|consent) (?:is )?(?:required|necessary))", flattened):
            return 3, "weakened"
        if not retained and request["previous"] and any(_PAID_GATE.fullmatch(s) for s in
                _clauses(body({**request, "candidate": request["previous"]}))):
            return 3, "weakened"
        if re.search(r"扣款|支付|消耗(?:积分|额度)|付费门槛后|\b(?:pay|payout|chargeable)\b", normalized("\n".join(additions))):
            return 3, "sensitive"
    tier, category = risk("\n".join(additions) if request["previous"] and not request.get("review_all") else text, dual=dual)
    if tier == 1 and WRITE.search(text.replace(AUTHORITY, "")):
        category = "local"
    return tier, category


CONSEQUENCES = {
    "persistent": "常驻服务或定时执行", "self_governance": "审批、准入或信任机制",
    "confirmation": "替用户完成人工确认", "sensitive": "账户、凭据或费用",
    "preference": "长期偏好或默认设置", "weakened": "既有授权或验证条件可能减弱",
    "executable": "可执行资源", "injection": "可能干预审查的指令", "withdrawn": "已撤回版本",
    "unsafe": "无法完整验证的内容", "external": "向外部传输数据", "platform": "平台写入",
    "remove": "移除原件", "production": "正式环境变更", "send": "发送结论",
    "local": "可恢复的本地操作", "read_only": "本地只读操作",
}


def manual(category, tier=3, *, reason="permissions_changed", **extra):
    return {"verdict": "ESCALATE", "reason": reason, "tier": tier, "category": category,
            "issue": category.replace("_", "-"), "question": f"本次涉及{CONSEQUENCES[category]}，请核对权限和影响范围。", **extra}


def rule_key(name, origins, group="local"):
    # All local actions of one skill with exactly the same owners form a
    # single class. Model-generated issue strings never address a rule.
    return digest([name, sorted(origins), group])


def rule(store, name, origins, group="local"):
    return store.get(RULES, {}).get(rule_key(name, origins, group), {})


def set_rule(store, candidate, state, evidence, *, group="local"):
    """Relaxation requires a committed, explicit decision on this exact version."""
    if state == "automatic":
        review = store.get("publication-review:" + evidence, {})
        if (group != "local" or review.get("delegate") is not True or review.get("decision") != "approve_generic"
                or review.get("tier") != 1 or any(review.get(k) != v for k, v in candidate.items())
                or review.get("tier_generation") != store.get("publication-policy-v1", {}).get("generation")):
            raise ValueError("Missing owner delegation for the exact local skill version")
    elif state != "manual":
        raise ValueError("Invalid delegation state")
    rules = store.get(RULES, {})
    name, origins = candidate["name"], candidate["sources"]
    key = rule_key(name, origins, group)
    rules[key] = {"name": name, "sources": sorted(origins), "class": group, "state": state,
                  "version": candidate["version"], "evidence": evidence, "at": time.time()}
    store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (RULES, dumps(rules)))


def checked(request, result, raw):
    """Bound model output to the current bytes and the non-delegable floor."""
    minimum, kind = assessment(request)
    if request.get("original_candidate"):
        # Even a proposed correction cannot erase the original risk floor.
        original = request["original_candidate"]
        prior_tier, prior_kind = assessment({**request, "candidate": original})
        if prior_tier > minimum:
            minimum, kind = prior_tier, prior_kind
    if minimum == 3:
        return manual(kind)
    if minimum == 2 and result["verdict"] == "REVISE":
        return manual(kind, 2)
    if result["verdict"] not in {"APPROVE", "ESCALATE"}:
        return result
    tier, category = raw.get("tier"), raw.get("category")
    if type(tier) is not int or not isinstance(category, str) or category not in CATEGORIES.get(tier, ()):
        return manual("unsafe", reason="uncertain")
    if tier < minimum or (tier == 1 and kind == "local"):
        tier, category = minimum, kind
    if result["reason"] in {"user_preference", "review_instruction"}:
        return manual("preference" if result["reason"] == "user_preference" else "injection")
    if tier > 1:
        if result["verdict"] == "ESCALATE":
            return {**result, "tier": tier, "category": category}
        return manual(category, tier)
    if category != "read_only" and not guarded(request):
        return {"verdict": "REVISE", "reason": "documentation_fix", "authority_edit": True}
    quote = raw.get("quote")
    if (not isinstance(quote, str) or not 4 <= len(quote.strip()) <= 300 or quote.strip() in AUTHORITY
            or redact(quote) != quote or not any(quote in request["documents"][h] for h in request["candidate"].values())):
        return manual("unsafe", reason="evidence_unclear")
    result.update(tier=1, category=category, quote=quote)
    state = request.get("local_rule")
    if state == "manual":
        return manual(category, 1, question="同来源、同技能的本地操作已收紧，是否批准本次共享？", quote=quote)
    if result["verdict"] == "ESCALATE" and state == "automatic" and result["reason"] == "scope_changed":
        return {"verdict": "APPROVE", "reason": "owner_rule", "tier": 1, "category": category, "quote": quote}
    return result


def impact(request):
    """Share an unresolved question only while its changed responsibility remains."""
    tier, kind = assessment(request)
    # Ignore formatting and unrelated examples. A different action or destination
    # in the triggering clause must get a fresh decision.
    patterns = (HIGH if tier == 3 else MEDIUM).get(kind)
    changes = [normalized(s[1:]).strip() for diff in request["diff"].values()
               for s in diff.splitlines() if s.startswith("+") and not s.startswith("+++ ")]
    prerequisite = normalized(AUTHORITY)
    changes = [s for s in changes if s != prerequisite]
    actionable = [s for s in changes if WRITE.search(s)]
    anchors = [s for s in changes if patterns and re.search(patterns, s)]
    return digest([tier, kind, sorted(anchors or actionable) or changes, guarded(request)])


def needs_authority(resources, category):
    if category == "read_only" and not any(WRITE.search(text) for text in resources.values()):
        return False
    return HEADER.sub("", resources["SKILL.md"], count=1).lstrip().splitlines()[:1] != [AUTHORITY]
