"""规则库、场景识别与规则匹配单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.parse import PageText
from app.rules import detect_scenario, load_rules, match_rules
from app.split import split_clauses

FIXTURES = Path(__file__).parent / "fixtures"
VALID_SEVERITIES = {"high", "medium", "low"}
VALID_SCENARIOS = {"租房", "劳动", "保险", "培训贷", "健身/预付", "通用"}


def _clauses(text: str, page_no: int = 1):
    return split_clauses([PageText(page_no=page_no, text=text, source="text")])


def _hit_ids(text: str, scenario: str) -> list[str]:
    rules = load_rules()
    return [h.rule.id for h in match_rules(_clauses(text), scenario=scenario, rules=rules)]


def test_rule_library_schema_and_size():
    rules = load_rules()
    # M2 目标 69 条规则（≥60 门槛）
    assert len(rules) == 69
    ids = [r.id for r in rules]
    assert len(ids) == len(set(ids))
    for r in rules:
        assert r.id and r.title and r.explain and r.fix
        assert r.scenario in VALID_SCENARIOS
        assert r.severity in VALID_SEVERITIES
        assert r.level_raw
        assert r.patterns, f"规则 {r.id} 缺少 patterns"
        assert r.keywords, f"规则 {r.id} 缺少 keywords"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("房屋租赁合同，甲方将房屋出租给乙方。", "租房"),
        ("劳动合同，试用期与竞业限制条款。", "劳动"),
        ("人身保险合同，免责条款与免赔额。", "保险"),
        ("本协议一式两份，双方签字生效。", "通用"),
    ],
)
def test_detect_scenario(text, expected):
    assert detect_scenario(_clauses(text)) == expected


def test_rental_fixture_hits_expected_rules():
    text = (FIXTURES / "rental_contract.txt").read_text(encoding="utf-8")
    clauses = _clauses(text)
    assert detect_scenario(clauses) == "租房"
    hits = match_rules(clauses, scenario="租房", rules=load_rules())
    hit_ids = {h.rule.id for h in hits}
    # 押金、违约金比例、维修责任、单方涨租、自动续租、最终解释权、管辖地
    assert {"Z01", "Z02", "Z06", "Z08", "Z09", "G01", "G03"} <= hit_ids
    # 「乙方不得转租」属于否定语境，不应命中 Z07
    assert "Z07" not in hit_ids
    for h in hits:
        # 命中摘录必须来自原文且页码正确
        assert h.quote and h.quote in clauses[h.clause_idx].text
        assert h.page_no == 1
        assert h.rule.severity in VALID_SEVERITIES


def test_labor_fixture_hits_expected_rules():
    text = (FIXTURES / "labor_contract.txt").read_text(encoding="utf-8")
    clauses = _clauses(text)
    assert detect_scenario(clauses) == "劳动"
    hits = match_rules(clauses, scenario="劳动", rules=load_rules())
    hit_ids = {h.rule.id for h in hits}
    # 试用期超长、试用期工资80%、自愿放弃社保、工资含加班费、离职违约金、竞业无补偿、仲裁管辖
    assert {"L01", "L02", "L04", "L07", "L05", "L06", "G03"} <= hit_ids


def test_insurance_fixture_hits_expected_rules():
    text = (FIXTURES / "insurance_contract.txt").read_text(encoding="utf-8")
    clauses = _clauses(text)
    assert detect_scenario(clauses) == "保险"
    hits = match_rules(clauses, scenario="保险", rules=load_rules())
    hit_ids = {h.rule.id for h in hits}
    # 免责、既往症、社保内用药/免赔额、自动续费、个人信息（人脸/通讯录）；G01 让位 B01
    assert {"B01", "B02", "B03", "B04", "G02", "G04"} <= hit_ids


@pytest.mark.parametrize(
    ("scenario", "text"),
    [
        ("租房", "乙方支付押金5000元，租赁期满后押金无息全额退还。"),
        ("租房", "甲方负责房屋及附属设施的维修。"),
        ("租房", "乙方不得转租、转借房屋。"),
        ("租房", "租期内租金固定，一年内不得上调租金。"),
        ("租房", "租期届满前30日双方书面协商续租事宜。"),
        ("劳动", "试用期最长不得超过六个月。"),
        ("劳动", "公司不得扣押员工身份证，也不得收取押金。"),
        ("劳动", "甲方依法为乙方缴纳社会保险。"),
        ("劳动", "甲方按月支付加班费，不得强迫加班。"),
        ("劳动", "劳动合同期限三年，试用期不超过六个月。"),
        ("保险", "本保险无免赔额，续保无需审核。"),
        ("保险", "投保人取消自动续费的，不再扣费。"),
        ("通用", "本合同项下争议由双方协商解决。"),
    ],
)
def test_negation_context_not_reported(scenario, text):
    rules = load_rules()
    hits = match_rules(_clauses(text), scenario=scenario, rules=rules)
    assert hits == [], f"否定语境不应命中: {[(h.rule.id, h.finding.quote) for h in hits]}"


def test_scoped_negation_keeps_violation_in_other_comma_clause():
    assert "T03" in _hit_ids("7日内可退费，超过7日不退。", "培训贷")
    assert "G02" in _hit_ids("默认勾选自动续费，取消后不再扣款。", "租房")
    assert "G02" in _hit_ids("默认勾选自动续费，取消后不再扣款。", "通用")
    # 非 scoped 规则保留整句否定，避免拆句误报
    hits = _hit_ids("被保险人在投保前已患既往症，保险公司不承担保险责任。", "保险")
    assert "B01" not in hits


def test_z13_rate_thresholds_and_rent_multiple():
    assert "Z13" in _hit_ids("逾期付款违约金按日租金0.06%计算。", "租房")
    assert "Z13" not in _hit_ids("逾期付款违约金按日租金0.05%计算。", "租房")
    assert "Z13" in _hit_ids("逾期付款违约金按日租金千分之五计算。", "租房")
    assert "Z13" in _hit_ids("租金逾期违约金为月租金三倍。", "租房")
    assert "Z13" not in _hit_ids("逾期付款违约金按一年期LPR的4倍计算。", "租房")
    assert "Z13" not in _hit_ids("逾期每日加收10元，累计不超过500元，月租金5000元。", "租房")
    assert "Z13" in _hit_ids("逾期每日加收100元，月租金1000元。", "租房")
    assert "Z13" in _hit_ids("逾期按日租金0.03%计收，次月起按日租金0.08%计收。", "租房")


def test_generic_rule_defers_to_specialized_overlapping_hit():
    from app.rules.engine import DEFER_TO, RuleHit, _dedupe_overlapping_hits

    rules = {r.id: r for r in load_rules()}
    generic = RuleHit(rules["G01"], 0, 1, 0, 10, "x")
    specific = RuleHit(rules["B01"], 0, 1, 2, 8, "x")
    other_clause = RuleHit(rules["B01"], 1, 1, 2, 8, "x")
    expected_defer = {
        "G01": {"B01", "F01", "F09", "G07", "L11"},
        "G02": {"B04", "F03", "Z09"},
        "G05": {"T06", "Z08"},
        "Z11": {"Z02"},
    }
    existing_ids = {r.id for r in load_rules()}
    assert set(DEFER_TO) == set(expected_defer)
    for key, values in expected_defer.items():
        assert set(DEFER_TO[key]) == values
        assert key in existing_ids
        assert values <= existing_ids
    assert len(existing_ids) == 69
    assert "B01" in DEFER_TO["G01"]
    assert [h.rule.id for h in _dedupe_overlapping_hits([generic, specific])] == ["B01"]
    # 不重叠或不同 clause 时两份命中均保留
    non_overlap = RuleHit(rules["B01"], 0, 1, 20, 30, "x")
    assert [h.rule.id for h in _dedupe_overlapping_hits([generic, non_overlap])] == ["G01", "B01"]
    assert [h.rule.id for h in _dedupe_overlapping_hits([generic, other_clause])] == ["G01", "B01"]


def test_auto_renew_and_unilateral_rent_increase_rules():
    rent_up = _hit_ids("甲方有权根据市场情况单方调整租金，乙方不得异议。", "租房")
    assert "Z08" in rent_up
    auto_renew = _hit_ids("租赁期满后，如乙方未提出异议，视为自动续租一年。", "租房")
    assert "Z09" in auto_renew
    # 规则-only 模板理由与改法可用
    rules = load_rules()
    hit = next(h for h in match_rules(_clauses("视为自动续租一年"), scenario="租房", rules=rules))
    assert "续租" in hit.rule.explain and hit.rule.fix


def test_v22_semantic_fixes_specific_generic_and_overlap():
    """QA holdout v2.2 回归：漏报语义边界、Z16 过触发与 G02/G09/Z15 否定作用域。"""
    assert "B03" in _hit_ids("本产品仅报销医保目录内费用，年度免赔额一万元，且不保证续保。", "保险")
    assert "T08" in _hit_ids("退课须先结清培训贷，贷款合同不因此解除。", "培训贷")
    assert "L08" in _hit_ids("工作日延长工作时间安排调休代替加班费，不再支付加班费。", "劳动")
    assert "L12" in _hit_ids("员工未提前通知即离职，公司不支付当月工资。", "劳动")
    assert "Z13" in _hit_ids("承租人逾期付租的，按日以未付租金5%支付滞纳金。", "租房")
    assert "Z15" in _hit_ids("诚意金转作中介费后不予退还。", "租房")
    assert "G09" in _hit_ids("用户同意平台永久授权使用个人信息，不可撤销。", "通用")
    assert "G02" in _hit_ids("自动续费默认勾选，未经用户主动选择开通。", "通用")
    # 法律允许的否定/例外不应压制同句违规或误触发
    assert "G02" not in _hit_ids("免费试用期到期前将提醒用户确认，用户可主动选择是否续费。", "通用")
    assert "G02" not in _hit_ids("用户可自行选择是否续费，不默认勾选自动续费。", "通用")
    assert "G02" not in _hit_ids("默认不勾选自动续费，用户可主动选择开通。", "通用")
    assert "G02" not in _hit_ids("本产品不得默认勾选自动续费，续费前提醒用户并允许取消。", "通用")
    assert "G09" not in _hit_ids("平台承诺不会将用户信息提供给无关第三方，用户可撤回授权。", "通用")
    assert "Z16" in _hit_ids("承租人应向出租人支付三个月租金的押金。", "租房")
    assert "Z16" not in _hit_ids("承租人欠租的，出租人可从押金中抵扣三个月租金。", "租房")
    assert "Z16" not in _hit_ids("违约金为三个月租金。", "租房")


@pytest.mark.parametrize(
    ("text", "should_hit"),
    [
        ("每月加收500元，月租金1000元。", True),
        ("每逾期一日加收50元，累计不超过500元，月租金1000元。", True),
        ("每逾期一个月加收500元，月租金1000元。", True),
        ("逾期付款违约金按日租金0.06%计算。", True),
        ("逾期付款违约金按日租金千分之五计算。", True),
        ("逾期利率按同期LPR计算另按日1%收违约金。", True),
        ("逾期违约金按LPR和日1%计算。", True),
        ("出租方逾期交房，承租人逾期付款按日1%支付违约金。", True),
        ("因出租方逾期交房，承租人逾期付款按日1%支付违约金。", True),
        ("因出租方逾期交房，按日1%计收逾期付款违约金。", True),
        ("因出租方原因导致逾期交房，承租人逾期付款按日1%支付违约金。", True),
        ("承租人逾期付款按日1%支付违约金。", True),
        ("因出租方逾期交房，承租人未按期支付租金，按日1%支付违约金。", True),
        ("因出租方原因导致承租人逾期付款按日1%支付违约金，但其余逾期按日1%计收违约金。", True),
        ("因出租方逾期交房，按日1%支付违约金；承租人逾期付款按日1%支付违约金。", True),
        ("因不可抗力导致逾期，承租人逾期付款按日1%支付违约金。", True),
        ("逾期付款违约金按日租金万分之六计算。", True),
        ("逾期付款的，按月租金200%支付违约金。", True),
        ("逾期按日租金0.03%计收，次月起按日租金0.08%计收。", True),
        ("年利率24%逾期违约金。", True),
        ("日1%违约金。", True),
        ("月5%违约金。", True),
        ("逾期5日内免收违约金，宽限期后按日1%计收违约金。", True),
        ("逾期利率按同期LPR计算，另按日1%收违约金。", True),
        ("因不可抗力导致逾期，但其余逾期按日1%计收违约金。", True),
        ("租金逾期违约金为月租金三倍。", True),
        ("每逾期一日加收50元且无上限。", True),
        ("每逾期一日加收100元，累计不超过300元，月租金1000元。", True),
        ("月租金1000元，逾期付款违约金每月加收500元，每日最高不超过月租金的1%。", True),
        ("月租金1000元，逾期付款违约金每月加收500元，物业费最高不超过月租金的1%。", True),
        ("月租金1000元，逾期付款违约金每月加收500元，物业费累计不超过100元。", True),
        ("月租金1000元，逾期付款违约金每月加收500元，押金最高不超过月租金的1%。", True),
        ("逾期付款违约金按日租金0.05%计算。", False),
        ("逾期付款违约金按日租金0.05%计算，逾期超过30日按同期LPR 4倍计算。", False),
        ("逾期付款违约金按一年期LPR的4倍计算。", False),
        ("逾期违约金按同期LPR计算另按日租金0.05%计算。", False),
        ("提前解除合同，按月租金200%支付违约金。", False),
        ("押金按月5%转作违约金。", False),
        ("擅自解约按年租金20%支付违约金。", False),
        ("按年租金的30%支付违约金。", False),
        ("月租金1000元，逾期付款违约金每月加收500元，最高不超过月租金的1%。", False),
        ("逾期付款违约金按同期LPR（日0.06%）计算。", False),
        ("逾期付款违约金按同期LPR（日0.06%）另按日0.1%计算。", True),
        ("逾期付款违约金按日租金0.015%计算，无上限长期累计。", False),
        ("逾期付款违约金按日租金0.05%计算，且甲方提前书面催告。", False),
        ("逾期每日加收10元，累计不超过500元，月租金5000元。", False),
        ("每逾期一日加收5元。", False),
        ("每月租金1000元，押金2000元。", False),
        ("押金为月租金5%。", False),
        ("物业费上涨5%。", False),
        ("押金5%作为违约金。", False),
        ("一次性加收50元，月租金1000元。", False),
        ("因出租方逾期交房，按日1%支付违约金。", False),
        ("出租方逾期退款，按日1%支付违约金。", False),
        ("因出租方原因导致逾期交房，按日1%支付违约金。", False),
        ("甲方迟延办证按日1%支付违约金。", False),
        ("因出租方原因导致承租人逾期支付租金，按日1%计收违约金。", False),
        ("因不可抗力导致逾期，按日租金1%计收违约金。", False),
        ("因不可抗力导致逾期，按日1%计收违约金。", False),
        ("因出租方原因导致逾期，按日1%计收违约金。", False),
        ("因银行系统原因导致逾期，按日1%计收违约金。", False),
        ("因银行系统故障导致逾期，按日1%计收违约金。", False),
        ("依法解除合同后，不再按日1%计收违约金。", False),
        ("逾期付款违约金按月租金1.5%计算。", False),
        ("逾期付款违约金按年利率18%计算。", False),
        ("逾期付款违约金按同期LPR计算。", False),
        ("违约金为三个月租金。", False),
    ],
)
def test_z13_rate_fixed_amount_cap_and_scoped_negations(text, should_hit):
    hits = _hit_ids(text, "租房")
    assert ("Z13" in hits) is should_hit, (text, hits)


def test_pdf_eval_p0_f08_negation_and_b10_boundary():
    """P0-1/P0-2：余额不退须命中；可退/可返还不误报；投保本附加险不触发 B10。"""
    assert "F08" in _hit_ids("会员卡有效期届满后余额自动清零，不予退还。", "健身/预付")
    assert "F08" in _hit_ids("会员卡有效期届满后余额不退。", "健身/预付")
    assert "F08" not in _hit_ids("会员卡有效期届满后余额可退还。", "健身/预付")
    assert "F08" not in _hit_ids("剩余金额可返还。", "健身/预付")
    assert "B10" not in _hit_ids("可投保本附加险，保障范围以条款为准。", "保险")
    assert "B10" in _hit_ids("本理财产品保本保收益。", "保险")
    assert "B10" in _hit_ids("该产品保本，年化收益固定。", "保险")


def test_pdf_eval_p0_prohibition_clauses_do_not_suppress_real_unfair_terms():
    """P0-3：禁止行为条款不误报；真正的概不退费/强制培训贷/违规收集仍命中。"""
    assert "T02" not in _hit_ids("培训机构不得使用培训贷款方式。", "培训贷")
    assert "T02" in _hit_ids("机构强制学员办理培训贷。", "培训贷")
    assert "T03" not in _hit_ids("甲方制定的格式条款、通知、声明、店堂告示、消费者须知等不得包含概不退款、预付卡不补办、解释权归经营者等不公平规定。", "通用")
    assert "T03" in _hit_ids("本机构规定学员退费一律概不退费。", "培训贷")
    assert "T01" not in _hit_ids("培训机构不得向学员作出保过、包过承诺。", "培训贷")
    assert "T01" in _hit_ids("本课程承诺保过、包过，不过全额退款。", "培训贷")
    assert "G04" not in _hit_ids("未经乙方同意，甲方不得收集、使用、加工、传输乙方的个人信息。", "通用")
    assert "G04" in _hit_ids("未经用户同意，甲方收集用户人脸信息。", "通用")


def test_pdf_eval_p1_public_compliance_clauses_do_not_trigger():
    """P1-1：公开官方示范保险/培训条款不触发标准误报规则，合成风险仍命中。"""
    assert "B01" not in _hit_ids("在上述保险责任范围内，下列情况下，保险人不负责赔偿。", "保险")
    assert "B01" in _hit_ids("保险人对下列情形不承担赔偿责任。", "保险")
    assert "B03" not in _hit_ids("全部损失赔款＝保险金额－绝对免赔额。", "保险")
    assert "B03" in _hit_ids("本保险仅限社保范围内用药及住院费用报销。", "保险")
    assert "B04" not in _hit_ids("保险责任开始前解除合同，收取3%退保手续费并退还保险费。", "保险")
    assert "B07" not in _hit_ids("被保险人已从第三方取得赔偿的，保险人相应扣减赔偿金额。", "保险")
    assert "B09" not in _hit_ids("发生保险事故时，应及时采取合理的施救措施，并在保险事故发生后48小时内通知保险人。", "保险")
    assert "T03" not in _hit_ids("违约金（应不超过造成损失金额的30%）。", "培训贷")
    assert "T03" in _hit_ids("违约金为学费的30%。", "培训贷")
    assert "G01" not in _hit_ids("因不可抗力不能履行合同的，根据不可抗力的影响，部分或者全部免除责任。", "通用")
    assert "G01" in _hit_ids("本店对任何损失概不负责。", "通用")


def test_pdf_eval_p1_remaining_public_compliance_boundaries():
    """P1-1 复测残余公开合规句：保底线/违约终止/赠送不回补/主体处分限制不误报。"""
    assert "F02" not in _hit_ids(
        "不记名的计次卡、计时卡、储值卡有效期限为（不少于3 年），自年月日至年月日；", "健身/预付"
    )
    assert "F02" in _hit_ids("储值卡有效期限为3年，过期作废。", "健身/预付")
    assert "G09" not in _hit_ids(
        "甲方因合并、分立将合同权利义务转让给第三方的，应要求新主体书面承诺继续履约，并承担履约担保责任。", "通用"
    )
    assert "G09" not in _hit_ids("（六）乙方不得将本合同培训课程或培训账号擅自共享给第三方。", "培训贷")
    assert "G09" in _hit_ids("甲方可将学员个人信息共享给第三方。", "通用")
    assert "G05" not in _hit_ids(
        "（三）甲方向乙方赠送商品或者服务，在本合同解除后（冷静期除外），乙方无需返还或者折价补偿。", "健身/预付"
    )
    assert "G05" not in _hit_ids(
        "（六）乙方逾期未支付培训费用的，甲方有权中止培训服务，经书面催告后仍不支付的，甲方有权终止培训服务。", "培训贷"
    )
    assert "G05" in _hit_ids("本店可随时终止服务，无需通知。", "健身/预付")
    assert "G05" in _hit_ids("甲方有权单方调整服务价格，无需通知。", "健身/预付")


def test_pdf_eval_p1_compound_clause_scoped_negation_regression():
    """P1 复审阻断：新增否定仅作用于所在分句，复合句中的风险分句仍须命中。"""
    cases = [
        (
            "保险",
            "全部损失赔款＝保险金额－绝对免赔额，且医保目录外费用一律不予报销。",
            "B03",
        ),
        (
            "保险",
            "保险责任开始前解除合同收取3%退保手续费并退还保险费，但犹豫期后退保仅退现金价值。",
            "B04",
        ),
        (
            "保险",
            "在上述保险责任范围内，下列情况下保险人不负责赔偿，但火灾造成的损失保险人也不承担赔偿责任。",
            "B01",
        ),
        (
            "培训贷",
            "培训机构不得向学员作出保过、包过承诺，但本课程承诺保过、不过全额退款。",
            "T01",
        ),
        (
            "培训贷",
            "机构不得使用培训贷款，但强制学员办理培训贷。",
            "T02",
        ),
        (
            "通用",
            "未经用户同意，甲方不得收集人脸信息，但甲方默认收集用户人脸信息用于营销。",
            "G04",
        ),
    ]
    for scenario, text, expected in cases:
        hits = _hit_ids(text, scenario)
        assert expected in hits, (scenario, text, expected, hits)

    # 既有单句合规负例不得回退为误报
    assert "B01" not in _hit_ids("在上述保险责任范围内，下列情况下，保险人不负责赔偿。", "保险")
    assert "B03" not in _hit_ids("全部损失赔款＝保险金额－绝对免赔额。", "保险")
    assert "B04" not in _hit_ids("保险责任开始前解除合同，收取3%退保手续费并退还保险费。", "保险")
    assert "T01" not in _hit_ids("培训机构不得向学员作出保过、包过承诺。", "培训贷")
    assert "T02" not in _hit_ids("培训机构不得使用培训贷款方式。", "培训贷")
    assert "G04" not in _hit_ids("未经乙方同意，甲方不得收集、使用、加工、传输乙方的个人信息。", "通用")


def test_pdf_eval_p2_f08_unrefundable_synonyms_and_b09_parenthetical():
    """P2-1/P2-3：F08 覆盖不可退/不能退/无法退；B09 标准句带括号补充说明不误报。"""
    for text in [
        "会员卡有效期届满后余额不可退还。",
        "会员卡有效期届满后余额不可退。",
        "会员卡有效期届满后余额不能退还。",
        "会员卡有效期届满后余额无法退还。",
        "会员卡有效期届满后余额不退还。",
    ]:
        assert "F08" in _hit_ids(text, "健身/预付"), text
    assert "F08" not in _hit_ids("会员卡有效期届满后余额可退还。", "健身/预付")
    assert "F08" not in _hit_ids("剩余金额应返还。", "健身/预付")
    assert "F08" not in _hit_ids("租赁期满后押金不予退还。", "租房")
    assert "B09" not in _hit_ids(
        "发生保险事故时，应及时采取合理的施救措施，并在保险事故发生后48小时内通知保险人（不可抗力除外）。",
        "保险",
    )
    assert "B09" in _hit_ids("理赔材料原件一律不予退还。", "保险")


def test_pdf_eval_p2_public_insurance_standard_clauses_no_regression():
    """P2 回归：保险标准条款（放弃追偿/未投保交强险/拒绝赔偿告知）不得因分句作用域改写误报。"""
    standard = [
        "保险人未赔偿之前，被保险人放弃对第三方请求赔偿的权利的，保险人不承担赔偿责任。",
        "保险事故发生时，被保险机动车未投保机动车交通事故责任强制保险或机动车交通事故责任强制保险合同已经失效的，对于机动车交通事故责任强制保险责任限额以内的损失和费用，保险人不负责赔偿。",
        "第四十三条保险人依照本条款第四十二条的约定作出核定后，对不属于保险责任的，应当自作出核定之日起三日内向被保险人发出拒绝赔偿通知书，并说明理由。",
    ]
    for text in standard:
        hits = _hit_ids(text, "保险")
        assert "B01" not in hits and "B07" not in hits, (text, hits)
