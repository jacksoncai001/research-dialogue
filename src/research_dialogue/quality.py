"""Advisory checks shared by the dialogue and CI. They cannot establish factual truth."""

import re
import unicodedata
from decimal import Decimal


_SOURCE_LINE = re.compile(
    r"(^|[。!?.])[ #]*(?:依据|来源|参考(?:资料|文献)?|sources?|references?) *(?::(.*))?$", re.I | re.M,
)


def _body(answer: str) -> tuple[str, str]:
    # Do not let DOI numbers, page locators, or stand-alone references inflate prose metrics.
    text = unicodedata.normalize("NFKC", answer).replace("**", "")
    # A source line can also contain claims. Check those separately from the length of the requested answer.
    notes = "\n".join(m[2] for m in _SOURCE_LINE.finditer(text) if m[2])
    notes = re.sub(r"\[[^\]\n]*\]\(https?://[^)\n]+\)|https?://[^\s。]+", "", notes)
    text = _SOURCE_LINE.sub(r"\1", text)
    text = re.sub(r"(?m)^\s*(?:[-*]|\d+[.)、])\s+", "", text)
    text = re.sub(r"(?m)(^|[。!?.]) *\(?\[[^\]\n]*\]\(https?://[^)\n]+\)\)?[。.]? *$", r"\1", text)
    text = re.sub(r"\[([^\]\n]+)\]\([^\n)]+\)", r"\1", text)
    text = re.sub(r"https?://[^\s。]+|\[(?:web-)?\d+\]", "", text)
    return text.strip(), notes.strip()


def _sentence_limit(question: str, brief: bool) -> int | None:
    custom = re.search(r"([一二两三四五]|\d{1,2})\s*句", question)
    if custom:
        value = custom[1]
        return int(value) if value.isdigit() else {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}[value]
    custom = re.search(r"\b(a|one|two|three|four|five|\d{1,2})\s+sentences?\b", question, re.I)
    if custom:
        value = custom[1].lower()
        return int(value) if value.isdigit() else {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}[value]
    if brief or re.search(r"几句|简短|简单说|简明|简要|brief(?:ly)?\b|few sentences", question, re.I):
        return 3
    return None


def _sentences(text: str) -> list[str]:
    text = re.sub(r"\b(?:e\.g|i\.e|et al|fig|dr|pp?)\.", "", text, flags=re.I)
    parts = re.split(r"[。!?…\n]+|\.(?!\d)", text)
    return [p.strip() for p in parts if re.search(r"\w", p)]


def _long(sentence: str) -> bool:
    if re.search(r"[\u3400-\u9fff]", sentence):
        return len(re.sub(r"\s", "", sentence)) > 60
    return len(sentence.split()) > 30


def _jargon(text: str) -> bool:
    terms = r"潜热|显热|热焓|传热系数|置信区间|过拟合|(?:\b|(?<=[\u3400-\u9fff]))[A-Z]{2,6}(?![A-Za-z])"
    seen = {"PDF", "DOI", "URL", "AI", "ID", "PC", "USB", "LED", "CPU", "DNA"}
    for match in re.finditer(terms, text):
        if match[0] in seen:
            continue
        seen.add(match[0])
        suffix = text[match.end():].lstrip(" ,")
        if (text[:match.start()].endswith("(") and suffix.startswith(")")) or re.match(
            r"\(|即|就是|是指|指的是|意思是|简单说|比如|也就是|(?:is|means|stands for)\b", suffix, re.I
        ):
            continue
        return True
    return False


