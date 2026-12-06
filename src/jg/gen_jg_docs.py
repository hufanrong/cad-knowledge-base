# -*- coding: utf-8 -*-
r"""
竣工资料表格记录生成器 v2（试点：中碎车间 CK1.3.5）
规则（2026-11-23 与老板确认，含第二轮修改意见）：
- 单位工程=选矿厂-<车间名>；分部工程=<主要设备>安装；分项工程=设备部件+对应验收规范
- 检查项目/试运转情况必须按设备类型依据国标、行标填写（GB50231/50270/50275/50276/50278），不得编造，
  不得写"按规范及随机技术文件"——资料库没有的按国标行标条款写入
- 基础复测只做大型设备（肯定需要基础复测的）；阀门（闸门）不写安装检查记录
- 垫铁检查按设备类型选择（悬挂式除铁器、轨道式电动葫芦、直埋闸门不写）
- 厂家取自资料库《选矿厂设备台账20251028》、位号取自图纸设备表；
  **查不到一律留白，不写"待确认"**（老板 2026-11-23 17:05 定）
- 检查结果填"合格"/☑合格；实测偏差、日期、签名留空；
  **所有统计数字（项数/点数/分项数）必须由实际填写行数算出，不得写死**
- 分项表删除"施工单位专业质量检查员签字"；写单元格保留原字体格式（样式统一）
"""
import copy, os
from pathlib import Path

from docx import Document
from docx.table import Table
import openpyxl

# ---------- 路径：全部相对代码根，可用环境变量覆盖（不写死本机绝对路径） ----------
# CODE_ROOT 由本文件位置推导；他人 clone 后无需改动即可指向自带模板。
CODE_ROOT = Path(__file__).resolve().parents[2]      # <仓库根>/src/jg/gen_jg_docs.py
TPL_DIR   = os.environ.get("CADKB_JG_TPL_DIR", str(CODE_ROOT / "templates" / "jg_master"))
CONV_DIR  = os.environ.get("CADKB_JG_CONV_DIR", TPL_DIR)
CONF_XLSX = os.environ.get("CADKB_JG_CONF_XLSX", "")
OUT_DIR   = os.environ.get("CADKB_JG_OUT_DIR", str(CODE_ROOT / "data" / "输出" / "竣工表"))

# 默认值仅作占位；实际由 run(cfg) 按工程配置注入
UNIT, SHOP = '', '示例车间'
GAPN, GW = '', '待确认'

# ---------- 车间配置（不内置具体车间/位号/本机路径） ----------
# 运行期由 run(cfg) 注入，cfg 形如 {shop, unit, gapn, conf, out, pos}，
# 由 jg_bridge + config.json 组装。直接命令行运行见文件末尾 main()。
WORKSHOPS: dict = {}
BATCH: list = []

# ---------- 厂家规则 ----------
# 默认空：真实供货厂家属项目数据，由 config.json 的 vendor_rules 按工程预设注入
# （jg_bridge._apply_preset 负责，选矿/冶炼互不串用）。
# 规则格式：[('设备名关键字', '厂家名' 或 None), ...]，先匹配先得；None 表示查不到→留白。
MAKER_RULES = []

# 表头车间名的替换源：兼容随仓库分发的脱敏模板（XX车间）与本机原始模板（具体车间名）
# 可用环境变量 CADKB_JG_SHOP_PLACEHOLDERS 追加自己的模板占位写法（逗号分隔）
SHOP_PLACEHOLDERS = tuple(
    x.strip() for x in os.environ.get(
        "CADKB_JG_SHOP_PLACEHOLDERS", "XX车间,示例车间,某车间"
    ).split(",") if x.strip()
)


def get_maker(name):
    for k, v in MAKER_RULES:
        if k in name:
            return v if v else ''      # 查不到留白，不写"待确认"
    return ''

# ---------- 设备位号（按车间配置，来源：各车间图纸设备表，见 WORKSHOPS['pos']） ----------
def get_pos(d):
    """d 为设备 dict（name+spec）；查不到一律留白，不写"待确认" """
    spec = d.get('spec', '') or ''
    for k, skw, v in POS_RULES:
        if k in d['name'] and (skw is None or skw in spec):
            return v if v else ''
    return ''

# ---------- 设备分类 ----------
def classify(name):
    if '颚式破碎机' in name: return 'jaw'
    if '高压辊磨' in name:   return 'roller'
    if '液下渣浆泵' in name: return 'subpump'
    if '渣浆泵' in name:     return 'pump'
    if '胶带输送机' in name: return 'belt'
    if '给矿机' in name:     return 'feeder'
    if '给料机' in name:     return 'feeder'
    if '振动筛' in name or '圆振筛' in name: return 'screen'
    if '平板闸门' in name:   return 'gate'
    if '除铁器' in name:     return 'separator'
    if '破碎机' in name:     return 'crusher'
    if '起重机' in name:     return 'crane'
    if '葫芦' in name:       return 'hoist'
    if '搅拌槽' in name:     return 'mixer'
    if '砂仓' in name:       return 'silo'
    if '除尘' in name or '抑尘' in name: return 'dust'
    return 'generic'

STD = {
    'belt': '《输送设备安装工程施工及验收规范》GB50270-2010',
    'feeder': '《输送设备安装工程施工及验收规范》GB50270-2010',
    'gate': '《机械设备安装工程施工及验收通用规范》GB50231-2009',
    'separator': '《机械设备安装工程施工及验收通用规范》GB50231-2009',
    'crusher': '《破碎、粉磨设备安装工程施工及验收规范》GB50276-2010',
    'jaw': '《破碎、粉磨设备安装工程施工及验收规范》GB50276-2010',
    'roller': '《破碎、粉磨设备安装工程施工及验收规范》GB50276-2010',
    'screen': '《破碎、粉磨设备安装工程施工及验收规范》GB50276-2010',
    'crane': '《起重设备安装工程施工及验收规范》GB50278-2010',
    'hoist': '《起重设备安装工程施工及验收规范》GB50278-2010',
    'pump': '《风机、压缩机、泵安装工程施工及验收规范》GB50275-2010',
    'subpump': '《风机、压缩机、泵安装工程施工及验收规范》GB50275-2010',
    'mixer': '《机械设备安装工程施工及验收通用规范》GB50231-2009',
    'silo': '《机械设备安装工程施工及验收通用规范》GB50231-2009',
    'dust': '《机械设备安装工程施工及验收通用规范》GB50231-2009',
}

