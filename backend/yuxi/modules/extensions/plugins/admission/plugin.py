"""为入院申请表 Skill 装配报表模板工具。"""

from yuxi.modules.extensions.plugins.base import YuxiPlugin
from yuxi.modules.extensions.tools.builtin.report_templates import fill_report_template, get_report_template, list_report_templates


class AdmissionFormPlugin(YuxiPlugin):
    """激活表单流程后提供查询和填写报表能力。"""

    plugin_id = "admission-form-fill"
    entry_skill = plugin_id
    name = "入院申请表"
    description = "使用产品事实与已登记模板填写入院申请表。"
    skills = (entry_skill,)
    tools = (list_report_templates, get_report_template, fill_report_template)