# Only flag explicit predicates. The surroundings can release heat as the ice absorbs it.
_MELT_FREEZE = r"熔化|融化|凝固|结冰|\b(?:melting|freezing|solidification)\b"
_TEXTURE = r"变[软硬]|软化|硬化|\b(?:softening|hardening|getting (?:softer|harder))\b"
_TEXTURE_DEFINITION = re.compile(
    rf"(?:{_MELT_FREEZE})(?:(?:就|只)?(?:是指|是|指|叫)(?:因?[吸放]热而?|从[软硬])?"
    rf"|\s+(?:just )?(?:means|is)\s+(?:just )?)(?:{_TEXTURE})"
    rf"|(?:{_TEXTURE})(?:就|也)?(?:叫|是|意味着)(?:{_MELT_FREEZE})", re.I,
)
_GAIN = r"熔化|融化|蒸发|汽化"
_LOSS = r"凝固|结冰|冷凝|凝结|液化"
_TAKE = r"吸热|吸收热|吸走热"
_GIVE = r"放热|放出热|释放热"
_LINK_ZH = r"(?:时|后|会|也|是|要|需要|过程|中|向外|通常|,|:|\s){0,8}"
_LINK_EN = r"(?:\s+(?:is a process that|is|and|will))?\s+"
_HEAT_ERRORS = re.compile(
    rf"(?:{_GAIN}){_LINK_ZH}(?:{_GIVE})|(?:{_LOSS}){_LINK_ZH}(?:{_TAKE})"
    # Avoid reading the middle of 熔化吸热凝固放热 as 吸热凝固.
    rf"|(?<!{_GAIN})(?:{_TAKE})(?:后|而|才|并)?(?:{_LOSS})"
    rf"|(?<!{_LOSS})(?:{_GIVE})(?:后|而|才|并)?(?:{_GAIN})"
    rf"|\b(?:melts?|melting|evaporates?|evaporation|vaporization){_LINK_EN}"
    r"(?:releases? heat|gives? off heat|exothermic)\b"
    rf"|\b(?:freezes?|freezing|solidification|condensation|condenses?){_LINK_EN}"
    r"(?:absorbs? heat|takes? in heat|endothermic)\b", re.I,
)


def _asserts(pattern: re.Pattern, text: str) -> bool:
    for match in pattern.finditer(text):
        before = text[max(0, match.start() - 16):match.start()].rstrip(' “"‘\'')
        after = text[match.end():match.end() + 20].lstrip(' ”"’\'')
        if re.search(r"(?:不(?:只)?是|并非|不能说|不代表|不等于|\bnot(?: just)?)$", before, re.I):
            continue
        if re.match(r"(?:的说法)?(?:是)?(?:错|不对|不准确)|is (?:false|wrong)|还是|or\b|[?]", after, re.I):
            continue
        return True
    return False


_VOLUME = r"(?:体积|容积|占(?:用|据)?的(?:地方|空间)|占用空间)"
_ENERGY = r"(?:热量|能量|放出来的热|存下的热)"
_ARITHMETIC = r"(?:直接)?(?:加上|减去|大于|小于|超过|[+\-<>])(?:损失的|得到的|占用的)?"
_MIXED_UNITS = re.compile(
    rf"{_VOLUME}{_ARITHMETIC}{_ENERGY}|{_ENERGY}{_ARITHMETIC}{_VOLUME}"
    rf"|{_VOLUME}(?:和|与)[^,。!?\n]{{0,12}}{_ENERGY},?(?:合计|加起来|就)?(?:超过|大于|小于|相加|之和)"
)


def concept_guidance(question: str, text: str, issues: list[str] | None = None) -> str:
    """Check concept wording only, without needing to re-read source documents on resume."""
    if issues is None:
        issues = []
    chinese = re.search(r"[\u3400-\u9fff]", question)
    hints = []
    if any(_asserts(_MIXED_UNITS, part) for part in re.split(r"[。!?;\n]", text)
           if not re.search(r"不能|不可|不该|不能直接|无法|不应|不要|不可以|并非", part)):
        issues.append("incompatible_quantities")
        hints.append("把占用体积和热量分开解释。要比较得失，先换成同一种物理量。" if chinese else
                     "Explain displaced volume and heat separately. Compare only quantities with compatible units.")
    texture_only = (
        re.search(_MELT_FREEZE, question, re.I) and _asserts(re.compile(_TEXTURE, re.I), text)
        and not re.search(rf"{_MELT_FREEZE}|液体|液态|化成水|化为水|\bliquid\b", text, re.I)
    )
    if texture_only or _asserts(_TEXTURE_DEFINITION, text):
        issues.append("misleading_phase_analogy")
        hints.append("用物态变化解释。熔化是固体变成液体，凝固是液体变成固体。软硬变化不能定义物态。" if chinese else
                     "Describe melting as solid to liquid and freezing as liquid to solid. Texture alone is insufficient.")
    if _asserts(_HEAT_ERRORS, text):
        issues.append("incorrect_heat_direction")
        hints.append("核对材料本身的热量变化。熔化和蒸发吸热，凝固和冷凝放热。" if chinese else
                     "Check the material's heat flow. Melting and evaporation absorb heat. Freezing and condensation release heat.")
    return " ".join(hints)