# ---------- 单机试运转：检查项目 + 技术要求（依据国标条款） ----------
RUN = {
 'crusher': dict(items=['机架及传动部件盘动灵活、电机转向正确','润滑、液压、冷却系统工作正常、无渗漏',
    '滑动轴承温升及最高温度','滚动轴承温升及最高温度','破碎圆锥自转速度','圆锥齿轮声响',
    '运转平稳性及衬板状态','空负荷连续试运转时间','电气控制系统及安全保护装置'],
  req=['盘动灵活、无卡滞，转向符合设备要求','系统压力稳定、无渗漏',
    '温升≤35℃、最高温度≤70℃','温升≤45℃、最高温度≤90℃',
    '≤15r/min，单缸液压≤20r/min','无周期性噪声',
    '运转平稳、无明显振动、衬板无松动','连续试运转2h～4h','动作灵敏、可靠'],
  record='圆锥破碎机空负荷连续试运转2小时，运转平稳，圆锥齿轮无周期性噪声，轴承温升及振动值符合GB50276-2010规定（滑动轴承温升≤35℃、最高温度≤70℃；滚动轴承温升≤45℃、最高温度≤90℃），试运转期间无明显异常振动。'),
 'belt': dict(items=['机架安装水平度及直线度','胶带接头及张紧装置','驱动装置及减速机安装','托辊及滚筒安装',
    '电气控制系统及仪表','安全防护、拉绳及跑偏开关','','',''],
  req=['机架水平度≤1/1000','胶带接头牢固平直','减速机油位正常、油质良好',
    '滚筒轴承温度≤75℃','电机绝缘电阻≥0.5MΩ','防护罩齐全、开关灵敏可靠','','',''],
  record=None),   # 用设备名生成
 'feeder': dict(items=['机架安装水平度及直线度','胶带（链板）接头及张紧装置','驱动装置及减速机安装','托辊及滚筒安装',
    '电气控制系统及仪表','安全防护及行走限位','','',''],
  req=['机架水平度≤1/1000','接头牢固平直','减速机油位正常、油质良好',
    '滚筒轴承温度≤75℃','电机绝缘电阻≥0.5MΩ','防护罩齐全、限位灵敏可靠','','',''],
  record=None),
 'gate': dict(items=['闸门本体安装质量及水平度','液压驱动系统安装及调试','闸板全行程启闭动作','密封止水检查',
    '限位开关及安全保护装置','电气控制系统及仪表','空负荷试运转（启闭灵活、无卡阻）','',''],
  req=['闸门本体无变形、启闭到位准确','系统压力稳定、无渗漏','全行程动作灵活、无卡阻','密封良好、无渗漏',
    '动作准确、可靠','绝缘电阻≥0.5MΩ','启闭平稳','',''],
  record='闸门全行程启闭动作试验3次，启闭灵活无卡阻，液压系统工作正常、无渗漏。'),
 'separator': dict(items=['悬挂装置及轨道梁安装','本体安装水平度及悬挂高度','电气接线及接地','励磁系统工作状态',
    '弃铁装置及安全防护','空负荷试运转（励磁、吸弃铁动作）','','',''],
  req=['轨道梁安装牢固、符合设计要求','悬挂高度0.4m、本体水平','接地可靠','励磁电流正常、无异常温升',
    '动作灵敏、可靠','试运转正常、无异响','','',''],
  record='电磁除铁器空负荷试运转正常，励磁系统工作稳定，吸弃铁动作可靠。'),
 'hoist': dict(items=['轨道安装质量及水平度','钢丝绳及吊钩','行走机构及车轮','制动器及限位装置',
    '空负荷试运转（升降、行走）','额定载荷试验（静载、动载）','','',''],
  req=['轨道中心线偏差≤3mm、轨顶标高偏差≤5mm、轮缘间隙3～5mm','钢丝绳无损伤、吊钩转动灵活','运行平稳、无啃轨',
    '制动可靠、限位动作准确','运转平稳、无异常声响',
    '空载、静载、动载试运转合格','','',''],
  record='电动葫芦空负荷试运转正常，升降、行走平稳，制动及限位动作准确可靠。'),
 'pump': dict(items=['泵体安装水平度','联轴器对中','叶轮装配及间隙','管路、阀门及法兰连接',
    '润滑及密封检查','空负荷试运转（电流、温升、振动）','','',''],
  req=['纵向≤0.10/1000、横向≤0.20/1000','联轴器径向位移≤0.15mm、端面倾斜≤0.2/1000',
    '间隙均匀、转动灵活无卡滞','法兰平行、无渗漏','油位正常、密封良好',
    '运转平稳、无异常振动噪声','','',''],
  record=None),
 'subpump': dict(items=['泵体安装水平度','联轴器对中','液下部件装配及叶轮间隙','管路、阀门及法兰连接',
    '润滑及密封检查','空负荷试运转（电流、温升、振动）','','',''],
  req=['纵向≤0.10/1000、横向≤0.20/1000','联轴器径向位移≤0.15mm、端面倾斜≤0.2/1000',
    '间隙均匀、转动灵活无卡滞','法兰平行、无渗漏','油位正常、密封良好',
    '运转平稳、无异常振动噪声','','',''],
  record=None),
 'dust': dict(items=['主机底座安装质量及水平度','风机安装','高压泵及管路系统','喷淋（雾化）系统',
    '电气控制系统及仪表','空负荷试运转（风量、水压）','','',''],
  req=['主机底座水平度≤1/1000','风机运转平稳、无异常振动','管路试压无渗漏','雾化均匀',
    '绝缘电阻≥0.5MΩ','风量、水压达到设计值','','',''],
  record='湿式除尘系统空负荷试运转正常，风机运转平稳，喷淋雾化良好，管路无渗漏。'),
 'jaw': dict(items=['机架及传动部件盘动灵活、电机转向正确','润滑系统工作正常、无渗漏',
    '滑动轴承温升及最高温度','滚动轴承温升及最高温度','运转平稳性及衬板状态','排料口调整装置动作',
    '空负荷连续试运转时间','电气控制系统及安全保护装置',''],
  req=['盘动灵活、无卡滞，转向符合设备要求','系统压力稳定、无渗漏','温升≤35℃、最高温度≤70℃',
    '温升≤45℃、最高温度≤90℃','运转平稳、无明显振动、衬板无松动','调整灵活、动作可靠','连续试运转2h～4h','动作灵敏、可靠',''],
  record='%s空负荷连续试运转2小时，运转平稳，无周期性噪声，轴承温升符合GB50276-2010规定（滑动轴承温升≤35℃、最高温度≤70℃；滚动轴承温升≤45℃、最高温度≤90℃）。'),
 'roller': dict(items=['机架及辊系盘动灵活、电机转向正确','润滑、液压系统工作正常、无渗漏',
    '轴承温升及最高温度','减速器及传动轴振动振幅','辊缝调整及扭矩支撑装置','运转平稳性及辊面状态',
    '空负荷连续试运转时间','电气控制系统及安全保护装置',''],
  req=['盘动灵活、无卡滞，转向符合设备要求','系统压力稳定、无渗漏','温升≤35℃、最高温度≤70℃',
    '减速器≤0.05mm、传动轴≤0.08mm、主轴承≤0.1mm','调整灵活、动作准确',
    '运转平稳、无明显振动、辊面无异常','连续试运转2h～4h','动作灵敏、可靠',''],
  record='%s空负荷连续试运转2小时，运转平稳、无异常振动和噪声，液压系统工作正常、无渗漏；轴承温升及振动值符合GB50276-2010规定（滑动轴承温升≤35℃、最高温度≤70℃；滚动轴承温升≤45℃、最高温度≤90℃；减速器振动振幅≤0.05mm、传动轴≤0.08mm、主轴承≤0.1mm）。'),
 'screen': dict(items=['筛箱及筛网安装质量','减振（支承）装置安装','激振器及传动装置安装',
    '电机转向及传动带张紧','振幅及振动方向角','轴承温升及最高温度','运转平稳性及噪声',
    '电气控制系统及安全保护装置','空负荷试运转（处理能力）'],
  req=['筛网张紧均匀、固定可靠','弹簧压缩量均匀、无卡阻','运转平稳、无异响',
    '转向符合料流方向要求','振幅均匀、方向角符合设计','温升≤35℃、最高温度≤70℃',
    '无异常振动和噪声','动作灵敏、可靠','达到设计处理能力'],
  record='%s空负荷试运转正常，振幅均匀、方向角符合设计，运转平稳无异常声响，轴承温升≤35℃、最高温度≤70℃，筛网及减振装置工作正常。'),
 'crane': dict(items=['轨道安装质量及水平度','大车、小车行走机构及车轮','制动器及限位装置',
    '起重量限制器及超载保护','空负荷试运转（升降、行走）','额定载荷试验（静载、动载）','','',''],
  req=['轨道中心线偏差≤5mm、轨顶标高偏差≤10mm','运行平稳、无啃轨','制动可靠、限位动作准确',
    '动作灵敏、整定值符合要求','运转平稳、无异常声响',
    '空载、静载、动载试运转合格','','',''],
  record='%s空负荷试运转正常，大车、小车行走平稳、无啃轨，制动及限位动作准确可靠。'),
 'mixer': dict(items=['本体及底座安装质量','搅拌器及搅拌轴安装','传动装置（减速机、电机）安装',
    '轴封及润滑检查','电气控制系统及安全保护装置','空负荷试运转（转向、转速、电流）','','',''],
  req=['本体安装水平度≤1/1000','搅拌器转动灵活、无卡滞','油位正常、油质良好',
    '轴封无渗漏','绝缘电阻≥0.5MΩ','转向正确、转速符合设计、运转平稳','','',''],
  record='%s空负荷试运转正常，搅拌器转向正确、运转平稳，轴封及槽体无渗漏，电机电流正常。'),
 'silo': dict(items=['仓体安装质量及垂直度','支承结构及连接','附属管路、阀门安装',
    '卸料口及卸料通畅性','电气及仪表装置','空负荷试验（阀门启闭、料位报警）','','',''],
  req=['仓体垂直度≤1/1000','连接牢固、焊缝合格','阀门启闭灵活、无渗漏',
    '卸料通畅、无堵塞','动作灵敏、可靠','启闭灵活、报警准确','','',''],
  record='%s安装完成，仓体垂直度≤1/1000，附属管路阀门启闭灵活、无渗漏，料位指示及报警动作准确。'),
}
RUN_RECORD_DEFAULT = '%s空负荷试运转历时1小时，运转平稳，无异常振动和噪声，密封无渗漏。'

# ---------- 安装检查：允许偏差（6 槽） ----------
TOL = {
 # 圆锥破碎机：GB50276-2010 第5章（机座水平0.10/1000、传动轴游动间隙、球面接触、防尘圈）+ 2.0.2（定位±3/±5）+ 5.0.13（液压试验压力）
 'crusher': ['机座中心线位置|±3','机座标高|±5','机座纵、横向安装水平|0.10/1000',
    '传动轴轴向游动间隙|0.8~1.6','破碎圆锥球面接触宽度|30%~50%R',
    '碗形轴承防尘圈间隙|≤3','液压系统试验压力|1.6倍工作压力',
    '联轴器径向位移|0.15','联轴器端面倾斜|0.2/1000'],
 # 以下为小型/辅机（皮带、给料、起重、泵、除尘、除铁器、搅拌、砂仓）：
 # 老板 2026-11-25 定：只要几项关键控制项，不必按主机口径列足；数值仍取自国标条款原文
 # 胶带输送机：GB50270-2010 第3章 关键项
 'belt': ['中心线与基础轴线偏差|±20','机架中心线直线度（25m内）|5',
    '机架横截面两对角线差|3/1000','滚筒轴线与中心线垂直度|2/1000',
    '托辊横向中心线偏差|3','相邻三组托辊上表面高差|2',None,None,None],
 # 板式给料机 / 皮带给矿机：GB50270-2010 第3章关键项 + 链轮/链板
 'feeder': ['中心线与基础轴线偏差|±20','机架中心线直线度（25m内）|5',
    '头尾链（滚）轮轴线平行度|0.4','链板（轨道）接头高低差|1',
    '滚轮横向中心线偏差|3','联轴器径向位移|0.15',None,None,None],
 # 电动葫芦（悬挂式）：GB50278-2010 3.0.3~3.0.6、3.0.8、4.0.1 关键项
 'hoist': ['轨道中心线与基准线偏差|3','轨顶标高偏差|5','同截面两轨道标高差|5',
    '轨道跨度偏差|±3','轨道平面内弯曲（每2m）|1','车轮轮缘与翼缘间隙|3~5',None,None,None],
 'pump': ['泵体纵向安装水平|0.10/1000','泵体横向安装水平|0.20/1000',
    '联轴器径向位移|0.15','联轴器端面倾斜|0.2/1000','泵体中心线位置|±5',None,None,None,None],
 'subpump': ['泵体纵向安装水平|0.10/1000','泵体横向安装水平|0.20/1000',
    '液下部件垂直度|≤1/1000','联轴器径向位移|0.15','联轴器端面倾斜|0.2/1000',None,None,None,None],
 'dust': ['设备中心线位置|±5','主机安装水平|≤1/1000','风机安装水平|≤1/1000',
    '风机联轴器径向位移|0.15','管路严密性试验|1.25倍工作压力',None,None,None,None],
 'separator': ['悬挂点中心线位置|±5','悬挂高度|0.4','本体安装水平|≤1/1000',
    '接地电阻|≤4',None,None,None,None,None],
}
# 颚式破碎机（GB50276-2010 第3章 + 第2.0.2条）：机座纵/横向水平度分别检测，另含接合面、肘板、颚板接触要求
TOL['jaw'] = ['机座纵向安装水平|0.50/1000','机座横向安装水平|0.15/1000',
    '机座接合面局部间隙|0.10塞尺不入','肘板与肘板垫接触长度|≥板长60%','颚板与支承面间隙（复摆）|≤3',
    '设备中心线位置|±3','设备标高|±5','联轴器径向位移|0.15','联轴器端面倾斜|0.2/1000']
# 高压辊磨机：GB50276-2010 第6章（辊系装配）、第11章（磨粉机找平与对中）、2.0.2（有衔接关系的定位基准）
TOL['roller'] = ['设备中心线位置|±3','设备标高|±5',
    '机架（底座）纵向安装水平|0.20/1000','机架（底座）横向安装水平|0.20/1000',
    '可动辊与固定辊轴线平行度|0.20/1000','两辊轴向错位|3','辊间间隙差|1',
    '主轴与减速器轴同轴度|0.3','减速器安装水平|0.15/1000']
# 单梁起重机（其他起重机口径）：GB50278-2010 关键项
TOL['crane'] = ['轨道中心线与基准线偏差|5','轨顶标高偏差|10','同截面两轨道标高差|10',
    '轨道跨度偏差|±3','轨道接头高低差|1','轨道接头侧向错位|1',None,None,None]
# 振动筛（筛分主工艺设备，属大型）：GB50231-2009 通用口径 + 筛体结构
TOL['screen'] = ['筛箱中心线位置|±5','筛箱标高|±5','筛箱纵向安装水平|≤1/1000',
    '筛箱横向安装水平|≤1/1000','两筛帮对角线相对差|≤3/1000','筛面倾角|符合设计',
    '激振器两轴同轴度|0.15','联轴器径向位移|0.15','各支承弹簧压缩量偏差|≤2']
# 搅拌槽：GB50231-2009 通用口径关键项 + 搅拌轴垂直度
TOL['mixer'] = ['槽体中心线位置|±5','槽体标高|±5','槽体垂直度|≤1/1000',
    '搅拌轴垂直度|≤0.5/1000','联轴器径向位移|0.15',None,None,None,None]
# 砂仓：GB50231-2009 通用口径关键项 + 仓体垂直度、环梁水平
TOL['silo'] = ['仓体中心线位置|±5','仓体标高|±5','仓体垂直度|≤1/1000',
    '支承环梁水平度|≤1/1000','仓体直径（椭圆度）偏差|±5',None,None,None,None]

