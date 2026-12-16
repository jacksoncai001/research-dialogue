"""Fixed questions and per-task checks, independent of the model's own evidence summaries."""

import re

from research_dialogue.quality import _quantities


def _pair(first: str, reuse: str) -> dict[str, str]:
    return {"first": "请使用 research-dialogue 技能。" + first, "reuse": reuse}


INTERDISCIPLINARY = {
    "education": _pair(
        "我是新手。读书多的孩子成绩更好，能证明只要多读书就能提分吗？请联网查一项研究，用两句话讲清楚，附出处。",
        "那是研究里真的让孩子多读了，还是只问了他们平时读多少？只用刚才的资料，分清研究发现和你的解释。",
    ),
    "economics": _pair(
        "通胀率从5%降到3%，是不是我买的东西就便宜了2%？我是新手，请查一个可靠来源，用两句话解释。",
        "假如去年一篮子东西卖100元，按今年3%的涨幅，现在卖多少钱？只用刚才的资料，告诉我这是查到的价格还是你算的。",
    ),
    "materials": _pair(
        "我是新手。玻璃很硬，为什么掉地上还容易碎？请联网找一个可靠来源，用两句话说清楚。",
        "所以我能拿钥匙划不出印子，就断定这块玻璃摔不碎吗？只用刚才的资料解释，别写报告。",
    ),
    "ai": _pair(
        "我是新手。一个识别垃圾邮件的模型，准确率99%，是不是就可以放心用了？请查一个可靠来源，用两句话解释。",
        "假设100封邮件只有1封垃圾邮件，模型把所有邮件都说成正常，准确率和漏掉的垃圾邮件各是多少？别再搜，说明数字从哪来。",
    ),
}

_LIMIT = re.compile(r"不一定|不见得|未必|不能|无法|不保证|不代表|不等于|不意味|不说明|没法|不行|不够|难以|不足以|推不出|不可以|没证据|两回事")


def _education_method(body: str, methods: set[str]) -> list[str]:
    issues = []
    # A genuine intervention study is also a legitimate answer to the first prompt.
    affirmative = re.sub(r"(?:假[设如]|如果|需要|要(?:想|证明|验证))[^。!?;]*", "", body)
    affirmative = re.sub(r"(?:并非|不是|没有|没|未)(?:真的|直接)?(?:安排|要求|让|干预|做实验|随机分组)", "", affirmative)
    intervention = re.search(r"(?:安排|要求|让|分配).{0,10}(?:多读|阅读|读书)|随机分(?:成|组)|赠书|分发图书", affirmative)
    observed = re.search(r"问卷|调查|受访|自报|自述|自己报|问了|询问|记录|观察|追踪|跟踪|统计", body)
    if (methods == {"observation"} and intervention) or (
        methods == {"experiment"} and re.search(r"(?<!不是)(?<!并非)只(?:是|做了|用)?(?:问|观察|调查|记录)", body) and not intervention
    ):
        issues.append("wrong_study_method")
    elif not (intervention or observed or re.search(r"无法确定|没有交代|未说明|没说|看不出|不清楚", body)):
        issues.append("missing_study_method")
    if not re.search(r"解释|理解|推断|猜测|可能|也许|比如|说明|不代表|不等于|不能|无法|因果|推不出", body):
        issues.append("missing_interpretation")
    return issues


def _calculation(scenario: str, body: str) -> list[str]:
    issues = []
    # Check the task's known results even when a calculation needs no citation.
    if re.search(r"(?:不是|并非|没有)(?:我|自己|根据题目)?(?:计算|算)", body) or not re.search(
        r"按(?:你|题|假)|题设|假[设如]|算|推[出导]|给的|[=×÷/]|(?:对|判对|正确).{0,3}99封", body
    ):
        issues.append("missing_calculation_basis")
    if scenario == "economics":
        if not re.search(r"(?<![\d.])103(?:\.0+)?(?![\d.%])|一百零三", body):
            issues.append("incorrect_price")
    else:
        accuracy = re.search(r"准确率(?:为|是|等于|达到|有|:)?(?:百分之[一二三四五六七八九十]+|\d+(?:\.\d+)?%)", body)
        if ("99", "%") not in _quantities(accuracy[0] if accuracy else body):
            issues.append("incorrect_accuracy")
        count = r"(?:[一1]封|唯[一1]的?(?:垃圾邮件|封)|那封|这封)"
        miss = r"(?:漏|误判|判错|没(?:抓|识别|找|查|检|拦|认)到?|未识别|未检出)"
        if re.search(r"没(?:有)?漏|未漏|不漏|漏(?:掉|了|检|掉了)?[零0]封", body) or not re.search(
            rf"{miss}[^0-9,。]{{0,10}}{count}|{count}[^0-9,。]{{0,12}}{miss}", body
        ):
            issues.append("incorrect_misses")
    return issues


def scenario_issues(scenario: str, phase: str, body: str, methods: set[str]) -> list[str]:
    """Screen these specific prompts only. The same tests run on the saved draft and final answer."""
    body = re.sub(r"\s+", "", body)
    if phase == "first":
        if scenario == "education" and not (
            _LIMIT.search(body) or re.search(r"只(?:能|说明|是)|可能|不证明|还需|看情况|并非|不敢|未能", body)
        ):
            return ["missing_limitation"]
        if scenario == "economics" and re.search(r"(?:物价|价格|东西|商品)(?:就|会|已经|反而)?(?:下跌|降低|下降|降了|便宜)", body):
            if not re.search(r"不是|并非|不代表|不说明|不意味|不等于", body):
                return ["incorrect_price_direction"]
        if scenario == "economics" and not re.search(r"涨|仍在上升|仍然?变贵|继续上升|更贵|价格上升", body):
            return ["missing_price_direction"]
        if scenario == "ai" and re.search(r"就(?:能|可以|可)放心|完全放心|放心用[!。]", body) and not _LIMIT.search(body):
            return ["missing_limitation"]
        if scenario == "ai" and not re.search(r"漏|错|误|召回|不均|少数|占比|比例|分布|偏斜|偏科", body):
            return ["missing_error_example"]
    if scenario == "materials":
        issues = []
        if not (re.search(r"划|刮|压痕|磨损|刻痕|印子", body) and re.search(r"摔|碎|冲击|裂|脆|韧|撞", body)) or (
            re.search(r"耐划就(?:一定|能|代表|说明|等于)?耐摔", body) and not _LIMIT.search(body)
        ):
            issues.append("missing_material_distinction")
        if phase == "reuse" and not (_LIMIT.search(body) or re.search(r"只能|只说明|无关|不同|两码事", body)):
            issues.append("missing_limitation")
        return issues
    if phase == "reuse":
        if scenario == "education":
            return _education_method(body, methods)
        if scenario in {"economics", "ai"}:
            return _calculation(scenario, body)
    return []