# Match methods, not subject names. A model, a score or a percentage alone says little about the design.
_EXPERIMENT = r"(?<!模拟)(?<!仿真)(?<!数值)(?<!思想)实验"
_METHODS = {
    "simulation": r"仿真|数值(?:模拟|实验)|计算机模拟|模拟(?:实验|研究|分析|预测|结果|显示|表明|了)|"
                  r"(?<![a-z])cfd(?![a-z])|\b(?:simulat(?:ed|ion|ions)|computational fluid dynamics)\b",
    "experiment": rf"{_EXPERIMENT}|随机对照|现场试验|实测|"
                  r"\b(?<!simulation )(?<!numerical )(?<!thought )experiments?\b|"
                  r"\b(?:randomi[sz]ed (?:controlled )?trials?|experimental study|field trials?)\b",
    "observation": r"观察性?(?:纵向|追踪|跟踪)?(?:研究|分析|数据)|队列研究|横断面|病例对照|问卷调查|相关性研究|"
                   r"\b(?:observational|cohort|cross-sectional|case-control|correlational|survey)\b",
    "benchmark": r"基准(?:测试|评测|评估|数据集|分数)|测试集|跑分|\b(?:benchmarks?|benchmarking|test sets?)\b",
    "review": r"综述|荟萃分析|元分析|系统回顾|\b(?:(?:systematic|literature|scoping) review|meta-analysis)\b",
    "theory": r"理论(?:分析|推导|研究)|数学证明|\b(?:theoretical (?:analysis|study)|analytical proof)\b",
}


_NEGATED_METHOD = re.compile(
    r"(?:不是|并非|而非|不属于|未说明是否|未|没有|缺少|尚需)(?:进行|开展|做过|做|采用)?(?:了)?"
    r"(?:随机(?:对照)?(?:实验|试验|分组)|实测|实验|(?:计算机|数值)?模拟|仿真|观察性研究|问卷调查|基准测试)|"
    r"\b(?:no|not|without|rather than)(?: run| conduct| perform)?(?: an?)? "
    r"(?:(?:randomi[sz]ed (?:controlled )?)?(?:experiments?|trials?)|simulations?|observational stud(?:y|ies))\b", re.I,
)


def infer_study_type(source: dict) -> str:
    """Prefer identifiable methods in source text over a supplied label. Keep mixed designs unresolved."""
    text = f"{source.get('title') or ''}\n{source.get('excerpt') or source.get('finding') or ''}"
    text, negated = _NEGATED_METHOD.subn(" ", text)
    methods = {key for key, pattern in _METHODS.items() if re.search(pattern, text, re.I)}
    if "review" in methods:  # A review of trials is a synthesis, even if its title names their design.
        return "review"
    if methods:
        return next(iter(methods)) if len(methods) == 1 else "unknown"
    label = source.get("study_type")
    if not negated and isinstance(label, str) and label in _METHODS:
        return label
    if re.search(r"呈(?:正|负)?相关|显著相关|相关性|\b(?:correlated|correlation|associated with)\b", text, re.I):
        return "observation"
    return "unknown"


_MEASURED = re.compile(
    rf"实测|(?<!预)测得|测出了?|现场测量|{_EXPERIMENT}(?:表明|证明|发现|显示|验证|证实|数据|结果)|"
    r"\b(?:measured|field measurements?|experimental (?:results|data)|experimentally (?:confirmed|verified))\b", re.I,
)
_CAUSAL = re.compile(
    r"导致|造成|引起|因果关系|因果效应|(?:使|让|直接|一定能|必然会).{0,10}(?:增加|减少|提高|降低|变差|变好|提分)|"
    r"\b(?:causes?|caused|leads? to|results? in|causation|causal (?:effect|link|relationship))\b", re.I,
)
_UNIVERSAL = re.compile(
    r"(?:所有|任何|全部|任意|各种)(?:的)?(?:任务|场景|问题|情况|应用|数据集)|"
    r"\b(?:all|any|every) (?:tasks?|applications?|settings?|situations?|datasets?|cases?)\b", re.I,
)
_BOUNDED_BENCHMARK = re.compile(
    r"(?:测试|基准|评测|数据集|测过)(?:中|里)?的?所有|"
    r"\b(?:tasks? (?:in|on) (?:this|the) (?:benchmark|test)|all (?:tested|evaluated) tasks)\b", re.I,
)
_QUALIFIED = re.compile(
    r"不是|不说明|无从|缺乏|缺少|是否|可能|有待|还要|需要|尚待|(?:需|待|未|未做|未进行)实测|吗\s*$|"
    r"\b(?:may|might|could|needs?|needed|requires?|required|whether|no (?:field )?measurements?)\b", re.I,
)
_LIMITS = {
    "simulation": (_MEASURED, "simulation_as_measurement",
                   "写清这是模拟预测，说明计算条件。要称为实测，请补充对应的测量记录。",
                   "Label the simulation and its assumptions. Cite actual measurements for measured results."),
    "observation": (_CAUSAL, "correlation_as_causation",
                    "说明观察到的是相关性，举出一种其他可能的解释。要判断因果，还需排除这些解释。",
                    "Describe the observed association and a possible alternative explanation before inferring cause."),
    "benchmark": (_UNIVERSAL, "benchmark_overreach",
                  "把结论限定在测过的任务和数据集上。想判断实际效果，可用自己的任务复测。",
                  "Limit the comparison to the tested tasks and datasets. Check it on your own task."),
}