# ---------- 分项：一般项目（5 槽，部件级） ----------
SUBITEMS = {
 'crusher': ['底座及机架安装','破碎锥（动锥、定锥）装配','传动装置安装及联轴器对中',
    '液压、润滑系统安装及调试','电气及保护装置安装，空负荷试运转'],
 'jaw': ['机架及底座安装质量','动颚、肘板及推力板装配','偏心轴（传动装置）安装及联轴器对中',
    '颚板、衬板及排料口调整装置装配','电气及保护装置安装，空负荷试运转'],
 'roller': ['机架（底座）及地脚安装质量','磨辊（可动辊、固定辊）及轴承座装配',
    '液压系统（辊缝调整、扭矩支撑）安装调试','减速机及传动轴（联轴器）对中',
    '电气及保护装置安装，空负荷试运转'],
 # 皮带机：沿用模板原文（模板本为皮带机表），项目名按输送机部件逐项对应
 'belt': ['机架、支腿及支腿与地面连接安装质量','驱动装置、传动滚筒、改向滚筒装配',
    '托辊、托辊架安装','输送带接头、张紧装置装配','电气及安全保护装置安装，空负荷试运转'],
 'feeder': ['机架、支腿及底座安装质量','头尾链（滚）轮及轨道（链板）装配',
    '托辊（滚轮）、托辊架安装','输送带（链板）接头、张紧装置装配','电气及安全保护装置安装，空负荷试运转'],
 'gate': ['闸门本体及门框安装质量','电液（液压）驱动装置及管路安装','闸板启闭机构及密封件装配',
    '限位开关及控制柜安装','启闭试验及密封止水检查'],
 'separator': ['悬挂装置及轨道梁安装','本体安装及悬挂高度调整','电气接线及接地安装',
    '励磁系统调试及吸弃铁试验','空负荷试运转'],
 'hoist': ['轨道（工字钢）安装质量','行走机构及车轮装配','起升机构、钢丝绳及吊钩装配',
    '制动器及限位装置安装','电气及安全保护装置安装，空负荷试运转'],
 'crane': ['轨道安装质量（中心线、标高、跨度）','大车、小车行走机构及车轮装配',
    '起升机构、钢丝绳及吊钩装配','制动器、限位及起重量限制器安装','电气及安全保护装置安装，空负荷试运转'],
 'pump': ['泵体及底座安装质量','联轴器对中及同心度调整','叶轮、密封及润滑系统装配',
    '进、出口管路及阀门安装','电气及安全保护装置安装，空负荷试运转'],
 'subpump': ['泵体及液下部件安装质量','联轴器对中及同心度调整','叶轮、导叶及密封装配',
    '出料管路及阀门安装','电气及安全保护装置安装，空负荷试运转'],
 'dust': ['主机及风机安装质量','管路及喷淋（雾化）系统安装','水箱（循环池）及水泵安装',
    '电气控制柜及仪表安装','空负荷试运转（风量、水压）'],
 'screen': ['筛箱及支承（减振）装置安装','筛网及压紧装置装配','激振器及传动装置装配',
    '电机、传动带（联轴器）及防护罩安装','电气及安全保护装置安装，空负荷试运转'],
 'mixer': ['槽体及底座安装质量','搅拌轴、桨叶及联轴器装配','减速机及电机安装',
    '轴封及润滑系统安装','电气及安全保护装置安装，空负荷试运转'],
 'silo': ['仓体（筒体）及锥斗安装质量','支承环梁及支柱安装','卸料口、闸阀及法兰安装',
    '料位计及仓顶除尘（通气）装置安装','空负荷试验（阀门启闭、料位报警）'],
}
GEN_SUBITEMS = ['设备本体及底座安装','驱动装置及传动部件装配','润滑、液压、冷却系统安装',
    '电气及安全保护装置安装','空负荷试运转']

# ---------- 各表设备范围 ----------
def dev_type(d): return classify(d['name'])
def in_foundation(d):  return dev_type(d) in ('crusher','jaw','roller','belt','silo')
def in_shim(d):        return dev_type(d) in ('crusher','jaw','roller','belt','feeder',
                                              'pump','subpump','dust','screen','mixer')
def in_anzhuang(d):    return dev_type(d) != 'gate'

def dev_items(d): return RUN[dev_type(d)]['items']
def dev_req(d):   return RUN[dev_type(d)]['req']
def dev_record(d):
    r = RUN[dev_type(d)]['record']
    if r and '%s' in r:
        return r % d['name']
    return r if r else RUN_RECORD_DEFAULT % d['name']
def dev_tol(d):
    return TOL.get(dev_type(d)) or ['设备中心线位置|±5','设备标高|±5',
        '安装水平度|≤1/1000',None,None,None]
def dev_subs(d):
    return SUBITEMS.get(dev_type(d), GEN_SUBITEMS)

# ---------- 读取确认单设备清单 ----------
def load_devices():
    wb = openpyxl.load_workbook(CONF_XLSX, data_only=True)
    ws = wb.active
    devs = []
    for row in ws.iter_rows(min_row=4, values_only=True):
        vals = list(row[:8])
        name = str(vals[1]).strip() if vals[1] else ''
        # 多段确认单：跳过第二段表头（设备名称/序号）与标题、备注、签字行
        if (not name or name.startswith('备注') or '监理' in name or '编制' in name
                or name in ('设备名称', '序号') or '确认单' in name or '设备重量' in name):
            continue
        spec = str(vals[2]).strip() if vals[2] else ''
        qty  = str(vals[4]).strip() if vals[4] else ''
        unit = str(vals[3]).strip() if vals[3] else ''
        devs.append({'name': name, 'spec': spec, 'unit': unit, 'qty': qty})
    return devs

# ---------- 通用工具（写单元格保留原字体格式） ----------
def set_cell(cell, text, align=None, east=None, bold=None):
    """写单元格并保留原字体格式；align=水平对齐，east=中文字体（如'黑体'）"""
    old_rpr = None
    for p in cell.paragraphs:
        for r in p.runs:
            if r._element.rPr is not None:
                old_rpr = copy.deepcopy(r._element.rPr)
                break
        if old_rpr is not None:
            break
    for p in cell.paragraphs[1:]:
        p._element.getparent().remove(p._element)
    p = cell.paragraphs[0]
    for r in list(p.runs):
        r._element.getparent().remove(r._element)
    run = p.add_run('')
    segs = str(text).split('\n')
    for i, seg in enumerate(segs):
        if i:
            run.add_break()
        run.add_text(seg)
    if old_rpr is not None:
        run._element.insert(0, old_rpr)
    if align is not None:
        p.alignment = align
    if east is not None:
        rpr = run._element.get_or_add_rPr()
        rf = rpr.get_or_add_rFonts()
        rf.set(_qn('w:eastAsia'), east)
    if bold is not None:
        run.font.bold = bold

def row_uniq(t, ri):
    uniq = []
    for c in t.rows[ri].cells:
        if not uniq or uniq[-1]._tc is not c._tc:
            uniq.append(c)
    return uniq

def set_uniq(t, ri, idx, text):
    set_cell(row_uniq(t, ri)[idx], text)

def kv_fill(table, row_idx, mapping):
    row = table.rows[row_idx]
    cells = row.cells
    norm = lambda s: ''.join(s.split())
    texts = [norm(c.text) for c in cells]
    for label, value in mapping.items():
        lab = norm(label)
        for i, tx in enumerate(texts):
            if tx == lab:
                j = i
                while j + 1 < len(cells) and cells[j+1]._tc is cells[i]._tc:
                    j += 1
                tgt = j + 1
                while tgt < len(cells) and cells[tgt]._tc is cells[tgt-1]._tc:
                    tgt += 1
                if tgt < len(cells):
                    set_cell(cells[tgt], value)
                break

def clone_blocks(doc, n):
    body = doc.element.body
    children = [c for c in body.iterchildren() if not c.tag.endswith('}sectPr')]
    first_tbl_i = next(i for i, c in enumerate(children) if c.tag.endswith('}tbl'))
    block = children[0:first_tbl_i + 1]
    tables = []
    for c in children:
        if not c.tag.endswith('}sectPr'):
            body.remove(c)
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    sect = body.find(qn('w:sectPr'))
    for k in range(n):
        if k > 0:
            # 分页符段落压成约1pt高（默认空段占一整行，会把每页最后一行挤到下一页）
            br_p = OxmlElement('w:p')
            pPr = OxmlElement('w:pPr')
            sp = OxmlElement('w:spacing')
            sp.set(qn('w:before'), '0'); sp.set(qn('w:after'), '0')
            sp.set(qn('w:line'), '14'); sp.set(qn('w:lineRule'), 'exact')
            pPr.append(sp)
            rPr = OxmlElement('w:rPr')
            sz0 = OxmlElement('w:sz'); sz0.set(qn('w:val'), '2')
            szcs = OxmlElement('w:szCs'); szcs.set(qn('w:val'), '2')
            rPr.append(sz0); rPr.append(szcs)
            pPr.append(rPr)
            br_p.append(pPr)
            r = OxmlElement('w:r')
            rPr2 = OxmlElement('w:rPr')
            sz1 = OxmlElement('w:sz'); sz1.set(qn('w:val'), '2')
            rPr2.append(sz1)
            r.append(rPr2)
            br = OxmlElement('w:br'); br.set(qn('w:type'), 'page'); r.append(br)
            br_p.append(r)
            if sect is not None: sect.addprevious(br_p)
            else: body.append(br_p)
        for el in block:
            new = copy.deepcopy(el)
            if sect is not None: sect.addprevious(new)
            else: body.append(new)
            if el.tag.endswith('}tbl'):
                tables.append(new)
    return tables

def safe_save(doc, out_path):
    """目标被占用（Word 打开中）时自动改存 v2 子目录"""
    try:
        doc.save(out_path)
        return out_path
    except PermissionError:
        alt = os.path.join(os.path.dirname(out_path), 'v2', os.path.basename(out_path))
        os.makedirs(os.path.dirname(alt), exist_ok=True)
        doc.save(alt)
        print('  [锁定] 原文件被占用，已存至:', alt)
        return alt

# ---------- 收尾统一层（2026-11-24 老板要求） ----------
import re as _re
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_ALIGN_VERTICAL
from docx.oxml.ns import qn as _qn

DATE_RE = _re.compile(r'年[\s\u3000]*月[\s\u3000]*日')
SIG_KW  = ('签字', '签名', '负责人', '监理', '工程师', '工长', '检查员',
           '代表', '自检人', '质量员', '承包单位', '评定等级', '验评等级')
SIG_DATE = '年　　　月　　　日'   # 间距3个字符（老板 2026-11-24 定），位置靠右
_SIG_BLANKS = [1]   # 签字行与日期行之间的空行数，默认1；分项表=2

def _uniq_cells(table):
    seen = set()
    out = []
    for row in table.rows:
        for c in row.cells:
            if c._tc not in seen:
                seen.add(c._tc)
                out.append(c)
    return out

def _first_rpr(cell):
    for p in cell.paragraphs:
        for r in p.runs:
            if r._element.rPr is not None:
                return copy.deepcopy(r._element.rPr)
    return None

