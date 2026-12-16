"""啄客AI v1.7.0 口语智能分流路由器（确定性 6 步流水线，零 LLM 调用）。

严格对齐方案 A 终审锁定规格（option_a_spec_v2.1_final.md §4.1）：
- Step 1：去礼貌前后缀（清洗后为空直返 L0 0 分）+ 快消方言/语音错字归一 + 整句否定判定；
- Step 2：精确闲聊/测试拦截（清洗后整句完全等于精确词集、无问号、严禁子串匹配）→ L0 0 分；
- Step 3：10 分钟内短追问继承（<=8 字含追问词且 <=600s 继承 prev_intent，绝不触发自动扣分）；
- Step 4：软件售后（OR 规则）与答案形态优先
  （纯查数/名单/人名/纯汇报/force_local_fact/未授权敏感意图）→ L0 0 分；
- Step 5：先判 Step 6 复杂专家谓词 → 再判标准参谋正向白名单自动扣
  （业务词与问法词必须全在本句原文中命中，绝不可来自继承上下文）；
- Step 6：复杂经营归因/策略决策一律先出本机 0 分数字再弹明码标价确认条
  （或管理员显式开启免确认且未超上限）。
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Literal

from shangmao.api import ai_advisor

RouteDecision = Literal["local_free", "auto_standard", "confirm_expert"]

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\ufeff]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_QUESTION_MARK_RE = re.compile(r"[?？]")
_PUNCT_STRIP_RE = re.compile(
    r"[\s`~!@#$%^&*()_+\-=\[\]{};:'\",.<>/?\\|，。！？、；：（）【】《》“”‘’—…·]+"
)

# Step 1：句首礼貌前缀与称呼（仅剥离句首，反复剥离直到稳定）
_LEADING_POLITE_RE = re.compile(
    r"^(?:"
    r"请问一下|请问下|请问|请教一下|请教下|请教|麻烦帮我|麻烦问一下|麻烦问下|麻烦您|麻烦|"
    r"能不能帮我|能帮我|可以帮我|帮我|帮忙|我想问一下|我想问下|想问一下|想问下|问一下|问下|"
    r"辛苦帮我|辛苦您|辛苦|顺便问一下|顺便问下|顺便|您好|你好呀|你好啊|你好|嗨|哈喽|"
    r"小助手|啄客ai|啄客|ai参谋|参谋鸟|参谋|机器人|老板助手|助手"
    r")[\s，,。、：:!！]*",
    re.IGNORECASE,
)
_TRAILING_POLITE_RE = re.compile(
    r"[\s，,。、！!~～]*(?:谢谢你|谢谢您|谢谢|非常感谢|感谢|多谢|辛苦了|拜托了|麻烦了|"
    r"哈+|啊+|呀+|呢|吧|哦+|嘛|啦)[\s，,。、！!~～]*$",
    re.IGNORECASE,
)

# Step 1：快消一线方言与语音错字归一化（仅用于语义判定副本，绝不篡改用户展示原文）
_DIALECT_AND_TYPO_MAP: tuple[tuple[str, str], ...] = (
    # 常见语音转写错字
    ("毛里", "毛利"),
    ("毛力", "毛利"),
    ("临其", "临期"),
    ("林期", "临期"),
    ("应手", "应收"),
    ("返力", "返利"),
    ("反利", "返利"),
    ("库纯", "库存"),
    ("滞消", "滞销"),
    ("流实", "流失"),
    ("动消", "动销"),
    ("销亮", "销量"),
    ("回宽", "回款"),
    ("赊账", "应收赊销"),
    ("挂账", "应收赊销"),
    ("欠账", "应收赊销"),
    ("压款", "应收赊销"),
    ("压货", "库存积压"),
    ("压仓", "库存积压"),
    ("积压", "库存积压"),
    ("掉单", "客户流失"),
    ("停购", "客户流失"),
    ("不拿货", "客户流失"),
    ("不进货", "客户流失"),
    ("不订货", "客户流失"),
    ("拿货", "采购进货"),
    ("进货", "采购进货"),
    ("订货", "采购进货"),
    ("要货", "采购进货"),
    ("回扣", "返利政策"),
    ("返点", "返利政策"),
    ("搭赠", "返利政策"),
    ("买赠", "返利政策"),
    ("砸价", "窜货破价"),
    ("乱价", "窜货破价"),
    ("破价", "窜货破价"),
    ("倒挂", "毛利倒挂"),
    ("赚不赚钱", "毛利利润"),
    ("挣不挣钱", "毛利利润"),
    ("挣多少钱", "毛利利润"),
    ("快过保", "临期库存"),
    ("保质期", "临期库存"),
    ("快到期", "临期库存"),
    ("临效期", "临期库存"),
    ("零食店", "硬折扣"),
    ("量贩零食", "硬折扣"),
    ("量贩", "硬折扣"),
    ("折扣店", "硬折扣"),
    ("鸣鸣很忙", "硬折扣"),
    ("好想来", "硬折扣"),
    ("赵一鸣", "硬折扣"),
    ("夫妻店", "终端门店"),
    ("夫妻老婆店", "终端门店"),
    ("小卖部", "终端门店"),
    ("烟酒店", "终端门店"),
    ("小店", "终端门店"),
    ("网点", "终端门店"),
    ("跑业务的", "业务员"),
    ("销售员", "业务员"),
    ("开单人", "业务员"),
    ("货盘", "商品结构"),
    ("品项", "商品结构"),
    ("铺市", "铺货"),
)

# Step 1：把“双否定（不要只报数字 / 并不是不让上云）”“禁远端/仅本地”
# “禁扣费/禁花钱”“禁分析/仅看数”拆开独立判定。
# 明确禁止上云、禁止扣分、仅限本机直查的指令属于单向减权约束，绝不能被后续“为什么/给建议”覆盖。
_DOUBLE_NEG_ONLY_RE = re.compile(
    r"(?:不要|别|不是|并非|不能|勿|莫)\s*(?:只|光|单|仅)"
    r"(?:要|看|报|给|查|出|列|说|展示|提供)?(?:数字|数据|结果|明细|名单|数|账)?"
)
_DOUBLE_NEG_ALLOW_RE = re.compile(
    r"(?:并不是|并非|不是|也不是)\s*"
    r"(?:不让|不许|不准|不能|不允许|不想|不愿|不愿意|不肯|不打算|舍不得)\s*"
    r"(?:上云|用云端|走云端|调云端|云服务|联网|外发|扣积分|扣分|花积分|花钱|付费|收费|分析|诊断)?"
)
_EPISTEMIC_OR_SYMPTOM_NEG_RE = re.compile(
    r"不(?:知道|清楚|明白|了解|懂|确定|晓得|赚钱|挣钱|拿货|进货|订货|要货|动销|回款|增长|达标|够卖)"
    r"|(?:卖|销|铺|货发)不出去"
)
_FORBID_REMOTE_LOCAL_ONLY_RE = re.compile(
    r"(?:"
    r"(?:只|仅|光|单|纯|全|一律|必须|务必)(?:限|用|走|看|查|要|在|留(?:在)?|跑(?:在)?)?"
    r"(?:本地|本机|离线|断网|脱机|内网|单机)"
    r"|(?:本地|本机|离线|断网|脱机|单机)(?:直查|模式|运行|回答|核算|计算|处理|看账|查询)"
    r"|看本机数字就行"
    r"|(?:就在|留在|不出|别出|勿出|不离开|别离开)(?:本地|本机|电脑|内网|局域网)"
    r"|(?:不要|别|不|严禁|禁止|不许|不准|不得|不能|请勿|切勿|勿)(?:外发|外传|联网|上外网|出本机|出本地)"
    r")"
)
_CLAUSE_PROHIBIT_NEG_RE = re.compile(
    r"(?:"
    r"严禁|禁止|禁|绝不|决不|绝对不|千万别|千万不|万万不|请勿|切勿|勿|莫|"
    r"不要|别|不许|不准|不得|不能|不可|不允许|不让|不想|不愿|不愿意|不打算|不肯|舍不得|"
    r"拒绝|不用|无需|不必|免得|省得"
    r"|不(?:上|走|用|调|连|发|传|出|给|送|让|扣|花|动|收|付|耗|消)"
    r")"
)
_REMOTE_EGRESS_CONCEPT_RE = re.compile(
    r"(?:"
    r"上云|走云端|用云端|调云端|云端|云服务|云平台|云参谋|云模型|云接口|云上|云会诊|"
    r"联网|上外网|连外网|外网|公网|互联网|外发|外传|外送|"
    r"第三方|外部(?:平台|服务|模型|接口|系统|服务器|网络)|发往外部|调外部|"
    r"远程(?:服务|模型|平台|接口)|"
    r"离开(?:电脑|本机|本地|内网|局域网)|出(?:本机|本地|内网)|"
    r"(?:发|传|送|上传|提交|同步)(?:到|给|往|向|至)?(?:云|外网|公网|第三方|外部)"
    r")"
)
_DATA_NOUN_EGRESS_RE = re.compile(
    r"(?:数据|账本|账目|台账|明细|隐私|资料)[^，,。；;！？!?\n]{0,12}?"
    r"(?:传出去|发出去|送出去|流出去|给外人|给别人)"
    r"|(?:传出去|发出去|送出去)"
)
_PAID_CREDIT_CONCEPT_RE = re.compile(
    r"(?:积分|参谋分|扣分|扣费|付费|收费(?:服务|功能|模式|分析|通道)?|有偿(?:服务)?)"
)
_PAID_MONEY_ACTION_RE = re.compile(r"(?:花|掏|扣|动|动用|收|付|消费|消耗|用掉|支出|产生)")
_PAID_MONEY_OBJECT_RE = re.compile(
    r"(?:钱|一[分毛块]钱?|半[分毛]钱?|分文|余额|账户余额|账上余额|额度|费用|开销)"
)
_THIRD_PARTY_SUBJECT_RE = re.compile(r"(?:客户|门店|终端|消费者|买家|老板们)")
_ZERO_CREDIT_RE = re.compile(r"(?:零积分|0积分|0费用|零费用|免费模式)")
_EXPLICIT_RESTRICTION_RESET_RE = re.compile(
    r"(?:^(?:新问题|换个问题|重新问|另问一个|开启新对话)"
    r"|(?:允许|可以|开启|恢复|同意)(?:上云|走云端|用云端|云端分析|扣积分|扣分|花钱|付费))"
)
_CONTINUATION_FOLLOWUP_RE = re.compile(
    r"(?:^那(?!么)|^(?:它|另外|还有|再看看|接着|继续|顺着|沿用|照着|就着|延续|接上文|接上面)|"
    r"(?:接着|继续|顺着|基于|按|沿用|照着|就着|延续)(?:刚才|刚刚|上面|上文|上一轮|上一问|前一问|前一条|前面|上次|上回)|"
    r"(?:刚才|刚刚|上次|上回|前一问|上一问)(?:说的|讲的|那条|那个|那套|的话|的问题))"
)
_FORBID_ANALYSIS_RE = re.compile(
    r"(?:不用分析|别分析|不要分析|不用诊断|别诊断|不要诊断|不需要分析|不需要诊断|"
    r"只要数字|只看数|只要数据|只看数据|只要结果|只要明细|只要名单|只查数|只查一下|"
    r"不要建议|不用建议|别给建议|不需要建议)"
)
_STYLE_TERSE_RE = re.compile(r"(?:别废话|不用展开|不要展开|不要废话)")
_EXPLICIT_CAUSAL_AFTER_NEG_RE = re.compile(r"(?:为什么|什么原因|根因是什么|怎么解决|怎么破)")
_ANALYZE_CAUSE_RE = re.compile(r"(?:分析|诊断|剖析|深挖|查明|找找|讲讲|说说).{0,12}原因")
_CALIBER_FORMULA_FOLLOWUP_RE = re.compile(
    r"(?:怎么算(?:的|出来)?(?=[，,。？！?\s]|$)|如何计算|计算公式|计算口径|统计口径|"
    r"口径(?:是什么|怎么|说明)|数据(?:从哪|来源|出处)|(?:从)?哪(?:里|儿)来(?:的)?|"
    r"来源是什么|退前.*销退|销售总额.*销退|毛销.*销退|净额.*(?:怎么|来源))"
)
_NO_LEDGER_EXPLICIT_RE = re.compile(
    r"(?:"
    r"(?:不用|不要|别|无需|不必|不需|切勿|严禁|勿|不)(?:去|要)?"
    r"(?:查|查询|看|读取|调取|引用|依赖|使用|动用)"
    r"(?:我(?:们|司)?|公司|本机|系统)?(?:的)?(?:真实|实际|当前|本机|系统)?"
    r"(?:账本|账套|经营数据|真实数据|财务数据|报表|ERP|账)"
    r"|(?:不涉及|脱离|无关)(?:公司)?真实(?:账本|数据)"
    r")"
)
_FICTIONAL_PREMISE_RE = re.compile(
    r"(?:纯假设|纯算术|纯数学|虚构(?:一个|一下|场景|案例|题|数据)?|"
    r"假设一个虚构|这是一道(?:虚构|假设|纯假设))"
)
_HYPOTHETICAL_LEAD_RE = re.compile(r"(?:假设|假如|如果|设)")
_HYPOTHETICAL_COST_NUM_RE = re.compile(
    r"(?:进价|采购价|成本价?|进货价|拿货价)\s*(?:为|是|=|约)?\s*\d+(?:\.\d+)?"
)
_HYPOTHETICAL_PRICE_NUM_RE = re.compile(
    r"(?:售价|卖价|零售价|出货价|销售价|卖)\s*(?:为|是|=|约)?\s*\d+(?:\.\d+)?"
)


def is_fictional_no_ledger_request(message: str) -> bool:
    """判定是否为显式禁止查真实账本或纯假设/虚构题（严禁查库、严禁被本机报表覆盖或误扣云端积分）。"""
    raw = str(message or "").strip()
    if not raw:
        return False
    if _NO_LEDGER_EXPLICIT_RE.search(raw) is not None:
        return True
    if _FICTIONAL_PREMISE_RE.search(raw) is not None:
        return True
    return bool(
        _HYPOTHETICAL_LEAD_RE.search(raw)
        and _HYPOTHETICAL_COST_NUM_RE.search(raw)
        and _HYPOTHETICAL_PRICE_NUM_RE.search(raw)
        and not re.search(r"(?:我们|公司|本公司|账本|门店|客户|本月|上月|最近)", raw)
    )


# Step 2：精确闲聊/测试词集（仅当无问号且完全相等时命中，严禁子串匹配！）
_EXACT_CHITCHAT_TEST_SET: frozenset[str] = frozenset(
    {
        "测试",
        "测试一下",
        "测一下",
        "测测",
        "发个测试",
        "试一下",
        "试试",
        "试试看",
        "test",
        "testing",
        "ping",
        "pong",
        "echo",
        "1",
        "11",
        "111",
        "123",
        "1234",
        "0",
        "a",
        "aa",
        "abc",
        "你好",
        "您好",
        "在吗",
        "在不在",
        "在",
        "有人吗",
        "喂",
        "hi",
        "hello",
        "hey",
        "ok",
        "okay",
        "好的",
        "好",
        "好吧",
        "行",
        "行的",
        "可以",
        "可以的",
        "收到",
        "明白",
        "明白了",
        "知道",
        "知道了",
        "懂了",
        "了解",
        "谢谢",
        "感谢",
        "多谢",
        "不客气",
        "嗯",
        "嗯嗯",
        "哦",
        "哦哦",
        "噢",
        "哈哈",
        "哈哈哈",
        "呵呵",
        "嘿嘿",
        "赞",
        "棒",
        "不错",
        "挺好",
        "没了",
        "没事",
        "没问题",
        "没有了",
        "不用了",
        "算了",
        "退出",
        "再见",
        "拜拜",
        "88",
        "早",
        "早安",
        "早上好",
        "上午好",
        "中午好",
        "下午好",
        "晚上好",
        "晚安",
        "打卡",
        "签到",
        "你是谁",
        "介绍一下",
        "介绍一下自己",
        "你能干嘛",
        "你能做什么",
        "你会什么",
        "你好吗",
    }
)

# Step 3：10 分钟内短追问词表（<=8 字）
_SHORT_FOLLOWUP_CUES: tuple[str, ...] = (
    "还有呢",
    "还有吗",
    "然后呢",
    "具体呢",
    "详细说说",
    "展开说说",
    "展开讲讲",
    "再说说",
    "继续",
    "接着说",
    "下一步",
    "哪几家",
    "哪家",
    "哪个",
    "是谁",
    "名单呢",
    "数字呢",
    "明细呢",
    "多说点",
    "为什么",
    "为啥",
    "啥原因",
    "怎么破",
    "怎么办",
    "怎么改",
    "怎么处理",
    "怎么解决",
    "怎么搞",
    "怎么弄",
    "怎么看",
    "那呢",
    "那上个月呢",
    "上个月呢",
    "上月呢",
    "去年呢",
    "去年同期呢",
    "同比呢",
    "环比呢",
    "这个月呢",
    "那本月呢",
    "那今天呢",
    "今天呢",
    "再往前一个月",
    "往前一个月",
    "还有别的吗",
)
_PREV_MONTH_SHIFT_RE = re.compile(
    r"(?:(?:再)?(?:往前|向前|朝前|往回|向回|朝回)(?:再)?(?:推|挪|移|倒|翻|查|看|算|数)?一?个?月|再上(?:一)?个?月)"
)
_SHORT_FOLLOWUP_CAUSAL_RE = re.compile(r"(?:为什么|为啥|啥原因|怎么破|怎么解决|怎么救|怎么挽回)")
_OFFTOPIC_CHITCHAT_RE = re.compile(
    r"^(?:今天)?天气(?:怎么样|如何)|写[首一]?诗|讲个?笑话|唱[首一]?歌|"
    r"帮我写(?:代码|作文|小说)|你是谁|你叫什么(?:名字)?|介绍一下你?自己|你能(?:干嘛|做什么)|你会什么"
)
_HAS_CONTENT_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

# Step 4：软件售后/运维/计费/权限/接入词表（命中即 L0 0 分，无付费按钮）
_SOFTWARE_SUPPORT_RE = re.compile(
    r"(?:"
    r"软件怎么用|系统怎么用|功能怎么用|这个怎么用|怎么使用|如何使用|使用说明|操作手册|操作指南|使用指南|功能介绍|教程|帮助文档|"
    r"怎么接|如何接|接入erp|连erp|对接erp|erp对接|导入|去重|字段映射|列名|校验报告|数据快照|期初.{0,6}怎么录|怎么录|"
    r"管家婆|金蝶|用友|畅捷通|聚水潭|旺店通|速达|千方百剂|吉客云|思迅|科脉|百草|千牛|"
    r"电脑助手|桌面助手|连接电脑|连mcp|mcp|workbuddy|"
    r"怎么导出|导出excel|导出表格|导出pdf|怎么打印|打印功能|打印出来|"
    r"怎么下载|怎么安装|安装包|怎么升级|怎么更新|更新版本|版本号|新版本|自动更新|手动升级|"
    r"怎么登录|登录不上|登不上去|密码忘了|忘记密码|重置密码|改密码|换密码|账号|子账号|登录密码|"
    r"报错|出错|系统异常|程序异常|服务异常|接口异常|运行异常|闪退|崩溃|白屏|黑屏|打不开|加载不出来|没显示|不显示|显示不全|"
    r"一直转圈|卡顿|很卡|连不上|断网|超时报错|"
    r"(?:报错|错误|状态码|返回|http)\s*(?:502|500|404|403|409)|"
    r"(?:502|500|404|403|409)\s*(?:报错|错误)|端口\s*8000|8000\s*端口|"
    r"(?<!\d)8000(?!(?:\d|\s*(?:元|块|万|箱|件|瓶|盒|袋|家|单|斤|吨|个))).{0,10}(?:打不开|连不上|访问不了|端口|地址|服务|页面)|"
    r"(?:打不开|连不上|访问不了|端口|地址).{0,10}(?<!\d)8000(?!(?:\d|\s*(?:元|块|万|箱|件|瓶|盒|袋|家|单|斤|吨|个)))|"
    r"清缓存|清空缓存|刷新页面|浏览器缓存|微信打开|微信里打不开|手机版|手机端|扫码登录|二维码|平板横屏|"
    r"企业微信|企微|webhook|电子回单|"
    r"积分怎么算|扣分规则|怎么扣分|收费标准|价格表|多少钱一次|怎么充值|充值码|激活码|领激活码|买积分|购买积分|续费|"
    r"积分余额|扣了多少积分|赠分|送的.{0,6}积分|免确认开关|自动扣分上限|"
    r"微信支付|支付宝|开票|发票|对公转账|怎么退分|退积分|扣错了|多扣了|乱扣分|能不能退|"
    r"自有大模型|自有模型|byok|api\s*key|apikey|ollama|配大模型|配置模型|切换模型|deepseek|token|只读令牌|api接口|"
    r"数据安全|会上传吗|隐私保护|隐私授权|脱敏外发|泄露数据|本地部署|局域网|外网访问|端口|重启服务|开机自启|"
    r"防火墙|clash|代理连不上|备份|迁移数据|日志文件|定时自动同步|健康检查|环境自检|postgresql|开源协议|"
    r"没有权限|无权限|权限怎么开|新增用户|添加员工|改角色|切换角色|角色视角|演示模式|demo模式|离线演示|测试数据|"
    r"打标签|维度树|阈值在哪里|挂起区样本|撤销.{0,8}规则|悬浮球|语音输入|怎么设置.{0,10}表|抬头名称|"
    r"没数据|数据不对|对不上账|数据没更新|同步失败|乱码|按钮|菜单在哪|界面|字体|深色模式|暗黑模式|聊天记录|新对话|"
    r"联系客服|人工客服|找客服|官方客服|技术支持|售后|微信群|反馈bug|提需求|关闭云端|启动商贸"
    r")",
    re.IGNORECASE,
)

# 综合经营全盘体检判定：问公司整体问题/为什么不赚钱/全面诊断（且非单一窄标的查数）
_HOLISTIC_HEALTH_DIAG_RE = re.compile(
    r"(?:为什么不赚钱|为啥不赚钱|怎么不赚钱|不赚钱|问题出在哪|出了什么问题|"
    r"主要.{0,4}问题|哪里在漏钱|利润去哪了|全面诊断|全盘诊断|系统诊断|深度诊断|"
    r"经营诊断|经营体检|全面体检|诊断.{0,12}(?:经营|公司|生意|问题|一下)|"
    r"公司经营.{0,12}(?:问题|诊断|把脉|怎么))"
)
_NARROW_SINGLE_DOMAIN_RE = re.compile(
    r"(?:临期|快过期|死货|效期|发货|签收|盘点|对账|业务员排行|人效排行|毛利三因子|毛利瀑布)"
)
# （仅匹配意图/归因/策略谓词，绝不把裸领域名词单独当复杂谓词！）
_EXPERT_COMPLEX_RE = re.compile(
    r"(?:"
    # 1) 因果/根因/深度归因/诊断类
    r"为什么|为啥|啥原因|什么原因|原因是什么|哪些原因|根本原因|深层原因|核心原因|根因|归因|"
    r"(?:分析|剖析|深挖|查明|找找|讲讲|说说).{0,12}原因|"
    r"深度诊断|全面诊断|系统诊断|全盘诊断|机制诊断|隐性逻辑|深度分析|系统分析|全面分析|深度复盘|经营复盘|"
    r"专家诊断|请专家|专家怎么看|行业专家|诊断.{0,12}(?:风险|隐患|问题|根因|原因|是否|存在|一下)|"
    r"到底.{0,10}(?:出|卡|错|怎么|哪|是)|哪个环节卡|出了什么问题|问题出在哪|瓶颈|漏洞在哪|致命隐患|隐患在哪|"
    r"是不是.{0,14}(?:虚假|压货|截留|倒挂|造成|导致|因为|被)|"
    # 2) 战略破局 / 止损 / 挽回 / 重构 / 转型 / 方案设计 / 重大权衡取舍
    r"破局|怎么破|如何破|应对|怎么转型|如何转型|怎么改革|如何改革|"
    r"怎么重构|如何重构|重构货盘|重构渠道|品类重构|货盘重构|保推控清|保-推-控-清|"
    r"组合空白|可卖未卖|老店假流失|假流失|赊销虚假繁荣|虚假繁荣|虚盈|压货透支|"
    r"怎么定价|定价策略|提成方案|激励方案|绩效考核|考核方案|薪酬|干股|分红方案|组织架构|团队改革|"
    r"目标拆解|年度规划|季度规划|渠道规划|招商打法|区域作战|竞争策略|战略|护城河|"
    r"怎么挽回|如何挽回|挽回方案|挽回战役|攻坚战役|怎么止损|如何止损|止损线|怎么扭转|如何扭转|扭亏|怎么救|如何自救|止血|"
    r"策略建议|打法建议|作战方案|行动方案|落地方案|整改方案|怎么整改|如何整改|改善方案|优化方案|清库|清仓|回款方案|催收方案|"
    r"谈判|重谈条款|重谈|怎么权衡|怎么取舍|如何抉择|如何权衡|利弊|优劣对比|"
    r"是.{1,18}还是|应该先.{1,14}还是|哪些该.{1,12}哪些该|该不该|"
    r"要不要.{0,10}(?:砍|停|换|接|缩|放|冲|转|建|收|把)|"
    r"怎么搭建|如何搭建|怎么建立|如何建立|怎么设定|如何设定|怎么制定|如何制定|"
    r"怎么治理|如何治理|怎么管控|如何管控|怎么收紧|如何收紧|怎么切入|如何切入|"
    r"怎么重建|如何重建|怎么化解|如何化解|怎么复制打法|"
    r"怎么把.{1,20}(?:沉淀|扩品|激活)|怎么用数据识别|全链路怎么|怎么解决.{1,12}问题|"
    r"怎么调整考核|怎么改|怎么算清账|怎么把控清货|怎么重新划分|怎么系统性培育|怎么守住|怎么降低经营风险|排线和起送"
    r")",
    re.IGNORECASE,
)

# 强危机/结构性冲突信号（仅当同时带建议/疑问意图时升级为 Step 6 专家深度，裸出现不触发）
_EXPERT_CRISIS_SIGNAL_RE = re.compile(
    r"(?:暴跌|腰斩|飙升|恶化|激增|暴涨|锐减|崩盘|危机|冲击|资金链|盈亏平衡|"
    r"毛利倒挂|倒挂|分化严重|爆仓|截胡|截留|躺平|窜货破价|价盘|硬折扣|供应链|投产比|roi)",
    re.IGNORECASE,
)

# Step 5：标准参谋正向业务领域白名单（必须在本句原文/方言归一中直接命中！）
_BUSINESS_DOMAIN_RE = re.compile(
    r"(?:"
    r"销售|营收|业绩|动销|销量|复购|开单|客单价|经营|生意|先办哪几件事|"
    r"毛利|利润|成本|费用|返利|价盘|价格带|折扣|赚钱|净利|"
    r"库存|临期|过期|效期|滞销|缺货|断货|补货|周转|仓库|呆滞|清库|备货|安全库存|"
    r"门店|网点|终端|客户|老店|大客户|重点店|新店|腰部|铺货|渠道|区域|片区|线路|大超|商超|餐饮|社区团购|"
    r"应收|欠款|回款|账期|账龄|赊销|坏账|对账|资金|现金流|信用额度|催收|"
    r"退货|销退|退换货|订单|起订量|履约|配送|送货|车销|发运|发货|损耗|"
    r"商品|单品|品类|爆品|新品|老品|畅销|商品结构|sku|饮料|粮油|调料|酒水|休闲|货架|"
    r"采购|进货|供应商|厂家|品牌|竞品|促销|搭赠|陈列|"
    r"业务员|人效|拜访|铺市|团队|预警|风险|硬折扣|窜货|即时零售|闪电仓|供应链"
    r")",
    re.IGNORECASE,
)

# Step 5：标准参谋正向建议/动作问法白名单（必须在本句原文中直接命中！）
_STANDARD_ADVISORY_RE = re.compile(
    r"(?:"
    r"(?:怎么|如何|怎样|该如何|应该怎么|该怎么|如何才能|怎么才能)[\u4e00-\u9fffA-Za-z0-9]{1,12}|"
    r"怎么办|建议|点评|评估|把把脉|研判|支招|推荐|适合|拍板|重点关注|补货还是|"
    r"健不健康|健康吗|稳不稳|合不合理|正常吗|算高吗|算低吗|值不值得|划不划算|"
    r"要不要|该不该|优先|先办哪|先抓什么|先处理哪|先催哪|最要紧|最不能拖|按什么顺序|"
    r"需要注意|要注意什么|风险点|异常指标|有没有.{0,6}(?:风险|隐患|苗头|问题|空间)|"
    r"增长空间|压缩空间|比较合适|最合适|最见效|最有效|最划算|才不容易|什么重点|聊什么|怎么看"
    r")"
)

# Step 4：纯事实查询短语（若无因果/策略/建议问法，必归 L0 0 分）
_PURE_FACT_ONLY_RE = re.compile(
    r"(?:多少|几家|几个|几单|几件|几箱|几条|哪几家|哪些|谁|名单|明细|列表|清单|"
    r"排行|排名|前十|前五|前三|前3|前5|前10|top\d*|汇总|总计|合计|余额|占比|比率|"
    r"日报|周报|月报|晨报|总览|概况|全貌|趋势图|走势|数据)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class UtteranceChannelDirectives:
    """用户本句显式表达的通道、付费、润色与仅查数减权限制。"""

    forbid_remote: bool = False
    forbid_paid: bool = False
    forbid_polish: bool = False
    forbid_analysis: bool = False
    matched_directive: str = ""


@dataclass(frozen=True)
class SmartRouteResult:
    """确定性 6 步口语路由判定结果。"""

    decision: RouteDecision
    reason: str
    cleaned_message: str
    normalized_message: str
    effective_intent: str
    inherited_context: bool = False
    is_complex_expert: bool = False
    force_local_fact: bool = False
    show_paid_cta: bool = False
    forbid_remote: bool = False
    forbid_paid: bool = False
    forbid_polish: bool = False
    matched_business_term: str = ""
    matched_advisory_term: str = ""
    matched_expert_term: str = ""


@dataclass(frozen=True)
class TurnPreprocessResult:
    """全通道共用的前置口语预处理结果（本地/演示/BYOK/云端一致生效）。"""

    is_chitchat_or_empty: bool
    reason: str
    cleaned_message: str
    normalized_message: str
    effective_intent: str
    inherited_context: bool = False


GLOBAL_COMPANY_RESET_RE = re.compile(r"全公司|全盘|公司整体|公司总共|公司一共|总盘")
STORE_SCOPE_RESET_RE = re.compile(r"全部门店|所有门店|全部客户|所有客户|各门店|不限门店")
PRODUCT_SCOPE_RESET_RE = re.compile(
    r"全部商品|所有商品|全部单品|所有单品|全部品项|所有品项|全品类|不限商品"
)
COMPANY_RESET_RE = re.compile(
    r"全公司|全盘|公司整体|公司总共|公司一共|总盘|"
    r"全部门店|全部商品|全部客户|所有门店|所有商品|各门店|全品类|不限门店|不限商品"
)


def _has_company_reset_cue(cleaned: str) -> bool:
    return bool(COMPANY_RESET_RE.search(cleaned))


def compute_turn_age_seconds(
    prev_turn_ts: int | float | None, *, now_ts: float | None = None
) -> float | None:
    """统一计算上一轮时间戳距今秒数（保留负号以拒绝未来时间戳，严禁截断为 0）。"""
    if prev_turn_ts is None:
        return None
    now_val = time.time() if now_ts is None else float(now_ts)
    return now_val - float(prev_turn_ts)


def _evaluate_followup_inheritance(
    *,
    cleaned: str,
    effective_intent: str,
    p_intent: str,
    prev_turn_age_seconds: float | None,
) -> tuple[bool, str]:
    """预处理、智能分流与 BYOK 重算共用的单一多轮追问继承判据（严格 [0, 600] 秒）。"""
    if (
        not p_intent
        or p_intent not in ai_advisor._VALID_EXPLICIT_INTENTS
        or prev_turn_age_seconds is None
        or not (0.0 <= float(prev_turn_age_seconds) <= 600.0)
    ):
        return False, effective_intent

    is_anaphoric_followup = (
        any(cue in cleaned for cue in _SHORT_FOLLOWUP_CUES)
        and (
            effective_intent in {"overview", p_intent}
            or (p_intent == "growth_meta_diagnosis" and effective_intent == "inventory_expiry")
        )
    ) or (
        effective_intent not in {"help", "connector_help"}
        and (
            cleaned.startswith(("那", "这", "它", "另外", "再看看"))
            or cleaned.endswith(("呢", "呢？", "吗"))
            or _PREV_MONTH_SHIFT_RE.search(cleaned) is not None
        )
        and effective_intent != "business_health_diagnosis"
    )
    has_anaphoric_entity_ref = bool(
        re.search(
            r"(?:这个|这款|该|此|上面(?:那个|这个)?)(?:商品|单品|品项|SKU|sku|产品|货品|品类|门店|客户|店)"
            r"|(?:这家|那家|同一家|同一|还是这家|原|该|此)(?:门店|店|客户)?"
            r"|它的|他的|她的|其(?:毛利|净销|销售|退货|库存|回款|应收)",
            cleaned,
        )
    )
    has_company_reset_cue = _has_company_reset_cue(cleaned)
    has_continuation_cue = _CONTINUATION_FOLLOWUP_RE.search(cleaned) is not None
    has_caliber_followup_cue = _CALIBER_FORMULA_FOLLOWUP_RE.search(cleaned) is not None
    followup_eligible = (
        (len(cleaned) <= 8 and is_anaphoric_followup)
        or (len(cleaned) <= 14 and _PREV_MONTH_SHIFT_RE.search(cleaned) is not None)
        or (
            len(cleaned) <= 32
            and has_anaphoric_entity_ref
            and effective_intent not in {"help", "connector_help", "business_health_diagnosis"}
        )
        or (
            len(cleaned) <= 28
            and has_continuation_cue
            and effective_intent not in {"help", "connector_help", "business_health_diagnosis"}
        )
        or (
            len(cleaned) <= 44
            and has_caliber_followup_cue
            and effective_intent in {"overview", "margin_waterfall", "attribution", "expenses"}
            and p_intent
            in {
                "overview",
                "margin_waterfall",
                "attribution",
                "expenses",
                "business_health_diagnosis",
            }
        )
        or (len(cleaned) <= 16 and has_company_reset_cue and is_anaphoric_followup)
    )
    if not followup_eligible:
        return False, effective_intent
    resolved_intent = p_intent if effective_intent == "overview" else effective_intent
    return True, resolved_intent


def is_explicit_restriction_reset_utterance(message: str) -> bool:
    """判断用户是否显式发起全新话题或明确解除上轮禁上云/禁付费限制。"""
    cleaned, _ = _strip_polite_affixes(message)
    if not cleaned:
        return False
    if _EXPLICIT_RESTRICTION_RESET_RE.search(cleaned) is not None:
        return True
    return _DOUBLE_NEG_ALLOW_RE.search(cleaned) is not None


def is_continuation_utterance(message: str) -> bool:
    """判断本句是否显式承接上一轮语境（用于单向继承禁付费/禁上云减权约束，不依赖短句字数上限）。"""
    cleaned, _ = _strip_polite_affixes(message)
    if not cleaned:
        return False
    if is_explicit_restriction_reset_utterance(message):
        return False
    if _CONTINUATION_FOLLOWUP_RE.search(cleaned) is not None:
        return True
    if any(cue in cleaned for cue in _SHORT_FOLLOWUP_CUES) and len(cleaned) <= 16:
        return True
    return _PREV_MONTH_SHIFT_RE.search(cleaned) is not None


def preprocess_advisor_turn(
    message: str,
    *,
    prev_intent: str | None = None,
    prev_turn_age_seconds: float | None = None,
    explicit_intent: str | None = None,
) -> TurnPreprocessResult:
    """执行 Step 1~3 前置预处理：空白/表情/闲聊拦截、方言纠错重分类、10 分钟短追问继承。"""
    cleaned, has_q = _strip_polite_affixes(message)
    normalized = _normalize_dialect(cleaned)
    p_intent = str(prev_intent or "").strip().lower()
    has_fresh_prev = bool(
        p_intent
        and p_intent in ai_advisor._VALID_EXPLICIT_INTENTS
        and prev_turn_age_seconds is not None
        and 0.0 <= float(prev_turn_age_seconds) <= 600.0
    )

    nfkc_cleaned = unicodedata.normalize("NFKC", cleaned)
    if not cleaned or _HAS_CONTENT_CHAR_RE.search(nfkc_cleaned) is None:
        return TurnPreprocessResult(
            is_chitchat_or_empty=True,
            reason="empty_or_emoji",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent="help",
        )

    compact_no_punct = _PUNCT_STRIP_RE.sub("", nfkc_cleaned).lower()
    if (not has_q) and compact_no_punct in _EXACT_CHITCHAT_TEST_SET:
        return TurnPreprocessResult(
            is_chitchat_or_empty=True,
            reason="exact_chitchat_or_test",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent="help",
        )

    is_pure_digits = compact_no_punct.isdigit() and not any(
        k in cleaned for k in ("单", "号", "年", "月")
    )
    if (
        is_pure_digits
        and not has_fresh_prev
        and not (
            explicit_intent
            and explicit_intent.strip().lower() in ai_advisor._VALID_EXPLICIT_INTENTS
        )
    ):
        return TurnPreprocessResult(
            is_chitchat_or_empty=True,
            reason="pure_digits",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent="help",
        )

    if _OFFTOPIC_CHITCHAT_RE.search(cleaned) and _BUSINESS_DOMAIN_RE.search(normalized) is None:
        return TurnPreprocessResult(
            is_chitchat_or_empty=True,
            reason="offtopic_chitchat",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent="help",
        )

    if explicit_intent and explicit_intent.strip().lower() in ai_advisor._VALID_EXPLICIT_INTENTS:
        base_intent = explicit_intent.strip().lower()
        inherited_for_explicit = False
        if has_fresh_prev and base_intent not in {"help", "connector_help"}:
            inherited_for_explicit, _ = _evaluate_followup_inheritance(
                cleaned=cleaned,
                effective_intent=base_intent,
                p_intent=p_intent,
                prev_turn_age_seconds=prev_turn_age_seconds,
            )
        return TurnPreprocessResult(
            is_chitchat_or_empty=False,
            reason="explicit_intent",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=base_intent,
            inherited_context=inherited_for_explicit,
        )

    if is_pure_digits and has_fresh_prev:
        return TurnPreprocessResult(
            is_chitchat_or_empty=False,
            reason="digit_followup",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=p_intent,
            inherited_context=True,
        )

    # 仅在未命中特定业务意图（仍落 overview）时，再用方言纠错后文本重判
    # （防“停购->客户流失”误抢假流失）
    raw_intent = ai_advisor.classify_advisor_intent(message)
    effective_intent = (
        ai_advisor.classify_advisor_intent(normalized)
        if raw_intent == "overview" and normalized
        else raw_intent
    )

    inherited_context, effective_intent = _evaluate_followup_inheritance(
        cleaned=cleaned,
        effective_intent=effective_intent,
        p_intent=p_intent,
        prev_turn_age_seconds=prev_turn_age_seconds,
    )

    return TurnPreprocessResult(
        is_chitchat_or_empty=False,
        reason="ok",
        cleaned_message=cleaned,
        normalized_message=normalized,
        effective_intent=effective_intent,
        inherited_context=inherited_context,
    )


def _strip_polite_affixes(raw: str) -> tuple[str, bool]:
    s = _ZERO_WIDTH_RE.sub("", str(raw or "")).strip()
    s = _MULTI_SPACE_RE.sub(" ", s)
    has_q = bool(_QUESTION_MARK_RE.search(s))
    prev = None
    while prev != s and s:
        prev = s
        s = _LEADING_POLITE_RE.sub("", s).strip()
        # 保留短追问核心词（如“还有呢”“具体呢”“名单呢”“那呢”），避免剥掉句尾“呢”导致短追问失效
        if len(s) <= 8 and any(cue in s for cue in _SHORT_FOLLOWUP_CUES):
            break
        s = _TRAILING_POLITE_RE.sub("", s).strip()
    s = s.strip(" ，,。、：:!！?？~～")
    return s, has_q


def _normalize_dialect(text: str) -> str:
    out = text
    for src, dst in _DIALECT_AND_TYPO_MAP:
        if src in out:
            out = out.replace(src, dst)
    return out


def _clause_forbids_remote_or_paid(clause: str) -> tuple[bool, bool, bool]:
    """在单子句内按「否定意图 × 目标概念」判定是否禁远端外传或禁收费扣分（支持正序与宾语前置）。"""
    c = clause.strip()
    if not c:
        return False, False, False
    forbid_local = bool(_FORBID_REMOTE_LOCAL_ONLY_RE.search(c))
    c_clean = _EPISTEMIC_OR_SYMPTOM_NEG_RE.sub(" ", c)
    has_neg = bool(_CLAUSE_PROHIBIT_NEG_RE.search(c_clean))
    forbid_cloud = False
    forbid_paid_hit = bool(_ZERO_CREDIT_RE.search(c_clean))
    if has_neg:
        if _REMOTE_EGRESS_CONCEPT_RE.search(c_clean) is not None or (
            _DATA_NOUN_EGRESS_RE.search(c_clean) is not None
        ):
            forbid_cloud = True
        if _PAID_CREDIT_CONCEPT_RE.search(c_clean) is not None or (
            _PAID_MONEY_ACTION_RE.search(c_clean) is not None
            and _PAID_MONEY_OBJECT_RE.search(c_clean) is not None
            and _THIRD_PARTY_SUBJECT_RE.search(c_clean) is None
        ):
            forbid_paid_hit = True
    return forbid_local, forbid_cloud, forbid_paid_hit


def evaluate_utterance_channel_directives(message: str) -> UtteranceChannelDirectives:
    """把“是否要分析”“是否允许远端”“是否允许收费”“是否允许润色”分开判定。

    - 双否定（如“不要只报数字”“并不是不让上云”）先掩码，绝不误判成禁用分析或禁上云；
    - 子句级「否定意图 × 远端/计费概念」组合判定，覆盖宾语前置与口语代词；
    - 禁上云/仅本地/禁扣分/禁花钱属于硬性减权约束，绝不被后面的“为什么/建议”覆盖；
    - 仅口语催促词（如“别废话，直接说为什么…”）允许被后续明确因果问题覆盖。
    """
    cleaned, _ = _strip_polite_affixes(message)
    if not cleaned:
        return UtteranceChannelDirectives()
    masked = _DOUBLE_NEG_ONLY_RE.sub(" ", cleaned)
    masked = _DOUBLE_NEG_ALLOW_RE.sub(" ", masked)
    forbid_local = False
    forbid_cloud = False
    forbid_paid_hit = False
    for clause in re.split(r"[，,。；;！？!?\n]+", masked):
        c_local, c_cloud, c_paid = _clause_forbids_remote_or_paid(clause)
        forbid_local = forbid_local or c_local
        forbid_cloud = forbid_cloud or c_cloud
        forbid_paid_hit = forbid_paid_hit or c_paid

    forbid_remote = forbid_local or forbid_cloud
    forbid_paid = forbid_remote or forbid_paid_hit
    # 价格不明或禁止远端时均关闭外部润色网关，留在本机确定性查账
    forbid_polish = forbid_remote or forbid_paid

    forbid_analysis = False
    m_ana = _FORBID_ANALYSIS_RE.search(masked)
    if m_ana is not None:
        forbid_analysis = True
    else:
        m_terse = _STYLE_TERSE_RE.search(masked)
        if m_terse is not None:
            after_terse = _normalize_dialect(masked[m_terse.end() :])
            if not _EXPLICIT_CAUSAL_AFTER_NEG_RE.search(after_terse):
                forbid_analysis = True

    if forbid_analysis:
        forbid_polish = True

    tag = (
        "local_only"
        if forbid_local
        else (
            "forbid_cloud"
            if forbid_cloud
            else (
                "forbid_paid" if forbid_paid_hit else ("forbid_analysis" if forbid_analysis else "")
            )
        )
    )
    return UtteranceChannelDirectives(
        forbid_remote=forbid_remote,
        forbid_paid=forbid_paid,
        forbid_polish=forbid_polish,
        forbid_analysis=forbid_analysis,
        matched_directive=tag,
    )


def route_advisor_message(
    message: str,
    *,
    intent: str,
    prev_intent: str | None = None,
    prev_turn_age_seconds: float | None = None,
    cloud_sensitive_signal_waiver: bool = False,
    explicit_channel: str = "auto",
    forbid_remote: bool = False,
    forbid_paid: bool = False,
) -> SmartRouteResult:
    """执行确定性 6 步口语智能分流，保证闲聊/测试/售后/纯查数/短追问/禁付费 0 误扣。"""
    cleaned, has_q = _strip_polite_affixes(message)
    normalized = _normalize_dialect(cleaned)

    # ---------- Step 1：清洗后为空直返 L0 0 分 ----------
    if not cleaned:
        return SmartRouteResult(
            decision="local_free",
            reason="empty_after_clean",
            cleaned_message="",
            normalized_message="",
            effective_intent=intent,
            show_paid_cta=False,
        )

    directives = evaluate_utterance_channel_directives(message)
    eff_forbid_remote = bool(
        forbid_remote or directives.forbid_remote or explicit_channel == "local"
    )
    eff_forbid_paid = bool(forbid_paid or directives.forbid_paid or eff_forbid_remote)
    eff_forbid_polish = bool(directives.forbid_polish or eff_forbid_remote or eff_forbid_paid)
    force_local_fact = directives.forbid_analysis

    # ---------- Step 2：精确闲聊/测试拦截（无问号 + 完全相等，严禁子串匹配） ----------
    compact_no_punct = _PUNCT_STRIP_RE.sub("", cleaned).lower()
    if (not has_q) and compact_no_punct in _EXACT_CHITCHAT_TEST_SET:
        return SmartRouteResult(
            decision="local_free",
            reason="exact_chitchat_or_test",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=intent,
            show_paid_cta=False,
        )

    # ---------- Step 2.5：纯假设/虚构且要求不查真实账本题（零查账、零误扣） ----------
    if is_fictional_no_ledger_request(message):
        return SmartRouteResult(
            decision="local_free",
            reason="fictional_no_ledger",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=intent,
            show_paid_cta=False,
            forbid_remote=True,
            forbid_paid=True,
            forbid_polish=True,
        )

    # ---------- Step 3：10 分钟内多轮追问继承（与 preprocess_advisor_turn 完全同源） ----------
    effective_intent = intent
    if effective_intent == "overview" and normalized:
        reclassified = ai_advisor.classify_advisor_intent(normalized)
        if reclassified != "overview":
            effective_intent = reclassified
    p_intent = str(prev_intent or "").strip().lower()
    is_pure_digits = compact_no_punct.isdigit() and not any(
        k in cleaned for k in ("单", "号", "年", "月")
    )
    if (
        is_pure_digits
        and p_intent
        and p_intent in ai_advisor._VALID_EXPLICIT_INTENTS
        and prev_turn_age_seconds is not None
        and 0.0 <= float(prev_turn_age_seconds) <= 600.0
    ):
        inherited_context = True
        if effective_intent == "overview":
            effective_intent = p_intent
    else:
        inherited_context, effective_intent = _evaluate_followup_inheritance(
            cleaned=cleaned,
            effective_intent=effective_intent,
            p_intent=p_intent,
            prev_turn_age_seconds=prev_turn_age_seconds,
        )

    # ---------- Step 4：软件售后（OR 规则）与答案形态优先（必然 L0 0 分） ----------
    if (
        intent in {"help", "safety_floor"}
        or effective_intent in {"help", "safety_floor"}
        or (p_intent in {"help", "safety_floor"} and inherited_context)
        or _SOFTWARE_SUPPORT_RE.search(cleaned)
        or _SOFTWARE_SUPPORT_RE.search(normalized)
    ):
        return SmartRouteResult(
            decision="local_free",
            reason="software_support_or_help",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=inherited_context,
            show_paid_cta=False,
        )

    if explicit_channel == "local":
        return SmartRouteResult(
            decision="local_free",
            reason="user_selected_local",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=inherited_context,
            show_paid_cta=False,
            forbid_remote=True,
            forbid_paid=True,
            forbid_polish=True,
        )

    if eff_forbid_remote:
        return SmartRouteResult(
            decision="local_free",
            reason=f"utterance_{directives.matched_directive or 'forbid_remote'}",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=inherited_context,
            show_paid_cta=False,
            forbid_remote=True,
            forbid_paid=True,
            forbid_polish=True,
        )

    if eff_forbid_paid:
        return SmartRouteResult(
            decision="local_free",
            reason=f"utterance_{directives.matched_directive or 'forbid_paid'}",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=inherited_context,
            show_paid_cta=False,
            forbid_remote=False,
            forbid_paid=True,
            forbid_polish=True,
        )

    if force_local_fact:
        return SmartRouteResult(
            decision="local_free",
            reason="force_local_fact",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=inherited_context,
            force_local_fact=True,
            show_paid_cta=False,
            forbid_polish=True,
        )

    if (
        intent in ai_advisor._LOCAL_ONLY_INTENTS
        or effective_intent in ai_advisor._LOCAL_ONLY_INTENTS
    ) and not cloud_sensitive_signal_waiver:
        return SmartRouteResult(
            decision="local_free",
            reason="local_only_intent_no_waiver",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=inherited_context,
            show_paid_cta=False,
            forbid_remote=eff_forbid_remote,
            forbid_paid=eff_forbid_paid,
            forbid_polish=eff_forbid_polish,
        )

    # ---------- Step 5 先判 Step 6 复杂专家谓词 ----------
    m_biz = _BUSINESS_DOMAIN_RE.search(normalized)
    m_adv = _STANDARD_ADVISORY_RE.search(normalized)
    m_exp = _EXPERT_COMPLEX_RE.search(normalized)
    m_crisis = _EXPERT_CRISIS_SIGNAL_RE.search(normalized)

    # 短追问（inherited_context=True）绝不自动扣分：
    # - 仅当追问本身含明确因果/破局词（如“为什么”“怎么破”）才转 Step 6 弹确认条（0 自动扣分）；
    # - 其余短追问（“还有呢”“具体呢”“哪几家”“展开说说”等）一律 L0 0 分！
    if inherited_context:
        if _SHORT_FOLLOWUP_CAUSAL_RE.search(normalized) and effective_intent not in {
            "help",
            "safety_floor",
        }:
            return SmartRouteResult(
                decision="confirm_expert",
                reason="short_followup_causal_confirm",
                cleaned_message=cleaned,
                normalized_message=normalized,
                effective_intent=effective_intent,
                inherited_context=True,
                is_complex_expert=True,
                show_paid_cta=True,
                matched_expert_term=cleaned,
            )
        return SmartRouteResult(
            decision="local_free",
            reason="short_followup_local_free",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            inherited_context=True,
            show_paid_cta=False,
        )

    # 复杂经营归因/危机/策略决策（须同时具备业务语境，或已明确要求分析原因且落入归因意图）
    is_complex_expert = bool(
        m_exp is not None
        and (
            m_biz is not None
            or (
                effective_intent == "attribution"
                and _ANALYZE_CAUSE_RE.search(normalized) is not None
            )
        )
    )
    if not is_complex_expert and m_crisis is not None and m_biz is not None and m_adv is not None:
        is_complex_expert = True
    if (
        not is_complex_expert
        and m_biz is not None
        and m_adv is not None
        and effective_intent
        in {"attribution", "growth_meta_diagnosis", "business_health_diagnosis"}
        and len(cleaned) >= 12
    ):
        is_complex_expert = True

    # P0-1：收费判据与作答意图统一——复杂综合经营诊断自动升级为全盘体检
    if (
        is_complex_expert
        and effective_intent in {"overview", "margin_waterfall"}
        and _HOLISTIC_HEALTH_DIAG_RE.search(normalized) is not None
        and _NARROW_SINGLE_DOMAIN_RE.search(normalized) is None
    ):
        effective_intent = "business_health_diagnosis"

    if is_complex_expert:
        return SmartRouteResult(
            decision="confirm_expert",
            reason="complex_expert_diagnosis",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            is_complex_expert=True,
            show_paid_cta=True,
            matched_business_term=m_biz.group(0) if m_biz else "",
            matched_advisory_term=m_adv.group(0) if m_adv else "",
            matched_expert_term=(
                m_exp.group(0) if m_exp else (m_crisis.group(0) if m_crisis else effective_intent)
            ),
        )

    # 若用户手动选了“专家深度”且带明确业务+问法，一律进 Step 6 弹确认条（不静默扣 50 分）
    if explicit_channel == "cloud_expert" and m_biz is not None and m_adv is not None:
        return SmartRouteResult(
            decision="confirm_expert",
            reason="explicit_expert_confirm",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            is_complex_expert=True,
            show_paid_cta=True,
            matched_business_term=m_biz.group(0),
            matched_advisory_term=m_adv.group(0),
            matched_expert_term="explicit_cloud_expert",
        )

    # ---------- Step 5 后判：严格正向白名单自动标准参谋（本句原文同时命中业务词+问法词） ----------
    _pure_lookup_how = re.search(
        r"(?:怎么查|如何查|怎么看|怎么看的|怎么算|在哪看|在哪里看|在哪查|在哪里查)",
        normalized,
    )
    if (
        len(cleaned) >= 5
        and m_biz is not None
        and m_adv is not None
        and not (_PURE_FACT_ONLY_RE.search(normalized) and _pure_lookup_how is not None)
    ):
        return SmartRouteResult(
            decision="auto_standard",
            reason="strict_whitelist_standard",
            cleaned_message=cleaned,
            normalized_message=normalized,
            effective_intent=effective_intent,
            show_paid_cta=False,
            matched_business_term=m_biz.group(0),
            matched_advisory_term=m_adv.group(0),
        )

    # 默认兜底：纯查数 / 名单 / 纯汇报 / 未识别语 / 孤立方言 → L0 0 分
    return SmartRouteResult(
        decision="local_free",
        reason="pure_fact_or_unrecognized_local_free",
        cleaned_message=cleaned,
        normalized_message=normalized,
        effective_intent=effective_intent,
        show_paid_cta=False,
        matched_business_term=m_biz.group(0) if m_biz else "",
    )