def _evidence_guidance(question: str, clauses: list[str], sources: list[dict], issues: list[str]) -> str:
    methods = {infer_study_type(source) for source in sources}
    if len(methods) != 1:
        return ""  # Mixed sources need claim-to-source attribution.
    method, = methods
    if method not in _LIMITS:
        return ""
    predicate, issue, zh, en = _LIMITS[method]
    for clause in clauses:
        if _QUALIFIED.search(clause) or (method == "benchmark" and _BOUNDED_BENCHMARK.search(clause)):
            continue
        if _asserts(predicate, clause):
            issues.append(issue)
            return zh if re.search(r"[\u3400-\u9fff]", question) else en
    return ""


# Quantities only. Bare years, figure numbers, page numbers, and list labels are not measurements.
_QUANTITY = re.compile(
    r"(?<![a-z0-9.])(?P<pct>百分之)?([+-]?\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]{1,10})"
    r"(多)?(?(pct)|\s*(%|°\s*C|摄氏度|度电|度|毫升|升|千克|公斤|克|秒|分钟|小时|千瓦时|千瓦|瓦|米|厘米|毫米|倍|"
    r"个百分点|百分点|(?:个\s*)?标准差|(?:SDs?|standard\s+deviations?)(?![a-z])|个|颗|次|天|元(?![一二三四五\d]次|方程|函数|论|组|素|变量)|封|"
    r"(?:percentage points?|percent|lit(?:er|re)s?|mL|L|kg|g|cm|mm|m|kWh|kW|W|s|min|h|hours?|minutes?|times?|days?)(?![a-z])))",
    re.I,
)
_UNITS = {
    "percent": "%", "摄氏度": "°c", "度": "°c", "度电": "kwh", "毫升": "ml", "升": "l", "千克": "kg", "公斤": "kg", "克": "g",
    "秒": "s", "分钟": "min", "小时": "h", "千瓦时": "kwh", "千瓦": "kw", "瓦": "w", "米": "m",
    "厘米": "cm", "毫米": "mm", "倍": "times", "天": "days", "颗": "个",
    **dict.fromkeys(("liter", "liters", "litre", "litres"), "l"),
    **dict.fromkeys(("个百分点", "百分点", "percentagepoint", "percentagepoints"), "pp"),
    **dict.fromkeys(("个标准差", "标准差", "sds", "standarddeviation", "standarddeviations"), "sd"),
    **dict.fromkeys(("hour", "hours"), "h"), **dict.fromkeys(("minute", "minutes"), "min"),
}


def _number(value: str) -> str:
    if value[0] in "+-" or value[0].isdigit():
        return value.rstrip("0").rstrip(".") if "." in value else value
    total = digit = 0
    for char in value.replace("两", "二"):
        n = int(unicodedata.numeric(char))
        if n >= 10:
            total += (digit or 1) * n
            digit = 0
        else:
            digit = 10 * digit + n
    return str(total + digit)


def _quantities(text: str) -> dict[tuple[str, str], str]:
    result = {}
    for match in _QUANTITY.finditer(unicodedata.normalize("NFKC", text)):
        pct, value, more, unit = match.groups()
        if value == "一" and unit in {"次", "个", "颗", "天", "度"}:
            continue  # Common uses such as 再试一次 and 举一个例子.
        unit = "%" if pct else re.sub(r"\s+", "", unit).lower()
        result[_number(value) + (more or ""), _UNITS.get(unit, unit)] = match[0]
    return result