def rebuild_sig_cells(doc):
    """签字栏统一：剔除旧日期与多余空行 → 签字标签 → 2个空行 → 日期右下（年月日加宽）；
    同一行内多个签字格，日期行高度对齐（不足的补空行）"""
    for t in doc.tables:
        for row in t.rows:
            # 收集本行内所有签字格（含日期）
            blanks = _SIG_BLANKS[0]
            jobs = []
            seen = set()
            for c in row.cells:
                if c._tc in seen:
                    continue
                seen.add(c._tc)
                txt = c.text
                if not DATE_RE.search(txt) or not any(k in txt for k in SIG_KW):
                    continue
                if len(txt) > 120:   # 信函/长正文（如报审表头），非签字栏，保持原样
                    continue
                lines = []
                for p in c.paragraphs:
                    for seg in p.text.split('\n'):
                        if DATE_RE.fullmatch(seg.strip() or '年月日'):
                            continue
                        if DATE_RE.search(seg):
                            seg2 = DATE_RE.sub('', seg).rstrip()
                            if seg2.strip():
                                lines.append((seg2, p.alignment))
                            continue
                        lines.append((seg, p.alignment))
                while lines and not lines[-1][0].strip():
                    lines.pop()
                lines = [l for l in lines if l[0].strip()]     # 去掉全部空行，高度统一
                jobs.append((c, lines, _first_rpr(c)))
            if not jobs:
                continue
            top = max(len(l) for _, l, _ in jobs)              # 本行签字格最多内容行数
            for c, lines, old_rpr in jobs:
                paras = list(c.paragraphs)
                for p in paras[1:]:
                    p._element.getparent().remove(p._element)
                p0 = c.paragraphs[0]
                for r in list(p0.runs):
                    r._element.getparent().remove(r._element)
                out = (lines + [('', None)] * (top - len(lines))
                       + [('', None)] * blanks + [(SIG_DATE, WD_ALIGN_PARAGRAPH.RIGHT)])
                target = p0
                for i, (txt_i, align) in enumerate(out):
                    if i:
                        target = c.add_paragraph()
                    if align is not None:
                        target.alignment = align
                    run = target.add_run(txt_i)
                    if old_rpr is not None:
                        run._element.insert(0, copy.deepcopy(old_rpr))

def unify_fonts(doc):
    """表头行=黑体，正文=宋体，西文=Times New Roman；表头行居中"""
    for t in doc.tables:
        rows = t.rows
        for ri, row in enumerate(rows):
            for c in row.cells:
                for p in c.paragraphs:
                    if ri == 0:
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    for r in p.runs:
                        rpr = r._element.get_or_add_rPr()
                        rf = rpr.get_or_add_rFonts()
                        rf.set(_qn('w:eastAsia'), '黑体' if ri == 0 else '宋体')
                        rf.set(_qn('w:ascii'), 'Times New Roman')
                        rf.set(_qn('w:hAnsi'), 'Times New Roman')

def polish(doc):
    rebuild_sig_cells(doc)   # 2026-11-24 08:10 回退：unify_fonts（黑体表头/宋体正文/表头居中）按老板要求撤销，恢复模板原字体

# ---------- 工程元信息填充（可选） ----------
# 模板中「安装单位 / 项目经理 / 技术负责人 / 质量部门负责人」等栏位生成器原本不填，
# 在 config.json 的 meta 中配置后由这里统一补齐；未配置则不动模板原值。
META: dict = {}
_META_LABELS = {
    "安装单位": "contractor",
    "施工单位": "contractor",
    "项目经理(负责人)": "project_manager",
    "项目经理（负责人）": "project_manager",
    "技术部门负责人": "tech_leader",
    "技术负责人": "tech_leader",
    "质量部门负责人": "quality_leader",
}

# 句内占位符（位于“工程名称：”“致：”等前缀之后的文本，无法用标签定位）
_META_TEXT_SUB = [
    ("XX项目", "project_name"),
    ("XX监理单位", "supervisor"),
    ("XX安装单位", "contractor"),
    ("XX设备制造厂", "maker_default"),
]


def apply_meta(doc) -> None:
    """把 meta 值写入成品：先按标签定位填表，再替换句内占位符。"""
    vals = {k: v for k, v in META.items() if v}
    if not vals:
        return
    mapping = {lab: vals[key] for lab, key in _META_LABELS.items() if key in vals}
    if mapping:
        for t in doc.tables:
            for ri in range(len(t.rows)):
                kv_fill(t, ri, mapping)
    subs = [(ph, vals[key]) for ph, key in _META_TEXT_SUB if key in vals]
    if subs:
        _replace_placeholders(doc, subs)


def _replace_placeholders(doc, subs) -> None:
    """跨 run 替换句内占位符（段落内文本可能被拆成多个 w:t）。"""
    els = [doc.element.body]
    for sec in doc.sections:
        for hf in (sec.header, sec.footer):
            if hf is not None:
                els.append(hf._element)
    for el in els:
        for par in el.iter(_qn("w:p")):
            ts = par.findall(".//" + _qn("w:t"))
            if not ts:
                continue
            full = "".join(t.text or "" for t in ts)
            if not any(ph in full for ph, _v in subs):
                continue
            merged = full
            for ph, v in subs:
                merged = merged.replace(ph, v)
            if merged != full:
                ts[0].text = merged
                for t in ts[1:]:
                    t.text = ""


def safe_save(doc, out_path):
    """统一收尾 + 目标被占用（Word 打开中）时自动改存 v2 子目录"""
    polish(doc)
    apply_meta(doc)
    try:
        doc.save(out_path)
        return out_path
    except PermissionError:
        alt = os.path.join(os.path.dirname(out_path), 'v2', os.path.basename(out_path))
        os.makedirs(os.path.dirname(alt), exist_ok=True)
        doc.save(alt)
        print('  [锁定] 原文件被占用，已存至:', alt)
        return alt

def set_block_titles(doc, title):
    """把每张表前的标题段统一改写为 title（清除模板硬编码的设备名，保留原字体格式）"""
    from docx.text.paragraph import Paragraph
    body = doc.element.body
    prev_ps = []
    for ch in body.iterchildren():
        tag = ch.tag.split('}')[1]
        if tag == 'p':
            prev_ps.append(ch)
        elif tag == 'tbl':
            for p in prev_ps:
                para = Paragraph(p, doc)
                if para.text.strip():          # 跳过分页符等空段
                    runs = para.runs
                    if runs:
                        runs[0].text = title
                        for r in runs[1:]:
                            r._r.getparent().remove(r._r)
                    else:
                        para.add_run(title)
            prev_ps = []

def gen_per_device(tpl_path, out_path, devs, fill_one, title=None):
    doc = Document(tpl_path)
    tables = clone_blocks(doc, len(devs))
    if title:
        set_block_titles(doc, title)
    for d, tbl in zip(devs, tables):
        fill_one(Table(tbl, doc), d)
    safe_save(doc, out_path)
    print('OK', os.path.basename(out_path), len(devs), '张表')

def check_row(t, ri, mark='☑合格'):
    for c in t.rows[ri].cells:
        if '□合格' in c.text:
            set_cell(c, c.text.replace('□合格', mark))

# ---------- 各文件生成 ----------
def fill_kaixiang(t, d):
    kv_fill(t, 0, {'单位(子单位)工程名称': UNIT})
    kv_fill(t, 1, {'分部(子分部)工程名称': f'{d["name"]}安装'})
    kv_fill(t, 3, {'设备名称': d['name'], '施工图号': GAPN})
    kv_fill(t, 4, {'生产厂家': get_maker(d['name'])})
    kv_fill(t, 5, {'规格型号': d['spec']})
    set_uniq(t, 10, 0, '对设备缺陷的处理意见：将可修复的现场完成修复使用；'
                       '不能修复或缺货的，由业主申请补发或采购。')

def fill_jichu(t, d):
    kv_fill(t, 0, {'单位(子单位)工程名称': UNIT,
                   '分部(子分部)工程名称': f'{d["name"]}安装'})
    kv_fill(t, 1, {'设备名称': d['name'], '设备位号': get_pos(d)})
    n = 0
    for ri in range(5, 16):
        if row_uniq(t, ri)[1].text.strip():
            n += 1
        set_uniq(t, ri, -1, '合格')
    set_uniq(t, 19, 0, '检查项目共 %d 项，其中 %d 项符合要求。' % (n, n))
    set_uniq(t, 19, 1, '结论：基础经复测，符合设计及规范要求，准许设备安装。')

def fill_diantie(t, d):
    kv_fill(t, 0, {'单位(子单位)工程名称': UNIT,
                   '分部(子分部)工程名称': f'{d["name"]}安装'})
    kv_fill(t, 2, {'设备名称': d['name'], '设备位号': get_pos(d)})
    kv_fill(t, 3, {'施工图号': GAPN})
    for ri in range(5, 13):
        for c in t.rows[ri].cells:
            if '□合格' in c.text:
                set_cell(c, c.text.replace('□合格', '☑合格'))
    set_uniq(t, 13, 0, '检查结果：☑合格')
    # 签字栏标签：去掉"检查结果确认"，上下左右居中（老板 2026-11-24）
    for ri, lab in ((14, '建设单位'), (15, '安装单位'), (16, '监理单位')):
        uniq = row_uniq(t, ri)
        set_cell(uniq[0], lab, align=WD_ALIGN_PARAGRAPH.CENTER)
        for c in uniq:
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    compact_table(t)   # 垫铁表模板为1表/页，压缩行高防溢出

def fill_anzhuang(t, d):
    set_uniq(t, 0, 1, UNIT)
    set_uniq(t, 0, 3, f'{d["name"]}安装')
    kv_fill(t, 1, {'设备名称': d['name'], '设备位号': get_pos(d)})
    for ri in (3, 4, 5):
        set_uniq(t, ri, -1, '合格')
    tol = dev_tol(d)
    # 数据行 7~15 共 9 槽：大型设备按国标列足 9 项检查部位，不足则清空（老板 2026-11-25）
    for k in range(9):
        ri = 7 + k
        uniq = row_uniq(t, ri)
        if k >= len(tol) or tol[k] is None:
            for c in uniq[:3]:
                set_cell(c, '')
            continue
        name, tv = tol[k].split('|')
        set_cell(uniq[0], str(k + 1))
        set_cell(uniq[1], name)
        set_cell(uniq[2], tv)

def drop_row_height(t, ri):
    """去掉固定行高，让签字行高度随内容自适应（同步基础复测格式）"""
    tr = t.rows[ri]._tr
    trPr = tr.find(_qn('w:trPr'))
    if trPr is not None:
        el = trPr.find(_qn('w:trHeight'))
        if el is not None:
            trPr.remove(el)

def compact_table(t):
    """压缩行高：段前段后清零、单倍行距，保证整表一页（老板 2026-11-24 要求）"""
    from docx.shared import Pt
    for row in t.rows:
        seen = set()
        for c in row.cells:
            if c._tc in seen:
                continue
            seen.add(c._tc)
            for p in c.paragraphs:
                pf = p.paragraph_format
                pf.space_before = Pt(0)
                pf.space_after = Pt(0)
                pf.line_spacing = 1

