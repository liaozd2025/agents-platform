# -*- coding: utf-8 -*-
"""表单可填位的类型体系：载体 / 答案 / 提问结构 / 策略，四轴正交。

为什么要四根轴而不是一根
------------------------
把"表格里的单选勾选"和"段落里的日期"塞进同一个枚举，值会随版面形态 × 答案形态
相乘爆炸，几千份没见过的新模板一来，枚举就没有互斥性可言了。四根轴各自封闭：

    carrier    值落在 XML 的什么形态上（决定怎么定位、怎么写入）
    slot       要写进去的是什么形态的值（决定校验规则、数据形态、该不该写）
    structure  这一片是"一问"还是"一格多问 / 逐行矩阵"（决定候选怎么生成）
    policy     程序能不能自动写（决定落库分流，是唯一的安全阀）

"药品名称""规格"那种是 field_key 维度（标准字典管的事），不进这四轴。

分类必须比"猜类型"更保守
------------------------
判定顺序就是优先级：先判绝不能写的（签字/审批/盖章）、再判已有结论不可改的（预勾）、
再判结构性文字（表头/说明/标题），最后才判"写什么值"。这样新出现的陌生形态误判的
方向永远是"少写"，而不是把审批意见当成普通填空覆盖掉。

判不出来一律落 unknown + review，并计入 stats.by_slot['unknown']。这是"几千份没看过"
的真正解法：不认识的形态不会静默丢掉，而是自己冒出来计数，按频次补规则。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

CJK = "\u4e00-\u9fa5"

# ---------------------------------------------------------------- 策略轴
POLICY_AUTO = "auto"            # 可直接写
POLICY_REVIEW = "review"        # 进未审，人确认后才写
POLICY_NEVER = "never"          # 签字 / 审批 / 盖章：程序永代不写
POLICY_LOCKED = "locked"        # 模板已有结论（已打勾）：写它就是篡改
POLICY_STRUCTURAL = "structural"  # 表头 / 说明 / 标题：不属于任何字段

POLICIES = (POLICY_AUTO, POLICY_REVIEW, POLICY_NEVER, POLICY_LOCKED, POLICY_STRUCTURAL)

POLICY_NAMES = {
    POLICY_AUTO: "可自动填",
    POLICY_REVIEW: "需人工确认",
    POLICY_NEVER: "禁止程序填",
    POLICY_LOCKED: "已有结论不可改",
    POLICY_STRUCTURAL: "版面结构非字段",
}


def blocks_write(policy: Optional[str]) -> bool:
    """该策略下填充阶段一律不写。"""
    return policy in (POLICY_NEVER, POLICY_LOCKED, POLICY_STRUCTURAL)


# 类型上就不该落库为可填字段的那些策略（不进 fields，也不进 unresolved 让人反复表态）
NON_FILLABLE_POLICIES = (POLICY_NEVER, POLICY_LOCKED, POLICY_STRUCTURAL)


# ---------------------------------------------------------------- 载体轴
# 与 anchors.Candidate.kind 一一对应：kind 是"引擎怎么找到的"，carrier 是"那儿长什么样"，
# 后者要成为映射表里的稳定口径，就不能随提取分支重构而变。
CARRIERS: Dict[str, Tuple[str, str]] = {
    "cell_label_blank": ("标签格 + 相邻空格", "经典表格填空：左标签右空格"),
    "cell_own_trailing": ("同格标签后留白", "模板没给空格，值追加在标签同格"),
    "cell_inline_pair": ("格内「标签：值」并列多组", "一格挤了几个标签各带填空"),
    "para_trailing": ("段落行尾留白", "表格外，靠空格实现"),
    "para_inline": ("句中挖空（完形填空）", "前后有固定文字，值插在中间"),
    "underline_run": ("字符下划线空位", "＿＿＿＿ / ____ 这类可见线"),
    "paren_empty": ("空括号", "（ ）/【 】/〔 〕内落笔"),
    "option_glyph": ("选项符号", "□☐○● 未勾，☑√■ 已勾；含 <w:sym> 符号字体形态"),
    "date_skeleton": ("年月日骨架", "年 月 日 三个分槽"),
    "vmerge_group": ("纵向合并跨行格", "一个标签罩住多行，落点要定位到子行"),
    "header_footer": ("页眉页脚填写位", "编号 / 页码 / 日期常印在这里"),
    "textbox": ("文本框内", "w:txbxContent，与正文双份文本风险"),
    "float_frame": ("浮动文字框", "w:framePr 独立排版"),
    "row_needed": ("需增行才能容纳", "空白明细行 / 多条目放不下"),
    "image_object": ("图片 / 红头 / 公章位", "非文本对象，不可写字"),
    "ruled_blank": ("边框线撑出的空位", "段落/单元格下边框当填写线，格子里没字符"),
    # 以下这些不是「排版形态」而是「机制形态」：值根本不存在 w:t 里，
    # 文本层完全看不见。几千份没看过的模板里只要用到它们，
    # 没有这几个枚举值就只能静默丢掉（连 unknown 计数都不会有）。
    "form_field_text": ("窗体域文本位", "旧版窗体域 FORMTEXT：值在 w:ffData/w:textForm"),
    "form_field_checkbox": ("窗体域复选框", "FORMCHECKBOX：勾选态是属性不是字符"),
    "form_field_dropdown": ("窗体域下拉框", "FORMDROPDOWN：选定项存在 w:ddList"),
    "content_control": ("内容控件（SDT）", "w:sdt：纯文本/富文本/日期/下拉/复选框"),
    "activex_control": ("ActiveX / OLE 控件位", "w:object + o:OLEObject：值在控件属性或子文档部件里"),
    "field_code": ("Word 域代码位", "PAGE/NUMPAGES/DATE/REF/ADDIN：打开时重算"),
    "bookmark_slot": ("书签圈定区", "w:bookmarkStart/End 标出的填写位"),
    "overlay_layer": ("叠加层内", "w:txbxContent / w:pict：正文双份，读写均排除"),
    "unknown": ("未定载体", "现有形态都没命中"),
}

# anchors.kind -> carrier
KIND_TO_CARRIER: Dict[str, str] = {
    "cell_blank": "cell_label_blank",
    "cell_label": "cell_inline_pair",
    "cell_own": "cell_own_trailing",
    "cell_append": "cell_inline_pair",
    "cell_inline": "para_inline",
    "cell_date": "date_skeleton",
    "checkbox": "option_glyph",
    "paren_group": "paren_empty",
    "para_label": "para_trailing",
    "para_inline": "para_inline",
    "para_date": "date_skeleton",
}

# ---------------------------------------------------------------- 答案轴
# id -> (中文名, 家族, 默认策略)
SLOTS: Dict[str, Tuple[str, str, str]] = {
    # 文本族
    "text_short": ("短文本", "文本", POLICY_AUTO),
    "text_long": ("长文本多行", "文本", POLICY_AUTO),
    "text_code": ("编号类（受格式约束）", "文本", POLICY_REVIEW),
    "text_id_card": ("证件号", "文本", POLICY_REVIEW),
    "text_phone": ("电话", "文本", POLICY_AUTO),
    "text_email": ("邮箱", "文本", POLICY_AUTO),
    "text_name_person": ("人名", "文本", POLICY_AUTO),
    "text_name_org": ("机构名", "文本", POLICY_AUTO),
    "text_addr": ("地址", "文本", POLICY_AUTO),
    "text_url": ("网址 / 路径", "文本", POLICY_REVIEW),
    "text_unit": ("文字 + 单位", "文本", POLICY_AUTO),
    "text_zip": ("邮政编码 / 区号", "文本", POLICY_AUTO),
    # 数值族
    "number_int": ("整数", "数值", POLICY_AUTO),
    "number_decimal": ("小数", "数值", POLICY_AUTO),
    "number_unit": ("数值 + 单位", "数值", POLICY_AUTO),
    "number_percent": ("百分比", "数值", POLICY_AUTO),
    "number_ratio": ("比例", "数值", POLICY_REVIEW),
    "number_range": ("数值区间", "数值", POLICY_REVIEW),
    "number_money": ("金额", "数值", POLICY_AUTO),
    "number_money_cn": ("大写金额（与小写双写校验）", "数值", POLICY_REVIEW),
    "number_count": ("数量 / 页码", "数值", POLICY_AUTO),
    # 日期时间族
    "date_full": ("单一日期", "日期", POLICY_AUTO),
    "date_ymd_skeleton": ("年月日分槽", "日期", POLICY_AUTO),
    "date_ym": ("只到月", "日期", POLICY_AUTO),
    "date_only_year": ("只到年", "日期", POLICY_AUTO),
    "date_range": ("日期起止区间", "日期", POLICY_REVIEW),
    "time_hm": ("时刻", "日期", POLICY_AUTO),
    "datetime": ("日期 + 时刻", "日期", POLICY_AUTO),
    "week_day": ("星期", "日期", POLICY_REVIEW),
    "relative_period": ("周期 / 疗程长度", "日期", POLICY_REVIEW),
    "date_signed": ("落款日期", "日期", POLICY_NEVER),
    # 选项族
    "choice_single": ("互斥单选", "选项", POLICY_REVIEW),
    "choice_multi": ("可并选多选", "选项", POLICY_REVIEW),
    "choice_yes_no": ("二元（是/否、有/无）", "选项", POLICY_REVIEW),
    "choice_grade": ("等级（Ⅰ/Ⅱ级、A/B/C、优良中差）", "选项", POLICY_REVIEW),
    "choice_rank": ("排序（填 1..n）", "选项", POLICY_REVIEW),
    "choice_other_fill": ("选项 + 「其他：＿＿」二次填空", "选项", POLICY_REVIEW),
    "choice_locked": ("模板已预勾（禁改）", "选项", POLICY_LOCKED),
    "choice_single_box": ("单框勾选（勾与不勾就是答案）", "选项", POLICY_REVIEW),
    "choice_matrix_row": ("逐行勾选", "选项", POLICY_REVIEW),
    # 评分族
    "score_mark": ("评分档位勾选", "评分", POLICY_REVIEW),
    "score_value": ("填写分值", "评分", POLICY_REVIEW),
    "score_sum": ("合计 / 总分", "评分", POLICY_REVIEW),
    "score_weighted": ("加权分", "评分", POLICY_REVIEW),
    "score_limit": ("扣分 / 否决项", "评分", POLICY_NEVER),
    # 签署与流程族
    "signature": ("签字", "签署", POLICY_NEVER),
    "initials": ("缩写签名", "签署", POLICY_NEVER),
    "review_opinion": ("审批 / 审核意见", "签署", POLICY_NEVER),
    "seal": ("盖章区", "签署", POLICY_NEVER),
    "witness": ("见证 / 复核", "签署", POLICY_NEVER),
    "handwrite": ("手写记录区", "签署", POLICY_NEVER),
    # 附件与引用族
    "attach_ref": ("附件清单 / 页码", "引用", POLICY_REVIEW),
    "cross_ref": ("见第 X 页 / X 表", "引用", POLICY_REVIEW),
    "version_ref": ("版本号 / 版次日期", "引用", POLICY_REVIEW),
    "source_cite": ("文献 / 指南出处", "引用", POLICY_REVIEW),
    # 版面结构族
    "table_header": ("表头行 / 列", "结构", POLICY_STRUCTURAL),
    "section_band": ("分组带（一、二、三…）", "结构", POLICY_STRUCTURAL),
    "printed_note": ("印刷说明 / 注 / 备注", "结构", POLICY_STRUCTURAL),
    "title": ("标题 / 制表单位 / 制表日期", "结构", POLICY_STRUCTURAL),
    "image_slot": ("图片 / 红头 / 公章位", "结构", POLICY_STRUCTURAL),
    # 机制族：值不由字符承载的位置。写字面量上去等于把自动能力关掉，所以一律不可写。
    "auto_field_value": ("域自动值（页码/日期/交叉引用）", "机制", POLICY_LOCKED),
    "auto_formula": ("域自动计算（求和/公式）", "机制", POLICY_LOCKED),
    # 控件族：当前写入器不会写，但必须先被识别与登记，不然静默丢
    "control_text": ("控件绑定文本（窗体域/内容控件）", "机制", POLICY_REVIEW),
    "control_check": ("控件复选框（勾选态非字符）", "机制", POLICY_REVIEW),
    "control_choice": ("控件下拉 / 组合框选项", "机制", POLICY_REVIEW),
    "control_date": ("控件日期选择器", "机制", POLICY_REVIEW),
    "control_object": ("嵌入对象位（ActiveX/OLE）", "机制", POLICY_REVIEW),
    # 这两类是「容器」而不是落点：值在子控件里，或整块可增可删。
    # 当成字段写字面量上去，等于把别人的落点抢了。
    "control_group": ("控件分组容器", "机制", POLICY_STRUCTURAL),
    "control_repeat": ("重复节容器（整块可增删）", "机制", POLICY_STRUCTURAL),
    # 兜底
    "unknown": ("未定类型", "兜底", POLICY_REVIEW),
}

SLOT_IDS: List[str] = list(SLOTS)

# 机制型载体 -> 答案类型（载体已经说明了一切时直接定档，不再走文本判据）
CONTROL_SLOT_BY_CARRIER: Dict[str, str] = {
    "form_field_text": "control_text",
    "content_control": "control_text",
    "bookmark_slot": "control_text",
    "form_field_checkbox": "control_check",
    "form_field_dropdown": "control_choice",
    "field_code": "auto_field_value",
    "overlay_layer": "unknown",
    "image_object": "image_slot",
}
MECHANISM_CARRIERS: Tuple[str, ...] = tuple(CONTROL_SLOT_BY_CARRIER)
# ooxml.control_kinds 报回的机制名 -> 答案类型（大部分与载体同名，书签/计算域等少数不同名）
CONTROL_SLOT_BY_KIND: Dict[str, str] = {
    "form_field_text": "control_text",
    "form_field_checkbox": "control_check",
    "form_field_dropdown": "control_choice",
    "form_field_image": "image_slot",
    "auto_formula": "auto_formula",
    "content_control": "control_text",
    "content_control_text": "control_text",
    "content_control_rich": "control_text",
    "content_control_date": "control_date",
    "content_control_check": "control_check",
    "content_control_choice": "control_choice",
    "content_control_picture": "image_slot",
    "content_control_group": "control_group",
    "content_control_repeat": "control_repeat",
    "content_control_auto": "auto_field_value",
    # 控件里已经勾上 = 模板已有结论（与 <w:sym> 同一类事故，只是换了载体）
    "control_checked": "choice_locked",
    "activex_control": "control_object",
    "ole_object": "control_object",
    "field_code": "auto_field_value",
    "bookmark": "control_text",
}
SLOT_FAMILY: Dict[str, str] = {k: v[1] for k, v in SLOTS.items()}


def slot_label(slot: Optional[str]) -> str:
    return (SLOTS.get(slot or "") or ("未定类型", "兜底", POLICY_REVIEW))[0]


def slot_family(slot: Optional[str]) -> str:
    return (SLOTS.get(slot or "") or ("未定类型", "兜底", POLICY_REVIEW))[1]


def default_policy(slot: Optional[str]) -> str:
    return (SLOTS.get(slot or "") or ("未定类型", "兜底", POLICY_REVIEW))[2]


def valid_slot(slot: Optional[str]) -> bool:
    return bool(slot) and slot in SLOTS


def enum_brief() -> str:
    """给大模型当词表用：模型只能在这份枚举里选，自造类型由闸门拒绝。"""
    fams: Dict[str, List[str]] = {}
    for k, (name, fam, pol) in SLOTS.items():
        fams.setdefault(fam, []).append("%s=%s[%s]" % (k, name, pol))
    return " | ".join("%s: %s" % (f, ",".join(v)) for f, v in fams.items())


# ---------------------------------------------------------------- 结构轴
STRUCTURES: Dict[str, Tuple[str, str]] = {
    "single": ("一栏一问", "一个标签对应一个落点"),
    "multi_question_cell": ("一格多问", "同一格内换行挤了几个标签（疗效及不良反应⏎跟踪联系人）"),
    "multi_question_table": ("一表多问", "同一张表里 适应症: / 用法用量: 各自一行"),
    "matrix_row": ("逐行矩阵", "每行一个独立单选/勾选（量化评分表）"),
    "matrix_cross": ("交叉表", "行 × 列各一格（人群 × 用法用量）"),
    "repeat_block": ("重复明细块", "药品清单等 N 行同构条目"),
    "group_repeat": ("分组重复段", "一、二、三…小节结构相同"),
    "label_span": ("一标签罩多格/多行", "gridSpan / vMerge 合并"),
    "unknown": ("未定结构", ""),
}


def structure_label(s: Optional[str]) -> str:
    return (STRUCTURES.get(s or "") or ("未定结构", ""))[0]


STRUCTURE_IDS: List[str] = list(STRUCTURES)


# --------------------------------------------------- 枚举先行、判据后补的台账
# 四轴是按「Word 能把一个位置做成什么形态」正推出来的，不是从见过的模板里倒推：
# 几千份没看过的模板必然带来比现在更多的类型，所以枚举先占位，识别分支逐步接。
# 下面三份表就是“还没接上”的部分，每一行都得说清为什么还没接。
# tests/test_slots.py 会核对两边必须相等：接上一个就从这里删一个，
# 新加一个枚举值而不在这里登记（或不写判据）就是红。

# 提取分支目前不会把位置标成这些载体
CARRIERS_PENDING: Dict[str, str] = {
    "underline_run": "字符下划线空位目前被 cell_blank / para_label 抢走，未按线型升格",
    "vmerge_group": "grid 已跳过 vMerge=continue，但落点还没定位到被罩住的子行",
    "header_footer": "页眉页脚仍按正文同一套 kind 打标，未按部件升格",
    "float_frame": "w:framePr 浮动框只在 forms 普查里计数，未进候选",
    "textbox": "w:txbxContent 被读端当叠加层排除，写端待接",
    "row_needed": "空白明细行不足时要先插行，当前写入器不会改表格结构",
    "ruled_blank": "只有下边框的空白格目前当普通空格子，未按线型单独登记",
    "activex_control": "ActiveX/OLE 已由 control_kinds 发现并计入 forms，但未升格为载体",
}

# 分类器目前不会产出这些答案类型（要么靠值而不是标签判，要么写入器不支持）
SLOTS_PENDING: Dict[str, str] = {
    "number_decimal": "小数只能从值上判，标签文本分不出整数/小数",
    "number_count": "计数与整数同形态，待值校验接入后升格",
    "number_range": "区间要两个落点，当前写入器只写单值",
    "relative_period": "疗程二槽（数值 + 单位）尚未拆分写入",
    "datetime": "日期 + 时刻需两处落点，写入器只支持年月日骨架",
    "week_day": "星期靠日历推算，属数据侧而非模板文本",
    "score_weighted": "加权分要跳列累加，属 regions 的后续能力",
    "section_band": "分组带（一、二、三…）目前并入 title，未单独成档",
    "version_ref": "版本号 / 版次日期需与结构指纹联动",
    "initials": "缩写签名：中文模板极罕见，且本属 never 族",
}

# 调用方目前不会提示这些提问结构
STRUCTURES_PENDING: Dict[str, str] = {
    "multi_question_table": "同表多个并列小问：现在以逐行候选 + by_structure 表达",
    "matrix_cross": "行×列交叉表：regions 已逐行登记，交叉定位待接",
    "repeat_block": "同构明细行：需要插行写入器（w15 重复节已能发现）",
    "group_repeat": "一/二/三…同构小节：段落分组识别待接",
}


# ---------------------------------------------------------------- 判据
# 顺序即优先级：先"绝不能写"，再"已有结论"，再"版面结构"，最后才是"写什么值"。

# 签字/审批/盖章/手写：这些位置的值是流程里人填的，程序写进去就是业务事故。
# 比 anchors._BLOCK_WORDS 更宽（那份管的是"不许认领标准字段"，口径不能混用）。
_NEVER_RE = re.compile(
    r"签字|签名|签署|手签|盖章|加盖公章|盖公章|骑缝|审批|审查|审核|复核|批语|"
    r"意见|决议|表决|投票|承诺|见证|讨论记录|座谈记录|手写|亲笔")
_SEAL_RE = re.compile(r"盖章|公章|骑缝|印章")
# 只认“随签字落款”的日期。“填表日期/申请时间”是申请人该填的，不能划进禁区，
# 否则会把已经自动落库的 fill_date 抢成 never，直接打穿旧语料。
_DATE_SIGNED_RE = re.compile(r"落款|签署日期|签字日期|签章日期")

# 已有结论：勾选符。这里**不能**放 / × 这类排版字符——'职称/职务'、'10mg*24片/盒' 这种
# 正常标签里全是斜杠，一放进去就被当成“已有结论”，把真字段从库里抢走。
_MARK_CHARS = "☑☒√✓✔"

# 版面结构文字：注释、制表、标题、分组带
_NOTE_RE = re.compile(r"^(注|备注|说明|填表说明|填写说明|注意事项|参考资料|填表须知)[：:]?")
_TITLE_RE = re.compile(r"申请表|审批表|评审表|评分表|登记表|报告书|一览表|明细表$"
                       r"|^(?:[一二三四五六七八九十]+、)|制$")
_HEADER_RE = re.compile(r"^(评价项目|评价细则|评审项目|分值|得分|自评(?:结果)?|"
                        r"项目得分|参考(?:资料)?|序号|评分标准|权重)$")

# 选项形态
_SINGLE_RE = re.compile(r"[（(]\s*(?:单选|任选其一|择一)\s*[）)]|单选")
_MULTI_RE = re.compile(r"[（(]\s*(?:多选|可多选|不限项)\s*[）)]|多选")
_YESNO_RE = re.compile(r"是\s*否|是否|有\s*无|有无")
_GRADE_RE = re.compile(r"[ⅠⅡⅢⅣ]级|A级证据|B级证据|优\s*良\s*中\s*差|甲等|乙等")
_OTHER_FILL_RE = re.compile(r"其他(?:[（(][^）)]*[）)])?[：:]?\s*[_＿]{2,}|其它.*[:：]")

# 评分族
_SCORE_HEAD_RE = re.compile(r"分值|得分|评分|复评|打分|自评")
_SCORE_TOTAL_RE = re.compile(r"合计|总分|累计|小计|加权")
_SCORE_LIMIT_RE = re.compile(r"扣分|否决项|一票否决|倒扣分")
_RANK_RE = re.compile(r"排序|排名|序位|重要程度|优先级")

# 日期 / 数值 / 单位
_YMD_RE = re.compile(r"年[ \u3000_]*月[ \u3000_]*日")
_YM_RE = re.compile(r"年[ \u3000_]*月(?![ \u3000_]*日)")
_Y_RE = re.compile(r"年份|成立年月|批准年")
_RANGE_DATE_RE = re.compile(r"至|~|—|有效期起|起止")
_TIME_RE = re.compile(r"时刻|时间[（(]?[：:]?|时\s*分")
_PERCENT_RE = re.compile(r"%|百分之|百分比|占比|率[（(]?%?[）)]?")
_MONEY_RE = re.compile(r"金额|价格|单价|费用|元|万元|零售价|中标价|挂网价")
_MONEY_CN_RE = re.compile(r"大写|壹|贰|叁|拾元|佰")
_RATIO_RE = re.compile(r"\d+\s*[:：]\s*\d+|比例|稀释")
_NUM_RE = re.compile(r"\d")
_UNIT_SUFFIX_RE = re.compile(r"(?:次|天|日|周|月|年|盒|瓶|支|片|粒|袋|mg|g|ml|mL|μg|"
                             r"毫升|毫克|克|单位|U|岁|kg|公斤|人|例|页|次/日)$")
_NUM_LABEL_RE = re.compile(r"数量|次数|例数|人数|例次|样本量|疗程|剂量|页数|床号|编号|序号")
# 规格/包装是“带单位的文本串”（'10mg*24片/盒'），不是纯数值：写成 number_*
# 会让下游拿它做算术校验。
_SPEC_RE = re.compile(r"规格|包装")
_ID_RE = re.compile(r"身份证|证件号|卡号|社保")
_PHONE_RE = re.compile(r"电话|手机|传真|联系方式|致电|Hotline", re.I)
_MAIL_RE = re.compile(r"邮箱|E-?mail|电子邮箱", re.I)
_ADDR_RE = re.compile(r"地址|住址|通讯地")
_PERSON_RE = re.compile(r"姓名|申请人|联系人|负责人|主持人|主任委员|签名者")
_ORG_RE = re.compile(r"单位|科室|部门|医院|机构|企业|厂家|生产企业")
_CODE_RE = re.compile(r"编号|文号|批准文号|注册证号|许可证|流水号|编码|代码|登记号"
                      r"|税号|统一社会信用代码|营业执照")
_ZIP_RE = re.compile(r"邮编|邮政编码|区号|邮政编码区号")
_URL_RE = re.compile(r"网址|网站|http|链接|二维码")
_ATTACH_RE = re.compile(r"附件|见附|复印件|扫描件|佐证")
_CITE_RE = re.compile(r"文献|指南|共识|出处|参考文献|来源")
_LONG_TEXT_RE = re.compile(r"简介|理由|情况|说明|内容|记录|评价|分析|综述|必要性|"
                           r"可行性|不良反应|适应症|用法用量")
_UNDERLINE_RE = re.compile(r"[_＿]{2,}")

# 未勾的选项框（已勾的在 _MARK_CHARS 里，两集不重叠才能算出“这组有没有结论”）
_BOX_CHARS = "□▢◻【○●◇"


@dataclass
class Facts:
    """分类器的唯一输入：只吃已解析出来的文本与结构事实，不吃 XML、不调模型。"""
    text: str = ""            # 该位置可见文本（含 <w:sym> 归一化后的虚拟字符）
    label: str = ""           # 已认出的标签（没有就留空）
    carrier: str = "unknown"
    boxes: int = 0            # 未勾选项数量
    marks: int = 0            # 已勾选项数量
    options: int = 0          # 解析出的选项个数
    paren_blanks: int = 0     # 空括号个数
    underline: int = 0         # 下划线空位段数
    blank_target: bool = False  # 落点本身是空格子
    long_text: bool = False
    rows: int = 1
    col_header: str = ""      # 同列已知表头（评分表用）
    group_header: str = ""    # 同行左侧组标签
    structure_hint: str = ""  # 调用方显式提示的提问结构（矩阵行/一表多问）
    field_codes: int = 0      # 该位置带了几个 Word 域（PAGE/DATE/REF…）
    control: str = ""         # 控件子型（checkBox/ddList/sdt 等，由 control_kinds 给出）

    @property
    def probe(self) -> str:
        """判据主要看标签，标签没有才看位置原文。"""
        return (self.label or self.text or "").strip()


def count_glyphs(text: str) -> Tuple[int, int]:
    """(未勾选项数, 已勾选项数)。"""
    t = text or ""
    marks = sum(1 for ch in t if ch in _MARK_CHARS)
    boxes = sum(1 for ch in t if ch in _BOX_CHARS)
    return boxes, marks


def classify(f: Facts) -> dict:
    """返回 {"slot":.., "structure":.., "policy":.., "why":..}。

    每一步命中就立刻返回，顺序经过设计：宁可把陌生形态落到 review，
    也不要让它顺着默认分支变成 auto。
    """
    probe = f.probe
    n = probe or ""

    # ---- 1. 绝不能程序写的 -----------------------------------------------
    if _SEAL_RE.search(n):
        return _r("seal", f, POLICY_NEVER, "盖章区")
    if _DATE_SIGNED_RE.search(n) and not _YMD_RE.search(n if f.text else ""):
        return _r("date_signed", f, POLICY_NEVER, "落款日期随签字")
    if re.search(r"签字|签名|签署|手签|亲笔", n):
        return _r("signature", f, POLICY_NEVER, "签字区")
    if re.search(r"见证|复核", n):
        return _r("witness", f, POLICY_NEVER, "见证/复核")
    if _NEVER_RE.search(n):
        # 审批/审查/审核意见、讨论记录、表决、承诺……一律只标注不落库
        slot = "handwrite" if re.search(r"记录|座谈", n) else "review_opinion"
        return _r(slot, f, POLICY_NEVER, "审批/手写类流程位")

    # ---- 2. 模板已有结论，动它 = 篡改 -------------------------------------
    if f.marks:
        return _r("choice_locked", f, POLICY_LOCKED, "模板已预勾选")

    # ---- 3. 版面结构文字，不是字段 ---------------------------------------
    if _NOTE_RE.search(n) or _NOTE_RE.search((f.text or "").strip()):
        return _r("printed_note", f, POLICY_STRUCTURAL, "印刷说明文字")
    if _HEADER_RE.search(n):
        return _r("table_header", f, POLICY_STRUCTURAL, "表头/列标题")
    if _SCORE_TOTAL_RE.search(n):
        return _r("score_sum", f, POLICY_REVIEW, "合计/总分需累加")
    if _SCORE_LIMIT_RE.search(n):
        return _r("score_limit", f, POLICY_NEVER, "扣分/否决项由专家定")
    if _RANK_RE.search(n):
        return _r("choice_rank", f, POLICY_REVIEW, "排序类需写序号")
    if _TITLE_RE.search(n) and not f.blank_target:
        return _r("title", f, POLICY_STRUCTURAL, "标题/制表信息")

    # ---- 3b. 机制型位置：值不由字符承载 ------------------------------------
    # 窗体域/内容控件的值存在属性里，域代码每次打开重算，ActiveX 的值在控件里。
    # 程序往它们上写字面量，等于把“自动”关掉；写不进去又静默丢。所以先认出机制、
    # 再按机制定策略：域/图片/分组容器这类注册表里就不可写，机制分支不能把它们“提档”成可审。
    if f.control or f.carrier in MECHANISM_CARRIERS or f.field_codes:
        slot = _mech_slot(f)
        base = default_policy(slot)
        pol = POLICY_REVIEW if base in (POLICY_AUTO, POLICY_REVIEW) else base
        return _r(slot, f, pol, "机制型填写位：值不在字符里，当前写入器不代写")

    # ---- 4. 选项族 -------------------------------------------------------
    if f.options >= 2 or f.boxes >= 2 or f.paren_blanks >= 2:
        if _MULTI_RE.search(n) or _MULTI_RE.search(f.text or ""):
            return _r("choice_multi", f, POLICY_REVIEW, "多选")
        if _YESNO_RE.search(n) and f.options <= 2:
            return _r("choice_yes_no", f, POLICY_REVIEW, "是/否二选一")
        if _GRADE_RE.search(n) or _GRADE_RE.search(f.text or ""):
            return _r("choice_grade", f, POLICY_REVIEW, "等级选项")
        if f.structure_hint == "matrix_row":
            return _r("choice_matrix_row", f, POLICY_REVIEW, "逐行勾选")
        if _SINGLE_RE.search(n) or _SINGLE_RE.search(f.text or ""):
            return _r("choice_single", f, POLICY_REVIEW, "单选")
        if _OTHER_FILL_RE.search(f.text or ""):
            return _r("choice_other_fill", f, POLICY_REVIEW, "选项带其他填空")
        return _r("choice_single", f, POLICY_REVIEW, "选项组未注明单/多选")
    # 整组只有一个框：勾不勾本身就是答案（“□同意”、“□已阅读”），不是选项组也不是文本位。
    # 上面那一块要求 >=2，不然“药品名称”格里多了一个散□也会被当成勾选。
    if f.carrier == "option_glyph" and (f.options == 1 or f.boxes == 1):
        return _r("choice_single_box", f, POLICY_REVIEW, "单个复选框")

    # ---- 5. 评分矩阵的档位列 ---------------------------------------------
    if f.col_header and _SCORE_HEAD_RE.search(f.col_header):
        if _NUM_RE.search(f.text or "") and f.blank_target:
            return _r("score_value", f, POLICY_REVIEW, "评分表分值档")
        return _r("score_mark", f, POLICY_REVIEW, "评分表自评列")

    # ---- 6. 日期时间族 ---------------------------------------------------
    if _YMD_RE.search(n) or f.carrier == "date_skeleton":
        return _r("date_ymd_skeleton", f, POLICY_AUTO, "年月日骨架")
    if _YM_RE.search(n):
        return _r("date_ym", f, POLICY_AUTO, "只到月")
    if _Y_RE.search(n):
        return _r("date_only_year", f, POLICY_AUTO, "只到年")
    if _RANGE_DATE_RE.search(n) and re.search(r"日期|起止|有效期", n):
        return _r("date_range", f, POLICY_REVIEW, "日期区间两处落点")
    if re.search(r"日期|时间", n):
        if _TIME_RE.search(n) and not re.search(r"日期", n):
            return _r("time_hm", f, POLICY_AUTO, "时刻")
        return _r("date_full", f, POLICY_AUTO, "日期")

    # ---- 7. 引用族（先于数值：'附件：见第 3 页' 别当数字） ----------------
    if _CITE_RE.search(n):
        return _r("source_cite", f, POLICY_REVIEW, "文献/指南出处")
    if _ATTACH_RE.search(n):
        return _r("attach_ref", f, POLICY_REVIEW, "附件/页码引用")
    if re.search(r"见第|参见|同表|同上", f.text or ""):
        return _r("cross_ref", f, POLICY_REVIEW, "交叉引用")

    # ---- 8. 数值族 -------------------------------------------------------
    if _SPEC_RE.search(n):
        return _r("text_unit", f, POLICY_AUTO, "规格/包装是带单位的文本串")
    if _MONEY_CN_RE.search(n):
        return _r("number_money_cn", f, POLICY_REVIEW, "大写金额需与小写一致")
    if _MONEY_RE.search(n):
        return _r("number_money", f, POLICY_AUTO, "金额")
    if _PERCENT_RE.search(n):
        return _r("number_percent", f, POLICY_AUTO, "百分比")
    if _RATIO_RE.search(n):
        return _r("number_ratio", f, POLICY_REVIEW, "比例")
    if _ID_RE.search(n):
        return _r("text_id_card", f, POLICY_REVIEW, "证件号格式需校验")
    # 邮编先于编号：'邮政编码' 里含“编码”，落到 _CODE_RE 会被当成自由格式编号。
    if _ZIP_RE.search(n):
        return _r("text_zip", f, POLICY_AUTO, "邮编/区号定长数字")
    if _CODE_RE.search(n):
        return _r("text_code", f, POLICY_REVIEW, "编号有格式约束")
    if _NUM_LABEL_RE.search(n):
        if _UNIT_SUFFIX_RE.search(n):
            return _r("number_unit", f, POLICY_AUTO, "数值带单位")
        return _r("number_int", f, POLICY_AUTO, "数值")

    # ---- 9. 文本族 -------------------------------------------------------
    if _MAIL_RE.search(n):
        return _r("text_email", f, POLICY_AUTO, "邮箱")
    if _PHONE_RE.search(n):
        return _r("text_phone", f, POLICY_AUTO, "电话")
    if _ADDR_RE.search(n):
        return _r("text_addr", f, POLICY_AUTO, "地址")
    if _PERSON_RE.search(n):
        return _r("text_name_person", f, POLICY_AUTO, "人名")
    if _ORG_RE.search(n):
        return _r("text_name_org", f, POLICY_AUTO, "机构名")
    if _URL_RE.search(n):
        return _r("text_url", f, POLICY_REVIEW, "网址/路径")
    if _LONG_TEXT_RE.search(n) or f.long_text or f.rows >= 2:
        return _r("text_long", f, POLICY_AUTO, "长文本区")
    if _UNIT_SUFFIX_RE.search(n):
        return _r("text_unit", f, POLICY_AUTO, "文字带单位")
    # 有标签又前面都没命中：默认当短文本填。不能一律兜底 unknown，
    # 否则 '剂型'、'贮存的要求' 这种正常空格位也会被当成“不认识”。
    if (f.blank_target or f.label or f.carrier in ("cell_label_blank", "cell_own_trailing",
                                                  "cell_inline_pair", "underline_run",
                                                  "para_inline", "para_trailing")):
        return _r("text_short", f, POLICY_AUTO,
                  "完形填空补文本" if (f.underline or f.carrier in ("underline_run",
                                                                    "para_inline"))
                  else "空格填文本")

    # ---- 10. 兜底：不认识就未审，绝不默认成可写 ---------------------------
    return _r("unknown", f, POLICY_REVIEW, "现有判据未命中")


def underline_runs(text: str) -> int:
    """可见下划线空位段数（'＿' 全角与 '_' 半角都算）。"""
    return len(_UNDERLINE_RE.findall(text or ""))


def annotate(kind: str, label: str = "", text: str = "", options: int = 0,
             paren_blanks: int = 0, blank_target: bool = False,
             long_text: bool = False, rows: int = 1, col_header: str = "",
             structure_hint: str = "", carrier: Optional[str] = None,
             marks: Optional[int] = None, boxes: Optional[int] = None,
             field_codes: int = 0, control: str = "") -> dict:
    """提取分支的统一打标入口：由 kind 推载体，再走保守优先级的分类器。

    只读候选已有的信息，不改置信度也不改 mode——这是“加类型”而不是“改判定”，
    旧语料的落库结果才能逐字不变。
    """
    c = carrier or KIND_TO_CARRIER.get(kind, "unknown")
    auto_boxes, auto_marks = count_glyphs(text or "")
    f = Facts(text=text or "", label=label or "", carrier=c,
              boxes=auto_boxes if boxes is None else boxes,
              marks=auto_marks if marks is None else marks,
              options=options, paren_blanks=paren_blanks,
              underline=underline_runs(text or ""),
              blank_target=blank_target, long_text=long_text, rows=rows,
              col_header=col_header, structure_hint=structure_hint,
              field_codes=field_codes, control=control)
    return classify(f)


def _mech_slot(f: Facts) -> str:
    """机制型载体/控件子型 -> 答案类型；控件里带日期字样的升一档到 control_date。

    载体这一路可能给不出答案（提取分支的 kind 里压根没有「域代码」这一类），
    那就按事实兜底：带域就是 Word 每次打开重算的自动值，带控件就是控件绑定文本。
    兜回文本族等于让写入器往域上写字面量，是把自动能力永久关掉。
    """
    slot = CONTROL_SLOT_BY_KIND.get(f.control or "") or CONTROL_SLOT_BY_CARRIER.get(f.carrier, "")
    if not valid_slot(slot):
        if f.field_codes:
            slot = "auto_field_value"
        elif f.control or f.carrier == "bookmark_slot":
            slot = "control_text"
        else:
            slot = "unknown"
    if slot == "control_text" and (f.carrier == "date_skeleton"
                                   or re.search(r"日期|时间|年.*月.*日", f.probe or "")):
        slot = "control_date"
    return slot


def _r(slot: str, f: Facts, policy: str, why: str) -> dict:
    return {"slot": slot,
            "structure": f.structure_hint or _structure_of(f),
            "policy": policy or default_policy(slot),
            "carrier": f.carrier,
            "why": why,
            "slot_name": slot_label(slot)}


def _structure_of(f: Facts) -> str:
    """从载体与格内换行数粗判提问结构；一表多问/矩阵由调用方显式提示。"""
    if f.options >= 2 or f.boxes >= 2:
        return "single"
    if f.carrier == "cell_inline_pair":
        return "multi_question_cell"
    if f.carrier in ("vmerge_group",) or f.rows >= 2:
        return "label_span"
    return "single"