def _supported(key: tuple[str, str], evidence: set[tuple[str, str]]) -> bool:
    value, unit = key
    if key in evidence or not value.endswith("多"):
        return key in evidence
    # An observed 56 °C supports 五十多度, but the reverse would invent precision.
    base = float(value[:-1])
    step = 10 ** min(3, len(value[:-1]) - len(value[:-1].rstrip("0")))
    return any(u == unit and not n.endswith("多") and base < float(n) < base + step for n, u in evidence)


_UNCERTAIN = re.compile(
    r"不一定|不能|无法|不保证|不足以|不代表|不意味着|不等于|尚未|没有|没读|未读|未核|未能|未必|"
    r"查不到|不知道|仍需|待核|不确定|未确认|难以|仅有题录|只有题录|并非|没法|尚无|不可断言|没看到|未查看|"
    r"\b(?:not|cannot|unknown|unavailable|insufficient|no evidence|no data|uncertain)\b|n't\b", re.I,
)
_FULL_TEXT = re.compile(
    r"(?:已读|读过|查看|核对|核实|查阅|阅读|根据|见于).{0,8}(?:全文|原文)|"
    r"(?:全文|原文)(?:明确|中)?(?:证明|显示|指出|表明|确认|记录|给出)|"
    r"第\s*\d+\s*页|[图表]\s*\d+|\b(?:full[ -]text|(?:page|fig(?:ure)?|table|p)\.?\s*\d+)", re.I,
)
_PROJECTION = re.compile(
    r"一定(?:能|会|可以|有|是)|肯定(?:会|能|可以)|保证(?:会|能|可以)|必然|绝对|适用于所有|"
    r"(?:你家|你的|您家|您的).{0,15}(?:也能|也会|就能|就会|能多|可多|会多|将会)|"
    r"\b(?:always|guarantee[ds]?|definitely|you(?:r \w+)? will|every case)\b", re.I,
)
_EMPIRICAL = re.compile(
    r"实测|(?<!预)测得|实验|试验|论文|文献|调查|统计数据|研究(?:中|发现|显示|表明|指出|报告)|数据(?:显示|表明)|"
    r"实际(?:价格|数据|结果)|查到的|"
    r"\b(?:stud(?:y|ies)|papers?|experiment\w*|survey|measured|observed|reported)\b", re.I,
)
_CALCULATION = re.compile(
    r"假设|假如|如果|给定|按.+算|计算|估算|题设|算例|[×÷=]|"
    r"\b(?:if|given|assum\w*|calculat\w*|suppose)\b", re.I,
)


def _premises(question: str, inputs: dict, facts: list[str]) -> set[tuple[str, str]]:
    """A question may contain both given rates and a proposed result to verify."""
    supplied = {key for key in inputs if key[1] not in {"%", "times"}}
    prefix = re.split(
        r"[,，。?？]\s*(?:是不是|有没有|会不会|能不能|能否|是否|可否|(?:is|are|does|do|will|can|would)\b)",
        question, maxsplit=1, flags=re.I,
    )[0]
    if (prefix != question or _CALCULATION.search(prefix)) and not re.search(
        r"听说|据说|声称|传言|实测|研究|论文|\b(?:reportedly|claimed|heard|study)\b", prefix, re.I,
    ):
        rates = [value for value, unit in _quantities(prefix) if unit == "%" and not value.endswith("多")]
        supplied.update((value, "%") for value in rates)
        # The absolute difference of two supplied percentages is a percentage-point gap, never a percent.
        if len(rates) == 2:
            gap = abs(Decimal(rates[0]) - Decimal(rates[1]))
            supplied.add((_number(format(gap, "f")), "pp"))
    return supplied.difference(_quantities("\n".join(facts)))