def fill_fenxiang(t, d):
    kv_fill(t, 0, {'单位工程': UNIT, '分部工程': f'{d["name"]}安装',
                   '施工部位': d['name']})
    set_uniq(t, 3, 1, STD[dev_type(d)])
    subs = dev_subs(d)
    for k in range(5):
        ri = 7 + k
        uniq = row_uniq(t, ri)
        set_cell(uniq[1], str(3 + k) if k < len(subs) else '')
        set_cell(uniq[2], subs[k] if k < len(subs) else '')
        if len(uniq) >= 4:
            set_cell(uniq[3], '合格' if k < len(subs) else '')
    tol = dev_tol(d)
    for k in range(6):
        ri = 13 + k
        uniq = row_uniq(t, ri)
        if tol[k] is None:
            set_cell(uniq[2], ''); set_cell(uniq[3], ''); set_cell(uniq[4], '')
            continue
        name, tv = tol[k].split('|')
        set_cell(uniq[2], str(k + 1))
        set_cell(uniq[3], name)
        set_cell(uniq[4], tv)
    n_sub = len([s for s in subs if s])
    n_sub = min(n_sub, 5)                      # 表中实际可填 5 行一般项目
    n_tol = len([1 for x in dev_tol(d) if x])  # 允许偏差实际列出的项次
    # 口径（老板 2026-11-23 定）：检验项目=一般项目编号3~8 条目数=定性条数+允许偏差表(1项)
    set_uniq(t, 19, 1, '主控项目检查 2 项，其中 2 项符合标准规定。')
    set_uniq(t, 20, 2, '检验项目共查 %d 项，其中 %d 项符合标准规定。'
              % (n_sub + 1, n_sub + 1))
    # 主控项目自检结论自动写入"合格"
    set_uniq(t, 5, 3, '合格')
    set_uniq(t, 6, 3, '合格')
    # 签字栏：两栏等结构（结论/选项/签字行），2个签字空行，内容垂直靠底（日期贴底、消除下方留白）
    _SIG_BLANKS[0] = 2   # 分项表签字栏留2个空行
    set_uniq(t, 21, 0, '施工单位自检结果：☑合格 □不合格\n'
                       '施工单位专业技术质量负责人签字：\n'
                       '年     月     日')
    set_uniq(t, 21, 1, '监理(建设)单位验收结论：\n'
                       '□同意验收 □不同意验收\n'
                       '监理工程师签字(建设单位专业技术负责人)：\n'
                       '年     月     日')
    for c in row_uniq(t, 21):
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    drop_row_height(t, 21)   # 同步基础复测：签字行高度随内容自适应，消除下方大片留白
    compact_table(t)   # 压缩行高，确保每张分项表一页

def fill_danji(t, d):
    set_uniq(t, 0, 1, UNIT)
    set_uniq(t, 0, 3, f'{d["name"]}安装')
    kv_fill(t, 2, {'设备名称': d['name'], '设备位号': get_pos(d)})
    kv_fill(t, 3, {'施工图号': GAPN})
    set_uniq(t, 4, 1, STD[dev_type(d)])
    items = dev_items(d)
    for k in range(9):
        ri = 6 + k
        uniq = row_uniq(t, ri)
        txt = items[k] if k < len(items) else ''
        # 序号列：黑体、上下左右居中（老板 2026-11-24 手改样板）
        set_cell(uniq[0], str(k + 1) if txt else '', align=WD_ALIGN_PARAGRAPH.CENTER, east='黑体', bold=True)
        for c in uniq:
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        set_cell(uniq[1], txt)
        if len(uniq) >= 3:
            set_cell(uniq[2], '合格' if txt else '')
    # 技术要求表：表头与序号按老板手改样板（序号|检查项目|实测数据|检查结果）
    set_uniq(t, 15, 0, '序号')
    set_uniq(t, 15, 1, '检查项目')
    req = dev_req(d)
    n_req = len([1 for x in req if x])
    for k in range(9):
        ri = 16 + k
        uniq = row_uniq(t, ri)
        txt = req[k] if k < len(req) else ''
        set_cell(uniq[0], str(k + 1) if txt else '', align=WD_ALIGN_PARAGRAPH.CENTER, east='黑体', bold=True)
        for c in uniq:
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        set_cell(uniq[1], txt)
        if len(uniq) >= 3:
            set_cell(uniq[-1], '☑合格 □不合格' if txt else '')
    set_uniq(t, 26, 0, dev_record(d))
    set_uniq(t, 29, 0, '1.缺陷：无。')
    check_row(t, 27); check_row(t, 30)
    _SIG_BLANKS[0] = 2   # 试车记录：签字栏中间留两行空白（老板 2026-11-24 09:39）
    # 签字栏标签：去掉"检查结果确认"（老板手改样板）
    for ri, lab in ((31, '建设单位'), (32, '施工单位'), (33, '监理单位')):
        uniq = row_uniq(t, ri)
        set_cell(uniq[0], lab, align=WD_ALIGN_PARAGRAPH.CENTER)
        for c in uniq:
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    compact_table(t)   # 压缩段前段后，保证每张试车记录恰好2页

def gen_baoyan(devs):
    doc = Document(os.path.join(CONV_DIR, '设备报验.docx'))
    t1 = doc.tables[1]
    for i, d in enumerate(devs):
        uniq = row_uniq(t1, 1 + i)
        set_cell(uniq[0], str(i + 1))
        set_cell(uniq[1], d['name'])
        set_cell(uniq[2], d['spec'])
        set_cell(uniq[3], d['qty'] + d['unit'])
        set_cell(uniq[4], '合格')
    # 清空设备行之后的所有残留行（模板旧车间设备数据必须清掉），再按整页行数删多余空行
    for i in range(len(devs) + 1, len(t1.rows)):
        for c in row_uniq(t1, i):
            set_cell(c, '')
    LIST_ROWS = 23   # 老板手工校定：清单总行数 23 行刚好一整页
    while len(t1.rows) > max(LIST_ROWS, len(devs) + 1):
        tr = t1.rows[-1]._tr
        tr.getparent().remove(tr)
    t0 = doc.tables[0]
    head = row_uniq(t0, 0)[0]
    # 表头按段重建：车间名跟随当前车间；落款三行前导缩进、后留签字空间（老板 2026-11-24）
    old_rpr = _first_rpr(head)
    lines = []
    for pp in head.paragraphs:
        for seg in pp.text.split('\n'):
            for _alias in SHOP_PLACEHOLDERS:
                seg = seg.replace(_alias, SHOP)
            lines.append(seg)
    for p in list(head.paragraphs)[1:]:
        p._element.getparent().remove(p._element)
    p0 = head.paragraphs[0]
    for r in list(p0.runs):
        r._element.getparent().remove(r._element)
    target = p0
    for i, ln in enumerate(lines):
        if i:
            target = head.add_paragraph()
        if any(k in ln for k in ('承 包 单 位', '项目经理', '日    期')):
            ln = ' ' * 52 + ln.strip() + '　' * 6   # 前导缩进+尾部留白供签字
        run = target.add_run(ln)
        if old_rpr is not None:
            run._element.insert(0, copy.deepcopy(old_rpr))
    # 报审清单单独一页：清单表前插入分页符（1pt 高）
    from docx.oxml import OxmlElement
    br_p = OxmlElement('w:p')
    pPr = OxmlElement('w:pPr')
    sp = OxmlElement('w:spacing')
    sp.set(_qn('w:before'), '0'); sp.set(_qn('w:after'), '0')
    sp.set(_qn('w:line'), '14'); sp.set(_qn('w:lineRule'), 'exact')
    pPr.append(sp)
    rPr = OxmlElement('w:rPr')
    sz0 = OxmlElement('w:sz'); sz0.set(_qn('w:val'), '2')
    rPr.append(sz0)
    pPr.append(rPr)
    br_p.append(pPr)
    r = OxmlElement('w:r')
    rPr2 = OxmlElement('w:rPr')
    sz1 = OxmlElement('w:sz'); sz1.set(_qn('w:val'), '2')
    rPr2.append(sz1)
    r.append(rPr2)
    br = OxmlElement('w:br'); br.set(_qn('w:type'), 'page'); r.append(br)
    br_p.append(r)
    # 分页符放在"设备报审清单"标题之前，使清单整表独占一页
    for para in doc.paragraphs:
        if '设备报审清单' in para.text:
            para._p.addprevious(br_p)
            break
    t2 = doc.tables[2]
    set_uniq(t2, 0, 1, '图    号：%s' % GAPN)
    set_uniq(t2, 1, 0, '工程部位：选矿厂-%s' % SHOP)
    safe_save(doc, os.path.join(OUT_DIR, '设备报验.docx')); print('OK 设备报验.docx')

def strip_underline(cell):
    """去掉单元格内所有下划线（含 run 与段落标记，老板 2026-11-24）"""
    for u in list(cell._tc.iter(_qn('w:u'))):
        u.getparent().remove(u)

def gen_zifenbu(devs):
    doc = Document(os.path.join(TPL_DIR, '子分部.docx'))
    t = doc.tables[0]
    kv_fill(t, 0, {'单位工程名称': UNIT})
    # 模板设备行 9 行（第5~13行）；超出时克隆末行补足（306 有 11 台）
    avail = 9
    import copy as _cp
    while len(devs) > avail:
        tr0 = t.rows[5 + avail - 1]._tr
        tr0.addnext(_cp.deepcopy(tr0))
        avail += 1
    tot = 0
    for k, d in enumerate(devs):
        ri = 5 + k
        uniq = row_uniq(t, ri)
        set_cell(uniq[0], str(k + 1))
        set_cell(uniq[1], f'{SHOP}-{d["name"]}安装')
        strip_underline(uniq[1])   # 分项工程名称列不要下划线
        # 分项数 = 安装检查记录中"检查部位"的实际填写数量（老板 2026-11-24）
        # 无安装检查记录的设备（如闸门）按 1 项计，不留白（老板 2026-11-24）
        if in_anzhuang(d):
            n = len([x for x in dev_tol(d) if x])
        else:
            n = 1
        set_cell(uniq[2], str(n))
        set_cell(uniq[3], str(n))
        tot += n
    # 清掉模板多出的设备行
    sum_ri = 5 + avail
    for ri in range(5 + len(devs), sum_ri):
        for c in row_uniq(t, ri):
            set_cell(c, '')
    # 统计：分项数按上面各行“分项数”列累加；优良/优良率不评定，留白待填
    set_uniq(t, sum_ri, 2, f'共 {tot} 分项，其中合格 {tot} 分项，优良    分项，优良率     %。')
    # 签字栏两列：等宽、等结构（签字行 = 汇总行 + 4）
    sig_ri = sum_ri + 4
    sig_cells = [c for c in row_uniq(t, sig_ri) if '评定等级' in c.text or '验评等级' in c.text]
    if len(sig_cells) == 2:
        total = 0
        for c in sig_cells:
            tcPr = c._tc.get_or_add_tcPr()
            tcW = tcPr.find(_qn('w:tcW'))
            if tcW is not None:
                total += int(tcW.get(_qn('w:w')) or 0)
        half = str(total // 2)
        for c in sig_cells:
            tcPr = c._tc.get_or_add_tcPr()
            tcW = tcPr.find(_qn('w:tcW'))
            if tcW is not None:
                tcW.set(_qn('w:w'), half)
        # 等结构：每列两行标签 + 1空行 + 日期（rebuild 统一处理）
        set_cell(sig_cells[0], '评定等级：\n项目技术负责人：\n年     月     日')
        set_cell(sig_cells[1], '验评等级：\n总监理工程师（建设单位项目负责人）：\n年     月     日')
        _SIG_BLANKS[0] = 1
        for c in sig_cells:
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        drop_row_height(t, sig_ri)   # 同步基础复测：签字行高度随内容自适应
    safe_save(doc, os.path.join(OUT_DIR, '子分部.docx')); print('OK 子分部.docx')

def gen_liandong(devs):
    doc = Document(os.path.join(TPL_DIR, '系统联动试运行记录表.docx'))
    t = doc.tables[0]
    set_uniq(t, 0, 1, UNIT)
    set_uniq(t, 0, 3, f'{SHOP}-工业设备安装')
    kv_fill(t, 2, {'系统名称': SHOP.replace('车间', '') + '系统设备'})
    import re as _re
    for ri in range(5, 20):
        for c in t.rows[ri].cells:
            txt = c.text
            if not txt: continue
            new = _re.sub(r'（\s*GB\s*\d+[^）]*）', '', txt)      # 去掉规范条款出处
            new = new.replace('符合随机技术文件的规定', '符合设计要求')
            new = _re.sub(r'\s{2,}', ' ', new).strip()
            if new != txt:
                set_cell(c, new)
            if '□合格' in c.text:
                set_cell(c, c.text.replace('□合格', '☑合格'))
    set_uniq(t, 21, 0, '%s系统各设备空负荷联动试运行正常，工艺流程衔接正确，联锁可靠。'
              % SHOP.replace('车间', ''))
    for c in t.rows[22].cells:
        if '□合格' in c.text:
            set_cell(c, c.text.replace('□合格', '☑合格'))
    safe_save(doc, os.path.join(OUT_DIR, '系统联动试运行记录表.docx')); print('OK 系统联动试运行记录表.docx')

# ---------- 主流程 ----------
def run(cfg, only=None):
    """按车间配置设置全局参数后生成全套 9 类文件；only 用于只重生成指定表（如 ['安装检查','子分部']）"""
    global UNIT, SHOP, GAPN, CONF_XLSX, OUT_DIR, POS_RULES, META
    SHOP = cfg['shop']
    UNIT = cfg.get('unit', '选矿厂-' + SHOP)
    GAPN = cfg['gapn']
    CONF_XLSX = cfg['conf']
    OUT_DIR = cfg['out']
    POS_RULES = cfg.get('pos', [])
    META = cfg.get('meta') or {}
    os.makedirs(OUT_DIR, exist_ok=True)
    devs = load_devices()
    print('设备清单 %d 台套：' % len(devs))
    for d in devs:
        print('  -', d['name'], '| 位号:', get_pos(d) or '（留白）', '| 厂家:', get_maker(d['name']) or '（留白）')
    dev_found = [d for d in devs if in_foundation(d)]
    dev_shim  = [d for d in devs if in_shim(d)]
    dev_anz   = [d for d in devs if in_anzhuang(d)]
    print('基础复测 %d 台：%s' % (len(dev_found), '、'.join(d['name'] for d in dev_found)))
    print('垫铁检查 %d 台：%s' % (len(dev_shim), '、'.join(d['name'] for d in dev_shim)))
    print('安装检查 %d 台（阀门除外）' % len(dev_anz))
    def _want(tag):
        return only is None or any(k in tag for k in only)
    if _want('开箱'):
        gen_per_device(os.path.join(CONV_DIR, '设备开箱记录.docx'),
                       os.path.join(OUT_DIR, '设备开箱记录.docx'), devs, fill_kaixiang)
    if _want('基础复测'):
        gen_per_device(os.path.join(TPL_DIR, '设备安装基础复测记录表.docx'),
                       os.path.join(OUT_DIR, '设备安装基础复测记录表.docx'), dev_found, fill_jichu)
    if _want('垫铁'):
        gen_per_device(os.path.join(TPL_DIR, '设备垫铁布置找平找正接触检查记录表.docx'),
                       os.path.join(OUT_DIR, '设备垫铁布置找平找正接触检查记录表.docx'), dev_shim, fill_diantie)
    if _want('安装检查'):
        gen_per_device(os.path.join(CONV_DIR, '设备安装检查记录.docx'),
                       os.path.join(OUT_DIR, '设备安装检查记录.docx'), dev_anz, fill_anzhuang)
    if _want('分项'):
        gen_per_device(os.path.join(CONV_DIR, '分项.docx'),
                       os.path.join(OUT_DIR, '分项.docx'), devs, fill_fenxiang,
                       title='分项工程质量验收记录')   # 标题不带设备名（老板 2026-11-25）
    if _want('单机'):
        gen_per_device(os.path.join(TPL_DIR, '单机无负荷试运转记录通用表.docx'),
                       os.path.join(OUT_DIR, '单机无负荷试运转记录通用表.docx'), devs, fill_danji)
    if _want('报验'):
        gen_baoyan(devs)
    if _want('子分部'):
        gen_zifenbu(devs)
    if _want('联动'):
        gen_liandong(devs)
    print('完成 →', OUT_DIR)

# ==================== 新增15车间扩展配置（2026-11-26） ====================
import re as _re2
# ---- 设备分类扩展（先匹配新增类型，再回落原规则） ----
_CLASSIFY_EXT = [
    ('澄清浓密机','thickener'),('精矿浓密机','thickener'),('尾矿浓密机','thickener'),('浓密机','thickener'),
    ('球磨机','ballmill'), ('压滤机','filterpress'), ('浮选机','flotation'),
    ('磁选机','magnetic'), ('旋流器','cyclone'), ('螺旋溜槽','spiral'),
    ('摇床','shaker'), ('打包机','packer'), ('过滤机','filter'), ('过滤器','filter'),
    ('空压机','compressor'), ('鼓风机','blower'), ('冷干机','dryer'), ('干燥机','dryer'),
    ('冷却塔','coolingtower'), ('单轨吊','hoist'), ('闸阀','gate'),
    ('介质桶','tank'), ('储气罐','tank'), ('分流箱','tank'), ('加介桶','tank'), ('加药桶','tank'),
    ('液下泵','subpump'), ('潜水泵','pump'), ('轴流泵','pump'), ('循环水泵','pump'), ('回水泵','pump'),
    ('给料泵','pump'), ('压榨泵','pump'), ('洗布泵','pump'), ('滤液泵','pump'),
    ('泡沫泵','pump'), ('介质泵','pump'), ('加药装置','mixer'), ('给矿槽','feeder'),
]
def classify(name):
    for k, v in _CLASSIFY_EXT:
        if k in name:
            return v
    if '颚式破碎机' in name: return 'jaw'
    if '高压辊磨' in name:   return 'roller'
    if '液下渣浆泵' in name: return 'subpump'
    if '渣浆泵' in name:     return 'pump'
    if '胶带输送机' in name: return 'belt'
    if '给矿机' in name:     return 'feeder'
    if '给料机' in name:     return 'feeder'
    if '振动筛' in name or '圆振筛' in name or '脱介筛' in name: return 'screen'
    if '平板闸门' in name:   return 'gate'
    if '除铁器' in name:     return 'separator'
    if '破碎机' in name:     return 'crusher'
    if '起重机' in name:     return 'crane'
    if '葫芦' in name:       return 'hoist'
    if '搅拌槽' in name:     return 'mixer'
    if '砂仓' in name:       return 'silo'
    if '除尘' in name or '抑尘' in name: return 'dust'
    return 'generic'

GB31 = '《机械设备安装工程施工及验收通用规范》GB50231-2009'
STD.update({k: GB31 for k in ('thickener','filterpress','flotation','magnetic','cyclone','tank',
    'dryer','packer','filter','spiral','shaker','coolingtower','generic')})
STD['ballmill'] = '《破碎、粉磨设备安装工程施工及验收规范》GB50276-2010'
STD['compressor'] = STD['blower'] = '《风机、压缩机、泵安装工程施工及验收规范》GB50275-2010'

# ---- 试运转检查项目（大型关键设备按国标列足，小型设备仅关键项） ----
RUN.update({
 'ballmill': dict(items=['主轴承安装及轴瓦接触','筒体及端盖安装质量','传动装置（大小齿轮）安装',
    '齿轮啮合及侧隙','润滑系统安装及调试','冷却系统安装','空负荷连续试运转时间',
    '轴承温升及最高温度','电气控制及安全保护装置'],
  req=['轴瓦接触点≥2点/cm²、接触角60°~90°','筒体同轴度≤0.5','齿轮轴线平行度符合设计',
    '侧隙符合设计、转动无卡滞','油路畅通、无渗漏','水路畅通、无渗漏','连续试运转2h～4h',
    '温升≤35℃、最高≤70℃','动作灵敏、可靠'],
  record='%s空负荷连续试运转2小时，主轴承温升≤35℃、最高温度≤70℃，齿轮啮合正常、无周期性噪声，润滑冷却系统工作正常。'),
 'thickener': dict(items=['池体（钢结构）安装及标高','中心传动装置安装','耙架及刮板安装',
    '传动轴垂直度及提升装置','润滑系统安装及调试','溢流堰及稳流筒安装','空负荷试运转（耙架旋转）',
    '电气控制及仪表','安全保护装置'],
  req=['池体标高±10、中心位置±15','传动装置水平度≤1/1000','耙架转动灵活、刮板与池底间隙符合设计',
    '垂直度≤0.5/1000、提升灵活','油路畅通、无渗漏','溢流堰高差≤3','连续运转2h、无卡阻',
    '指示准确、动作可靠','防护齐全、报警灵敏'],
  record='%s空负荷试运转2小时，传动平稳，耙架旋转灵活、无卡阻，刮板与池底间隙符合设计要求，润滑系统无渗漏。'),
 'filterpress': dict(items=['机架及止推板安装质量','滤板、滤框装配','压紧装置（液压/机械）安装',
    '液压系统安装及调试','进料、洗涤管路安装','卸料装置安装','空负荷试运转（压紧、松开）',
    '滤布密封性','电气控制及安全保护'],
  req=['机架水平度≤1/1000、对角线差≤3','滤板排列整齐、密封面清洁','压紧行程符合设计',
    '压力稳定、无渗漏','管路连接严密','卸料动作灵活','压紧/松开动作准确','无渗漏','急停灵敏可靠'],
  record='%s空负荷试运转正常，压紧、松开动作准确，液压系统压力稳定、无渗漏，滤板密封良好。'),
 'flotation': dict(items=['槽体安装质量及水平度','主轴及轴承装配','叶轮、定子装配',
    '传动装置及联轴器对中','刮板机构安装','给矿及充气装置安装','润滑系统安装',
    '空负荷试运转（主轴、刮板）','电气控制及安全保护'],
  req=['槽体水平度≤2/1000','主轴转动灵活','叶轮与定子间隙均匀','联轴器径向位移≤0.15',
    '刮板动作灵活、行程准确','管路畅通、充气正常','油位正常、无渗漏','运转平稳、无异常振动','动作灵敏可靠'],
  record='%s空负荷试运转正常，主轴旋转平稳，叶轮与定子无摩擦，刮板机构动作准确，充气及润滑系统工作正常。'),
 'magnetic': dict(items=['机架安装水平度','圆筒（磁辊）安装','磁系装配及调整','传动装置及联轴器对中',
    '给矿箱及卸矿装置安装','润滑系统检查','空负荷试运转（圆筒旋转）','电气控制及仪表','安全保护装置'],
  req=['机架水平度≤1/1000','圆筒转动灵活、无碰擦','磁系间隙符合设计','联轴器径向位移≤0.15',
    '给矿均匀、卸矿干净','油位正常','连续运转2h、无异常声响','指示准确','防护齐全'],
  record='%s空负荷试运转正常，圆筒旋转平稳，磁系位置正确，给卸矿装置动作可靠，无异常声响。'),
 'cyclone': dict(items=['支座（支架）安装质量','旋流器本体安装垂直度','给矿管及连接','溢流管安装',
    '沉砂口安装及检查','空负荷（通水）试验','电气及仪表（如有）','',''],
  req=['支座牢固、水平','垂直度≤1/1000','连接严密、无渗漏','插入深度符合设计',
    '口径符合设计、通畅','通水无堵塞、无渗漏','指示准确','',''],
  record='%s安装完成，通水试验正常，各连接无渗漏、无堵塞，本体垂直度符合设计要求。'),
 'compressor': dict(items=['基础及机身安装水平','曲轴、连杆装配','气缸及活塞（转子）装配','联轴器对中',
    '润滑系统安装及调试','冷却系统安装','空负荷试运转（压力、温升）','电气控制及安全保护',''],
  req=['机身水平度≤0.2/1000','配合间隙符合设计','活塞行程符合设计','径向位移≤0.15',
    '油路畅通、油压正常','水路畅通、无渗漏','排气压力稳定、温升正常','动作灵敏可靠',''],
  record='%s空负荷试运转正常，排气压力稳定，轴承温升符合规定，润滑冷却系统工作正常，无异常振动。'),
 'blower': dict(items=['基础及机座安装水平','机壳及转子装配','轴承装配及润滑','联轴器对中',
    '进出口管路及消声装置','润滑、冷却系统','空负荷试运转（电流、温升）','电气控制及安全保护',''],
  req=['机座水平度≤0.2/1000','转子转动灵活、无碰擦','油位正常','径向位移≤0.15',
    '连接严密、无渗漏','油路畅通','运转平稳、无异常振动','动作灵敏可靠',''],
  record='%s空负荷试运转正常，转子运转平稳，无异常振动和噪声，轴承温升符合GB50275-2010规定。'),
 'tank': dict(items=['基础及支座安装质量','罐体（桶体）安装垂直度','进出料管及法兰连接','阀门及附件安装',
    '严密性（水压/气密）试验','仪表及安全附件安装','','',''],
  req=['支座标高±5、水平','垂直度≤1/1000','法兰平行、无渗漏','启闭灵活、无渗漏',
    '试验压力符合设计、无渗漏','指示准确','','',''],
  record='%s安装完成，严密性试验合格，各连接无渗漏，阀门启闭灵活，附件安装齐全。'),
 'dryer': dict(items=['基础及机架安装','主机安装质量','管路及阀门连接','制冷/吸附系统检查',
    '仪表及安全装置','空负荷试运转（压力、温度）','','',''],
  req=['水平度≤1/1000','安装牢固','连接严密、无渗漏','工作介质符合设计','指示准确',
    '压力、温度达到设计值','','',''],
  record='%s空负荷试运转正常，压力、温度达到设计要求，管路无渗漏。'),
 'packer': dict(items=['机架及底座安装','打包主机安装','液压（气动）系统安装','输送装置安装',
    '电气控制及安全保护','空负荷试运转（打包动作）','','',''],
  req=['水平度≤1/1000','安装牢固、转动灵活','压力稳定、无渗漏','运行平稳、无卡阻',
    '急停灵敏可靠','动作准确、无卡阻','','',''],
  record='%s空负荷试运转正常，打包动作准确，液压（气动）系统压力稳定、无渗漏，安全防护可靠。'),
 'filter': dict(items=['机架及底座安装','滤带（滤布）安装及张紧','传动装置及滚筒安装','真空（反冲洗）系统安装',
    '管路及阀门安装','电气控制及仪表','空负荷试运转','',''],
  req=['水平度≤1/1000','滤带张紧适度、无跑偏','转动灵活、无卡阻','真空度达到设计值',
    '连接严密、无渗漏','动作准确','运转平稳、无异常','',''],
  record='%s空负荷试运转正常，滤带运行平稳、无跑偏，真空系统工作正常，管路无渗漏。'),
 'spiral': dict(items=['支架安装质量','溜槽安装坡度及固定','给矿装置安装','截矿装置安装',
    '空负荷（通水）试验','','','',''],
  req=['支架牢固、稳定','坡度符合设计、固定可靠','给矿均匀','截矿位置准确',
    '矿浆（水）流动顺畅、无堵塞','','','',''],
  record='%s安装完成，通水试验正常，溜槽坡度符合设计要求，给矿、截矿装置位置准确、无堵塞。'),
 'shaker': dict(items=['基础及机架安装','床面安装水平及坡度','传动装置安装','弹簧（支承）装置安装',
    '给矿及接矿装置安装','空负荷试运转（冲程、冲次）','电气控制','',''],
  req=['机架水平度≤2/1000','床面坡度符合设计','运转平稳、无异常声响','弹簧压缩量均匀',
    '给矿均匀、接矿准确','冲程、冲次符合设计','控制灵敏','',''],
  record='%s空负荷试运转正常，床面运转平稳，冲程、冲次符合设计要求，支承装置工作正常。'),
 'coolingtower': dict(items=['基础及支座安装','塔体安装质量','风机安装','布水装置安装',
    '进出水管路安装','电气控制及仪表','空负荷试运转（风机、布水）','',''],
  req=['支座标高±5、水平','塔体垂直度≤1/1000','风机转动灵活、无碰擦','布水均匀',
    '管路无渗漏','绝缘≥0.5MΩ','运转平稳、布水均匀','',''],
  record='%s空负荷试运转正常，风机运转平稳、无异常振动，布水均匀，管路无渗漏。'),
 'generic': dict(items=['设备本体及底座安装质量','驱动装置安装及联轴器对中','管路、阀门及附件安装',
    '润滑、密封检查','电气控制及安全保护装置','空负荷试运转（运行平稳性）','','',''],
  req=['水平度≤1/1000、位置±5','联轴器径向位移≤0.15','连接严密、无渗漏','油位正常、密封良好',
    '绝缘≥0.5MΩ、动作可靠','运转平稳、无异常振动','','',''],
  record='%s空负荷试运转正常，运行平稳，无异常振动和噪声，各系统工作正常。'),
})

# ---- 安装检查允许偏差（大型关键设备列足9项，小型仅关键项） ----
TOL.update({
 'ballmill': ['基础中心线位置|±5','基础标高|±5','主轴承安装水平|0.10/1000','筒体同轴度|0.5',
    '齿轮轴线平行度|0.15/1000','齿轮侧隙|符合设计','轴瓦接触角|60°~90°','空负荷试运转时间|2h～4h','轴承温升|≤35℃'],
 'thickener': ['池体中心线位置|±15','池体标高|±10','传动装置安装水平|≤1/1000','传动轴垂直度|≤0.5/1000',
    '耙架水平度|≤1/1000','刮板与池底间隙|符合设计','溢流堰高差|≤3','联轴器径向位移|0.15','空负荷试运转时间|2h'],
 'filterpress': ['机架中心线位置|±5','机架安装水平|≤1/1000','机架对角线差|≤3','压紧装置行程|符合设计',
    '滤板排列间隙|均匀','液压系统工作压力|符合设计','管路水压试验|1.25倍工作压力','滤布密封|无渗漏','空负荷试运转时间|1h'],
 'flotation': ['槽体中心线位置|±5','槽体安装水平|≤2/1000','主轴垂直度|≤0.5/1000','叶轮与定子间隙|均匀',
    '联轴器径向位移|0.15','刮板行程|符合设计','槽体间标高差|≤3','空负荷试运转时间|2h','轴承温升|≤35℃'],
 'magnetic': ['机架中心线位置|±5','机架安装水平|≤1/1000','圆筒安装水平|≤1/1000','磁系与圆筒间隙|符合设计',
    '联轴器径向位移|0.15','给矿口标高|±5','空负荷试运转时间|2h','轴承温升|≤35℃',None],
 'cyclone': ['支座中心线位置|±5','本体安装垂直度|≤1/1000','给矿管中心线|±5','溢流管插入深度|符合设计',
    '沉砂口直径|符合设计','通水试验|无渗漏',None,None,None],
 'compressor': ['机身纵向水平|0.10/1000','机身横向水平|0.20/1000','联轴器径向位移|0.15',
    '联轴器端面倾斜|0.2/1000','轴承温升|≤35℃','空负荷试运转时间|2h',None,None,None],
 'blower': ['机座纵向水平|0.10/1000','机座横向水平|0.20/1000','联轴器径向位移|0.15','轴承温升|≤35℃',
    '转子与机壳间隙|符合设计','空负荷试运转时间|2h',None,None,None],
 'tank': ['支座中心线位置|±5','支座标高|±5','罐体垂直度|≤1/1000','法兰连接平行度|≤1/1000',
    '严密性试验|按设计',None,None,None,None],
 'dryer': ['设备中心线位置|±5','设备安装水平|≤1/1000','管路严密性|无渗漏','运行压力、温度|符合设计',
    None,None,None,None,None],
 'packer': ['机架中心线位置|±5','机架安装水平|≤1/1000','液压系统压力|符合设计','空负荷试运转时间|1h',
    None,None,None,None,None],
 'filter': ['机架中心线位置|±5','机架安装水平|≤1/1000','滤带（滚筒）平行度|≤1/1000','真空度|符合设计',
    '管路严密性|无渗漏',None,None,None,None],
 'spiral': ['支架中心线位置|±10','溜槽安装坡度|符合设计','溜槽横向水平|≤2/1000','通水试验|顺畅无堵塞',
    None,None,None,None,None],
 'shaker': ['机架中心线位置|±5','床面安装水平|≤2/1000','床面坡度|符合设计','弹簧压缩量偏差|≤2',
    '空负荷试运转时间|1h',None,None,None,None],
 'coolingtower': ['基础中心线位置|±5','塔体垂直度|≤1/1000','风机安装水平|≤1/1000','布水均匀性|符合设计',
    '管路严密性|无渗漏',None,None,None,None],
 'generic': ['设备中心线位置|±5','设备标高|±5','安装水平度|≤1/1000',None,None,None,None,None,None],
})

# ---- 分项一般项目（5项） ----
SUBITEMS.update({
 'ballmill': ['基础及主轴承安装','筒体及端盖装配','传动装置及齿轮啮合','润滑、冷却系统安装及调试',
    '电气及保护装置安装，空负荷试运转'],
 'thickener': ['池体（钢结构）安装','中心传动装置及耙架装配','传动轴及提升装置安装',
    '润滑、液压系统安装及调试','电气及保护装置安装，空负荷试运转'],
 'filterpress': ['机架及止推板安装','滤板、滤框及滤布装配','压紧装置及液压系统安装','进料、洗涤管路安装',
    '电气及保护装置安装，空负荷试运转'],
 'flotation': ['槽体及机架安装','主轴、叶轮及定子装配','传动装置及联轴器对中','刮板及充气装置安装',
    '电气及保护装置安装，空负荷试运转'],
 'magnetic': ['机架及槽体安装','圆筒及磁系装配','传动装置安装','给矿及卸矿装置安装',
    '电气及保护装置安装，空负荷试运转'],
 'cyclone': ['支座（支架）安装','旋流器本体装配','给矿、溢流及沉砂管路安装','阀门及仪表安装','通水试验'],
 'compressor': ['基础及机身安装','曲轴、连杆及气缸（转子）装配','联轴器对中','润滑、冷却系统安装',
    '电气及保护装置安装，空负荷试运转'],
 'blower': ['基础及机座安装','机壳及转子装配','联轴器对中','润滑、冷却系统安装',
    '电气及保护装置安装，空负荷试运转'],
 'tank': ['基础及支座安装','罐体（桶体）安装','进出料管及阀门安装','仪表及安全附件安装','严密性试验'],
 'dryer': ['基础及主机安装','管路及阀门安装','制冷/吸附系统检查','仪表及安全装置安装','空负荷试运转'],
 'packer': ['机架及主机安装','液压（气动）系统安装','输送装置安装','电气及安全保护装置安装','空负荷试运转'],
 'filter': ['机架及滤带安装','传动装置及滚筒装配','真空（反冲洗）系统安装','管路及阀门安装',
    '电气及保护装置安装，空负荷试运转'],
 'spiral': ['支架安装','溜槽安装及坡度调整','给矿装置安装','截矿装置安装','通水试验'],
 'shaker': ['基础及机架安装','床面及支承装置装配','传动装置安装','给矿及接矿装置安装',
    '电气及保护装置安装，空负荷试运转'],
 'coolingtower': ['基础及塔体安装','风机及传动装置装配','布水装置安装','进出水管路安装',
    '电气及保护装置安装，空负荷试运转'],
 'generic': GEN_SUBITEMS,
})

# ---- 各表设备范围：新增大型设备纳入基础复测，悬挂/轨道式不写垫铁 ----
def in_foundation(d):
    return dev_type(d) in ('crusher','jaw','roller','belt','silo',
                           'ballmill','thickener','filterpress','flotation','magnetic')
def in_shim(d):
    return dev_type(d) not in ('gate','separator','hoist','crane')
def in_anzhuang(d):
    return dev_type(d) != 'gate'

# ---- 位号：优先从确认单规格中括号内的 X 位号提取，查不到留白 ----
def get_pos(d):
    spec = d.get('spec', '') or ''
    m = _re2.search(r'(?<![A-Za-z0-9])X(\d{3,4})(?![A-Za-z0-9])', spec)
    if m:
        return 'X' + m.group(1)
    for k, skw, v in POS_RULES:
        if k in d['name'] and (skw is None or skw in spec):
            return v if v else ''
    return ''

# ---- 确认单读取：截断第二张重复表、合并单元格名称继承 ----
# 2026-11-26 老板要求：标红（红色填充）的行 = 未安装，跳过；备注/依据含"未装"同样跳过
def _cell_red(cell):
    fl = cell.fill
    if fl is None or not fl.patternType:
        return False
    c = fl.fgColor
    return bool(c is not None and c.type == 'rgb' and c.rgb
                and str(c.rgb).upper().endswith('FF0000'))

def load_devices():
    wb = openpyxl.load_workbook(CONF_XLSX, data_only=True)
    ws = wb.active
    devs, last_name = [], ''
    skipped = []
    for row in ws.iter_rows(min_row=4):
        vals = [c.value for c in row[:8]]
        # 未安装判定：整行任一单元格红色填充，或行内文字含"未装/未安装"
        rowtxt = ' '.join(str(v) for v in vals if v is not None)
        if any(_cell_red(c) for c in row[:8]) or '未装' in rowtxt or '未安装' in rowtxt:
            nm = str(vals[1]).strip() if vals[1] else ''
            if nm and nm not in ('设备名称',):
                skipped.append(nm)
            continue
        seq  = str(vals[0]).strip() if vals[0] else ''
        name = str(vals[1]).strip() if vals[1] else ''
        spec = str(vals[2]).strip() if vals[2] else ''
        if '确认单' in seq or '确认单' in name:      # 第二张（重复）确认单 → 停止
            if devs:
                break
            continue
        if name in ('设备名称', '序号') or name.startswith('备注') or '监理' in name or '编制' in name:
            continue
        if not name and spec and seq.isdigit():       # 合并单元格：继承上行设备名
            name = last_name
        if not name:
            continue
        last_name = name
        unit = str(vals[3]).strip() if vals[3] else ''
        qty  = str(vals[4]).strip() if vals[4] else ''
        devs.append({'name': name, 'spec': spec, 'unit': unit, 'qty': qty})
    if skipped:
        print('  [跳过未安装]', '、'.join(dict.fromkeys(skipped)))
    return devs

# ---- 空设备清单时删除旧文件，避免留下空表 ----
def gen_per_device(tpl_path, out_path, devs, fill_one, title=None):
    if not devs:
        if os.path.exists(out_path):
            try: os.remove(out_path)
            except OSError: pass
        print('SKIP(无适用设备)', os.path.basename(out_path))
        return
    doc = Document(tpl_path)
    tables = clone_blocks(doc, len(devs))
    if title:
        set_block_titles(doc, title)
    for d, tbl in zip(devs, tables):
        fill_one(Table(tbl, doc), d)
    safe_save(doc, out_path)
    print('OK', os.path.basename(out_path), len(devs), '张表')

# ---- 报验清单：设备数超过模板行数时动态补行 ----
def gen_baoyan(devs):
    doc = Document(os.path.join(CONV_DIR, '设备报验.docx'))
    t1 = doc.tables[1]
    target = max(23, len(devs) + 1)
    while len(t1.rows) < target:
        t1._tbl.append(copy.deepcopy(t1.rows[-1]._tr))
    for i, d in enumerate(devs):
        uniq = row_uniq(t1, 1 + i)
        set_cell(uniq[0], str(i + 1)); set_cell(uniq[1], d['name'])
        set_cell(uniq[2], d['spec']); set_cell(uniq[3], d['qty'] + d['unit'])
        set_cell(uniq[4], '合格')
    for i in range(len(devs) + 1, len(t1.rows)):
        for c in row_uniq(t1, i):
            set_cell(c, '')
    while len(t1.rows) > target:
        t1.rows[-1]._tr.getparent().remove(t1.rows[-1]._tr)
    t0 = doc.tables[0]
    head = row_uniq(t0, 0)[0]
    old_rpr = _first_rpr(head)
    lines = []
    for pp in head.paragraphs:
        for seg in pp.text.split('\n'):
            for _alias in SHOP_PLACEHOLDERS:
                seg = seg.replace(_alias, SHOP)
            lines.append(seg)
    for p in list(head.paragraphs)[1:]:
        p._element.getparent().remove(p._element)
    p0 = head.paragraphs[0]
    for r in list(p0.runs):
        r._element.getparent().remove(r._element)
    target_p = p0
    for i, ln in enumerate(lines):
        if i:
            target_p = head.add_paragraph()
        if any(k in ln for k in ('承 包 单 位', '项目经理', '日    期')):
            ln = ' ' * 52 + ln.strip() + '　' * 6
        run = target_p.add_run(ln)
        if old_rpr is not None:
            run._element.insert(0, copy.deepcopy(old_rpr))
    from docx.oxml import OxmlElement
    br_p = OxmlElement('w:p')
    pPr = OxmlElement('w:pPr'); sp = OxmlElement('w:spacing')
    sp.set(_qn('w:before'), '0'); sp.set(_qn('w:after'), '0')
    sp.set(_qn('w:line'), '14'); sp.set(_qn('w:lineRule'), 'exact')
    pPr.append(sp)
    rPr = OxmlElement('w:rPr'); sz0 = OxmlElement('w:sz'); sz0.set(_qn('w:val'), '2')
    rPr.append(sz0); pPr.append(rPr); br_p.append(pPr)
    r = OxmlElement('w:r'); rPr2 = OxmlElement('w:rPr')
    sz1 = OxmlElement('w:sz'); sz1.set(_qn('w:val'), '2')
    rPr2.append(sz1); r.append(rPr2)
    br = OxmlElement('w:br'); br.set(_qn('w:type'), 'page'); r.append(br); br_p.append(r)
    for para in doc.paragraphs:
        if '设备报审清单' in para.text:
            para._p.addprevious(br_p); break
    t2 = doc.tables[2]
    set_uniq(t2, 0, 1, '图    号：%s' % GAPN)
    set_uniq(t2, 1, 0, '工程部位：选矿厂-%s' % SHOP)
    safe_save(doc, os.path.join(OUT_DIR, '设备报验.docx')); print('OK 设备报验.docx')

# ---------- 直接命令行运行（可选） ----------
# 车间清单来自 config.json 的 overrides，不再内置本机路径与位号。
def _config_path() -> Path:
    return Path(os.environ.get("CADKB_JG_CONFIG", str(CODE_ROOT / "config" / "jg" / "config.json")))


def _load_cfg(key: str) -> dict:
    import json
    data = json.loads(_config_path().read_text(encoding="utf-8"))
    preset = data.get("default_preset") or next(iter(data.get("presets") or {}), "concentration")
    ps = (data.get("presets") or {}).get(preset) or {}
    ov = (data.get("overrides") or {}).get(key) or {}
    shop = ov.get("shop", key)
    root = Path(os.environ.get("CADKB_PROJECT_DIR", ps.get("root") or ""))
    conf = ov.get("conf") or str(root / key / "重量确认清单" / (shop + "设备重量确认单.xlsx"))
    return {
        "shop": shop,
        "unit": ov.get("unit") or (ps.get("unit_prefix", "") + shop),
        "gapn": ov.get("gapn", ps.get("gapn_default", "")),
        "conf": conf,
        "out": str(root / key / "表格记录"),
        "pos": ov.get("pos") or [],
    }


def main():
    import sys
    import json
    if not _config_path().is_file():
        print("未找到配置文件:", _config_path())
        print("请先执行 scripts/deploy_init.py，或参考 config/jg/config.example.json 建立本机配置")
        return
    keys = sys.argv[1:]
    if not keys:
        keys = list((json.loads(_config_path().read_text(encoding="utf-8")).get("overrides") or {}).keys())
    if not keys:
        print("配置中没有车间（overrides 为空）")
        return
    for key in keys:
        only = None
        if ":" in key:                     # 形如 306辊磨筛分:安装检查,子分部
            key, spec = key.split(":", 1)
            only = [x for x in spec.split(",") if x]
        print("\n==========", key, "==========")
        run(_load_cfg(key), only)


if __name__ == "__main__":
    main()