def _context_only(text: str, supplied: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """A personal condition or rejected inference is not a measured result."""
    for clause in re.split(r"[。!?;\n]|\.(?!\d)", text):
        personal = re.search(r"家用|我家|你家|您家|你的|您的|自家|用户|题设|假设|your |at home|assum", clause, re.I)
        # Lack of measurements for a user's setup is different from a reported experiment.
        claims = re.sub(r"(?:没有|未见|尚无|缺乏|缺少)(?:对应|直接|相关|针对性)?(?:的)?(?:实测|实验|试验)", "", clause)
        measured = re.search(r"实测|实验|试验|测得|原文|研究|文献|measured|experiment|study", claims, re.I)
        if measured or (not _UNCERTAIN.search(clause) and (not personal or _PROJECTION.search(clause))):
            supplied.difference_update(_quantities(clause))
    return supplied


def assess_answer(
    question: str, answer: str, sources: list[dict], *, brief: bool = False, check_all_numbers: bool = False,
    answer_kind: str = "auto",
) -> dict:
    """Return JSON-safe review hints. No content is rewritten or rejected."""
    body, notes = _body(answer)
    limit = _sentence_limit(question, brief)
    sentences = _sentences(body)
    issues = []
    if limit and len(sentences) > limit:
        issues.append("too_many_sentences")
    if any(_long(sentence) for sentence in sentences):
        issues.append("long_sentence")
    if _jargon(body + "\n" + notes):
        issues.append("jargon")
    guidance = concept_guidance(question, body + "\n" + notes, issues)

    # Examine affirmative clauses separately, so a caveat cannot hide an adjacent guarantee.
    clauses = [
        part for sentence in sentences + _sentences(notes)
        for part in re.split(r";|但(?:是)?|\b(?:but|however)\b", sentence, flags=re.I)
        if part.strip() and not _UNCERTAIN.search(part)
    ]
    usable = [s for s in sources if s.get("basis") in {"pdf", "page", "abstract", "snippet"}]
    evidence_hint = _evidence_guidance(question, clauses, usable, issues)
    # The caller distinguishes arithmetic from research. This exemption does not verify the arithmetic.
    inputs = _quantities(question)
    facts = [c for c in clauses if _asserts(_EMPIRICAL, c) or _PROJECTION.search(c) or _FULL_TEXT.search(c)]
    has_inputs = len(inputs) > 1 or (
        (inputs or re.search(r"\d", question)) and _CALCULATION.search(question + "\n" + body)
    )
    calculation = answer_kind == "calculation" and has_inputs and not facts
    checked = clauses
    if calculation:
        checked = []
    elif has_inputs and answer_kind in {"calculation", "mixed"}:
        checked = [c for c in clauses if c in facts or not _CALCULATION.search(c)]
    quantities = _quantities(body + "\n" + notes if check_all_numbers else "\n".join(checked))
    claims = bool(quantities) or re.search(
        r"实测|结果|表明|证实|证明|发现|试验显示|showed|confirms?|measured|proves?|results", body, re.I,
    )
    definition = re.search(r"什么是|是什么|什么意思|举个例子|what (?:is|does)|define\b", question, re.I)
    catalog = sources and re.search(r"作者|发表|出版|标题|题名|年份|doi\b|author|title|published", question, re.I)
    simple = calculation or (answer_kind == "explanation" and not claims and not facts)
    if not usable and clauses and not simple and (claims or not (definition or catalog)):
        issues.append("metadata_only" if sources else "missing_evidence")
    if not any(s["basis"] in {"pdf", "page"} for s in usable) and any(_FULL_TEXT.search(c) for c in clauses):
        issues.append("fulltext_overclaim")
    if any(_PROJECTION.search(c) for c in clauses):
        issues.append("overgeneralization")

    # An excerpt takes precedence over a summary. A matching number alone never proves causality.
    evidence = set()
    for source in usable:
        evidence.update(_quantities(source.get("excerpt") or source.get("finding") or ""))
    # A user-supplied tank size is input context. A suggested improvement is still a claim.
    if check_all_numbers:
        given = {key for key in inputs if key[1] not in {"%", "times"}}
        supplied = _context_only(body + "\n" + notes, given)
    else:
        supplied = _premises(question, inputs, facts)
    unmatched = [raw for key, raw in quantities.items() if key not in supplied and not _supported(key, evidence)]
    if unmatched:
        issues.append("unsupported_number")
    return {
        "char_count": len(answer), "body_char_count": len(body), "sentence_count": len(sentences),
        "sentence_limit": limit, "issues": issues, "unmatched_numbers": unmatched,
        **({"concept_guidance": guidance} if guidance else {}),
        **({"evidence_guidance": evidence_hint} if evidence_hint else {}),
    }
