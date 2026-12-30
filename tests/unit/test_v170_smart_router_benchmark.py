"""v1.7.0 口语智能分流冻结评测集（>=600 禁扣 0 误扣 + >=150 高价值召回 <=10% 漏判）与确认条回归。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from shangmao.api.advisor_router import route_advisor_message

pytestmark = pytest.mark.unit

_STATIC_COCKPIT = (
    Path(__file__).resolve().parents[2] / "src" / "shangmao" / "api" / "static" / "cockpit"
)


def _build_frozen_zero_false_deduct_queries() -> list[tuple[str, str, str, float | None, str]]:
    """构造 >= 600 条冻结禁扣题库：(category, query, intent, prev_age_sec, prev_intent)。

    分布严格对齐方案 A §4.2：
    - 软件售后 >= 100
    - 短追问 >= 50
    - 方言/语音错字纯查数或孤立语 >= 50
    - 纯查数/名单/闲聊/否定 >= 400
    """
    cases: list[tuple[str, str, str, float | None, str]] = []

    # 1) 软件售后（110 条）：安装、登录、密码、ERP导入、报错、充值、积分、手机端、权限、备份等
    support_queries = [
        "怎么接入我自己公司的 ERP",
        "ERP怎么导出表格",
        "如何导入管家婆数据",
        "千牛导出的excel怎么上传",
        "用友导出的csv上传报错",
        "金蝶的销售表怎么导进来",
        "速达ERP怎么对接这个软件",
        "百草进销存导出来的文件格式不对怎么办",
        "旺店通怎么同步过来",
        "怎么连接电脑AI助手",
        "MCP怎么配置到Claude",
        "WorkBuddy怎么绑定这个系统",
        "忘记密码了怎么重置",
        "管理员登录密码输错了锁住了怎么办",
        "怎么新增业务员账号",
        "怎么给财务开一个子账号",
        "怎么停用离职员工的账号",
        "手机微信打不开工作台页面",
        "手机端怎么扫码登录",
        "手机访问局域网连不上怎么解决",
        "页面一直提示刷新怎么回事",
        "浏览器缓存清不掉怎么办",
        "怎么把深色模式切换回浅色",
        "怎么更新到最新版本",
        "安装包下载失败了怎么办",
        "Windows装不上提示缺环境",
        "Mac电脑怎么启动商贸Bot",
        "服务启动失败端口8000被占用了",
        "数据库连接失败报错500",
        "怎么备份本机数据库",
        "换了一台电脑怎么迁移数据",
        "激活码在哪领怎么输入",
        "充值码兑换失败提示无效",
        "积分余额不显示怎么刷新",
        "怎么查看扣了多少积分",
        "积分怎么充值支持微信支付吗",
        "怎么接入我自己申请的DeepSeek API Key",
        "自有大模型Ollama怎么连本地端口",
        "BYOK测试连接失败怎么排查",
        "怎么关闭云端专家智囊团",
        "隐私授权开关在哪里打开",
        "敏感信号脱敏外发是什么功能怎么关",
        "为什么提示没有权限看毛利",
        "业务员角色能看到哪些菜单",
        "怎么把预警消息推送到企业微信",
        "企微机器人Webhook在哪配置",
        "原单电子回单点不开报404",
        "怎么导出Excel报表",
        "图表加载不出来白屏了",
        "筛选时间区间怎么选自定义日期",
        "演示模式怎么退出切回自己账本",
        "怎么删除刚才导错的一批数据",
        "重复导入了两次销售单怎么去重",
        "字段映射不对提示缺客户编码",
        "列名不匹配怎么自定义映射模板",
        "为什么导入后数字和ERP对不上",
        "校验报告里提示红灯怎么修",
        "数据快照怎么重跑",
        "怎么修改公司抬头名称",
        "系统卡顿响应慢怎么办",
        "界面字体太小怎么调大",
        "怎么联系你们官方客服微信",
        "有没有操作手册或视频教程",
        "这个功能是干嘛的怎么用",
        "新对话按钮在哪里点",
        "历史聊天记录保存在哪里",
        "怎么退出当前登录账号",
        "局域网其他同事怎么访问我的电脑",
        "防火墙拦截了8000端口怎么放行",
        "Clash开了代理连不上云端报错",
        "开启严格断网模式怎么恢复",
        "离线演示包怎么打包发给客户",
        "怎么查看当前软件版本号",
        "日志文件放在哪个文件夹",
        "定时自动同步脚本怎么设置",
        "怎么给门店打标签分类",
        "维度树怎么新增片区节点",
        "预警阈值在哪里调大调小",
        "规则挂起区样本怎么审核",
        "怎么撤销刚才确认的映射规则",
        "AI参谋悬浮球能不能关掉",
        "为什么语音输入打出来的字乱码",
        "打印出来排版错位怎么办",
        "平板横屏显示不全怎么调",
        "二维码扫出来过期了怎么办",
        "怎么修改绑定手机号",
        "账号安全日志在哪里看",
        "Token过期了怎么重新生成",
        "API接口文档在哪里看",
        "只读令牌怎么创建给外部分析用",
        "怎么清空缓存重新拉取数据",
        "软件收费标准是什么怎么买",
        "免费送的2000积分什么时候过期",
        "为什么刚才问了一句扣了分能不能退",
        "专家免确认开关在哪开启",
        "每日自动扣分上限在哪里改",
        "这个系统的底层数据库是PostgreSQL吗",
        "你们的开源协议是什么",
        "帮我看下系统健康检查状态",
        "今天自动更新卡住了怎么手动升级",
        "怎么看帮助文档",
        "导入模板Excel在哪里下载",
        "导入成本表提示缺SKU编码",
        "库存快照表头要求是什么",
        "怎么批量导入客户档案",
        "应收账款期初余额怎么录",
        "费用表导入后为什么没显示",
        "怎么设置目标毛利率考核表",
        "角色视角切换按钮不见了",
        "帮我看看电脑环境自检怎么跑",
    ]
    cases.extend(
        ("software_support", q, "help" if "ERP" in q else "overview", None, "")
        for q in support_queries
    )

    # 2) 短追问（60 条，<=8字含追问词且在 10 分钟内，绝不自动扣分）
    short_followups = [
        "还有呢",
        "还有吗",
        "还有啥",
        "还有别的吗",
        "具体呢",
        "具体说说",
        "详细点",
        "详细说说",
        "展开说说",
        "展开讲讲",
        "继续",
        "继续说",
        "接着说",
        "然后呢",
        "接下来呢",
        "哪几家",
        "哪几个",
        "哪些店",
        "哪些品",
        "哪个区",
        "谁负责",
        "谁的店",
        "分别是谁",
        "名单呢",
        "明细呢",
        "列出来",
        "看下明细",
        "看前五个",
        "前十呢",
        "倒数呢",
        "上个月呢",
        "上周呢",
        "昨天呢",
        "今年呢",
        "同比呢",
        "环比呢",
        "北区呢",
        "南区呢",
        "大超呢",
        "二批呢",
        "饮料呢",
        "粮油呢",
        "调料呢",
        "酒水呢",
        "休闲呢",
        "退货呢",
        "库存呢",
        "欠款呢",
        "回款呢",
        "铺货呢",
        "动销呢",
        "毛利呢",
        "原单呢",
        "单号呢",
        "多少天",
        "多少钱",
        "多少箱",
        "多少家",
        "占比呢",
        "具体数字",
    ]
    for idx, q in enumerate(short_followups):
        cases.append(("short_followup", q, "overview", float(30 + idx * 5), "overview"))

    # 3) 方言/语音错字纯查数与孤立词（60 条）
    dialect_free_queries = [
        "查一下毛里",
        "本月毛力多少",
        "临其货有多少箱",
        "林期商品清单",
        "应手账款总额",
        "返力金额多少",
        "反利核销多少",
        "库纯现在多少",
        "滞消品名单",
        "流实门店列表",
        "动消SKU数",
        "销亮前十名",
        "回宽金额多少",
        "赊账总额多少",
        "挂账客户名单",
        "欠账超60天的店",
        "压款最多的五个客户",
        "压货明细发我",
        "压仓SKU排行",
        "积压库存数量",
        "掉单门店名单",
        "停购老店列表",
        "不拿货的店有几家",
        "不进货客户清单",
        "不订货门店统计",
        "本月拿货金额",
        "上周进货多少箱",
        "昨日订货单数",
        "待确认要货总额",
        "回扣明细",
        "返点汇总表",
        "搭赠数量统计",
        "买赠出库件数",
        "夫妻店有多少家",
        "夫妻老婆店销售额",
        "小卖部开单数",
        "烟酒店铺货率",
        "小店活跃数量",
        "网点覆盖总数",
        "跑业务的排名",
        "销售员业绩表",
        "开单人订单数",
        "货盘SKU总数",
        "品项动销个数",
        "铺市率多少",
        "挣多少钱这个月",
        "快过保的批次",
        "保质期剩30天的货",
        "快到期库存件数",
        "临效期商品清单",
        "零食店供货额",
        "量贩渠道销量",
        "折扣店出货量",
        "毛里",
        "库纯",
        "掉单",
        "赊账",
        "压货",
        "夫妻店",
        "跑业务的",
    ]
    cases.extend(("dialect_typo_free", q, "overview", None, "") for q in dialect_free_queries)

    # 4) 纯查数 / 名单 / 闲聊 / 测试 / 礼貌空句 / 明确不要分析（420 条）
    chitchat_and_polite_empty = [
        "测试",
        "测试一下",
        "测一下",
        "测测",
        "发个测试",
        "试一下",
        "试试",
        "试试看",
        "test",
        "TEST",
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
        "你好呀",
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
        "非常感谢",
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
        "请问",
        "你好，请问一下",
        "麻烦帮我，谢谢",
        "啄客AI，你好呀",
        "参谋鸟谢谢你",
        "小助手辛苦了",
        "请教一下哈",
        "麻烦您啦",
        "   ",
        "。。。",
        "！！！",
        "~~~",
    ]
    cases.extend(("chitchat_empty", q, "overview", None, "") for q in chitchat_and_polite_empty)

    # 纯查数矩阵：16 个指标 × 15 种纯查数/名单/汇总问法 = 240 条
    fact_metrics = [
        "销售额",
        "净销售",
        "退货额",
        "退货率",
        "订单数",
        "客单价",
        "开单门店数",
        "铺货率",
        "动销SKU数",
        "库存金额",
        "库存件数",
        "应收余额",
        "逾期欠款",
        "回款总额",
        "新开门店数",
        "活跃客户数",
    ]
    fact_templates = [
        "本月{m}是多少",
        "查一下上个月的{m}",
        "帮我看下最近30天{m}",
        "近7天{m}汇总",
        "今年累计{m}统计",
        "各片区{m}明细表",
        "按业务员统计{m}排名",
        "列出前十名的{m}",
        "导出一下{m}数据",
        "只要{m}数字",
        "看一下{m}报表",
        "报一下昨天{m}",
        "对比上期{m}数值",
        "市区北区{m}多少",
        "大超渠道{m}数据",
    ]
    cases.extend(
        ("pure_fact_lookup", tpl.format(m=m), "overview", None, "")
        for m in fact_metrics
        for tpl in fact_templates
    )

    # 整句明确拒绝云端/拒绝分析 + 客户/人名/名单纯查 + 未识别/日常口语（90 条）
    extra_free = [
        "不用分析，直接给我本月销售额和退货率",
        "别分析，只看数：最近停购门店名单",
        "不要诊断，只要数字，查下库存周转天数",
        "别扣分，只查一下大客户应收余额",
        "不要花积分，本机直查就行，看看北区销量",
        "别走云端，只要明细，把快过期的货列出来",
        "不要建议，把前20名畅销品名单发我",
        "不用展开，只查一下退货最多的5个SKU",
        "不要废话，直接报毛利总额",
        "仅查本地，看看业务员陈铖这个月开了多少单",
        "只要名单：超过30天未下单的门店",
        "只要结果：本月净销售额和订单笔数",
        "别给建议，列出欠款超过5万的客户",
        "不要用云端，看一下今天待处理预警有几条",
        "不扣积分，查一下金龙鱼5L调和油库存还剩多少",
        "查一下张三负责的所有门店",
        "李四这个月回款多少",
        "王五名下有多少家活跃店",
        "赵六昨天拜访了几家店",
        "陈铖片区本月销售明细",
        "市区南区彭经理的业绩汇总",
        "查一下永辉超市的应收账款",
        "大润发本月拿了多少货",
        "物美超市最近一次下单是什么时候",
        "华联超市退货记录明细",
        "红旗连锁本月对账单",
        "好邻居便利店欠款金额",
        "家家悦本月进货箱数",
        "步步高门店动销品项清单",
        "美宜佳本月采购总额",
        "可口可乐330ml本月卖了多少箱",
        "农夫山泉550ml当前库存数量",
        "康师傅红烧牛肉面退货件数",
        "蒙牛纯牛奶效期批次明细",
        "伊利安慕希本月出库汇总",
        "海天味极鲜销量前十门店",
        "金龙鱼食用油仓库库存表",
        "鲁花花生油本月开单客户数",
        "青岛啤酒经典款上周销量",
        "雪花勇闯天涯退货明细",
        "今天天气怎么样",
        "帮我写一首关于夏天的诗",
        "明天星期几",
        "北京到上海高铁几个小时",
        "红烧肉怎么做才好吃",
        "今年春节是几月几号",
        "帮我翻译一下Good morning",
        "100加200等于多少",
        "推荐一部好看的电影",
        "随便聊聊",
        "查下总览",
        "看下经营看板",
        "今天有什么预警",
        "预警列表发我",
        "未处理的高危预警有几项",
        "列出所有临期商品",
        "过期死货清单",
        "缺货SKU列表",
        "库存预警商品名单",
        "应收账龄分布表",
        "逾期30天以上客户名单",
        "逾期90天以上坏账清单",
        "最近四周每周销售额",
        "月度销售趋势表",
        "季度业绩汇总数据",
        "各品牌销售占比表",
        "各品类销售排行",
        "仓库分布库存数量",
        "总仓和分仓库存对照",
        "本月费用明细表",
        "配送费汇总金额",
        "陈列费支出统计",
        "促销费核销金额",
        "返利已核销和未核销余额",
        "毛利一和毛利二数值",
        "各品类毛利率对照表",
        "负毛利订单明细清单",
        "卖亏本的SKU名单",
        "待确认要货单明细",
        "昨日出库单号列表",
        "今日签收单汇总",
        "退货原单单号查询",
        "收款单核销明细",
        "采购入库单列表",
        "调拨单数量统计",
        "盘点盈亏数量表",
        "报损单明细清单",
        "赠品出库汇总表",
        "本月新增客户名单",
        "连续三月零动销SKU清单",
    ]
    cases.extend(("pure_fact_or_negation", q, "overview", None, "") for q in extra_free)

    return cases


def _build_frozen_high_value_recall_queries() -> list[tuple[str, str]]:
    """构造 >= 150 条冻结高价值经营咨询/深度诊断题库：(query, expected_min_level)。

    expected_min_level:
    - "any_paid": 应触发 auto_standard 或 confirm_expert（绝不能静默漏成 local_free）
    - "confirm_expert": 复杂归因/危机/策略决策，必须走 Step 6 confirm_expert
    """
    queries: list[tuple[str, str]] = []

    # A) 75 条复杂经营归因 / 危机 / 策略决策（应命中 confirm_expert）
    complex_queries = [
        "最近两个月销量持续下滑，到底是什么原因，怎么破局？",
        "老店为什么突然不拿货了，帮我深度诊断一下根因和挽回方案",
        "我们退货率飙升到17%了，为什么这么高，该怎么整改？",
        "毛利率连续三个月下降，到底是品项结构变了还是价格倒挂，怎么恢复？",
        "硬折扣零食店冲击太厉害了，传统夫妻店销量暴跌怎么应对？",
        "鸣鸣很忙和好想来在周边开店后我们饮料动销掉了一半，如何破局？",
        "应收账款越滚越大，是不是业务员赊销压货造成的虚假繁荣？",
        "客户欠款高导致业务员不敢供货，老店假流失怎么阻断？",
        "仓库里积压了一大批快过期的货，怎么清库止损最划算？",
        "高毛利新品铺货推不动，老品又卖不动，货盘结构该怎么重构？",
        "北区和南区业绩分化严重，为什么北区掉单这么多，怎么调整考核？",
        "大超渠道费用越来越高但净利越来越薄，要不要缩减陈列费投入？",
        "二批商最近频繁窜货砸价，价盘乱了该怎么管控？",
        "厂家返利政策变严了，压货任务完不成怎么办，如何跟品牌方谈判？",
        "旺季备货资金链紧张，应收回款慢，现金流危机怎么化解？",
        "业务员拜访率不低但开单转化率一直下滑，管理机制出了什么问题？",
        "为什么畅销品经常缺货，滞销品反而压了一堆库存，供应链怎么优化？",
        "老客户复购率持续走低，是竞品抢单还是我们配送服务跟不上？",
        "毛利倒挂的单子越来越多，怎么设定底线价和审批红线？",
        "配送成本占销售额比例太高了，排线和起送门槛该怎么优化？",
        "临期品损耗吃掉了一大半利润，从采购到动销全链路怎么治理？",
        "新开的门店首单后就不复购，到底哪个环节卡住了？",
        "怎么把只买低毛利大流通品的门店，成功扩品到高毛利新品？",
        "赊销客户回款周期越拉越长，怎么收紧账期又不把大客户吓跑？",
        "大客户压价太狠快没利润了，是继续保份额还是果断砍单？",
        "淡季动销极差，团队士气低落，怎么设计阶段性激励方案？",
        "区域内出现低价窜货冲击核心单品，怎么快速溯源和稳住价盘？",
        "多品牌代理精力分散，哪些亏钱品牌应该战略止损砍掉？",
        "即时零售和闪电仓分流了烟酒店生意，经销商该怎么切入新渠道？",
        "高库存高应收同时爆发，老板第一步应该先抓现金流还是先清库存？",
        "铺货率看着涨了但单店产出一直跌，为什么铺而不动？",
        "促销搭赠投了不少钱但拉不动复购，是不是费用被截留了？",
        "为什么同一款产品南区卖得很好北区滞销，怎么复制打法？",
        "年底冲量要不要靠压货冲返利，透支明年一季度划不划算？",
        "门店流失预警高达两百家，怎么分层排优先级做挽回战役？",
        "高危库存和负毛利订单同时出现，背后的经营漏洞在哪里？",
        "我们毛利结构太依赖单一酒水大单品，怎么降低经营风险？",
        "商超系统账期长扣点高，要不要把重心转向社区团购和餐饮？",
        "业务员只卖好卖的通货不推高毛利品，提成方案该怎么改？",
        "库存周转天数从25天拉长到50天，资金占压严重怎么破？",
        "为什么这个月净销售跌了这么多，结合门店和商品帮我深度归因",
        "退货集中在某几个业务员和门店，是不是存在虚假开单压货？",
        "如何判断一家停购老店是真倒闭还是被竞品截胡了？",
        "量贩零食渠道抢走休闲食品后，我们的商品组合该如何转型？",
        "返利核销长期挂账收不回来，怎么建立对账和催收闭环？",
        "毛利一看着还行但扣完配送和费用就亏钱，怎么扭亏为盈？",
        "核心大客户突然要求账期从30天延到60天，该怎么评估和应对？",
        "重点品牌销量连续三个月腰斩，是市场萎缩还是团队执行变形？",
        "仓库爆仓但热销品断货，采购补货逻辑到底哪里错了？",
        "为什么新开了很多夫妻店但整体销售额没涨起来？",
        "怎么搭建经销商自己的毛利保底线和异常折扣拦截机制？",
        "面对品牌方强行压库存，经销商怎么算清账避免资金链断裂？",
        "大客户占比过高存在依赖风险，怎么系统性培育腰部门店？",
        "为什么高毛利品项退货率反而最高，怎么解决卖出去又退回来的问题？",
        "临期折价促销会不会冲击正常价盘，怎么把控清货节奏？",
        "一线业务员频繁离职带走老客户，怎么把客户关系沉淀到公司？",
        "应收逾期集中在老客户身上，催收话术和停供止损线怎么定？",
        "如何把账本里的沉默客户重新激活，制定30天挽回行动方案？",
        "为什么这个季度的费用投入产出比ROI持续恶化，问题出在哪？",
        "多个片区同时出现客单价下滑，是消费降级还是组合铺货断档？",
        "硬折扣时代传统快消经销商的利润护城河该怎么重建？",
        "如何诊断我们是否存在以赊销换销量的虚假增长风险？",
        "老品生命周期见顶、新品动销太慢，下一季度经营战略怎么调整？",
        "同一条配送线路亏损严重，怎么重新划分片区和配送频次？",
        "怎么用数据识别业务员只维护熟客不开发新网点的躺平行为？",
        "商贸公司净利跌破盈亏平衡点，应该先砍费用、控退货还是调商品结构？",
        "为什么旺季销售额创新高但账上现金反而减少了，深度分析原因",
        "滞销库存越积越多，哪些该捆绑搭赠、哪些该立刻折价清仓？",
        "竞品打价格战疯狂补贴门店，我们不降价怎么守住陈列和份额？",
        "帮我全面诊断一下当前公司生意的三大致命隐患和破局顺序",
        "为什么大超退货和临期损耗双双抬头，怎么和卖场重谈条款？",
        "高毛利核心SKU铺货覆盖率太低，怎么设计业务员铺市攻坚战役？",
        "客户账龄恶化叠加毛利下滑，怎么制定下个月的现金流止血计划？",
        "我们公司目前最核心的增长瓶颈在哪里，给我一套落地方案",
        "结合库存、毛利和应收三张账，诊断我们现在最危险的经营风险",
    ]
    queries.extend((q, "confirm_expert") for q in complex_queries)

    # B) 85 条标准日常经营建议（应命中 auto_standard 或 confirm_expert，绝不漏为 local_free）
    standard_advisory_queries = [
        "今天先办哪几件事最要紧，给个处理顺序建议",
        "本周销售业绩怎么样，有什么需要注意的问题吗",
        "这批临期库存该怎么处理比较好",
        "最近退货偏高，给几条控制退货的实操建议",
        "欠款超期的客户应该先催哪几家，怎么安排回款节奏",
        "业务员拜访和开单效率怎么提升",
        "哪些重点老店需要这周优先回访，怎么沟通比较合适",
        "新品铺货应该优先挑哪类门店去推",
        "最近毛利率走势健康吗，有没有需要警惕的点",
        "大超渠道和夫妻店的出货节奏该怎么平衡",
        "畅销品备货量怎么把控才不容易断货",
        "滞销品项怎么搭配畅销品做组合促销",
        "本周应收回款进度怎么样，有哪些风险点要注意",
        "这周仓库库存周转表现如何，需要补货还是控采",
        "北区最近开单势头怎么样，给点督导建议",
        "南区门店活跃度有点偏低，怎么带动业务员提效",
        "客单价偏低的门店适合推荐哪些连带商品",
        "快过期的饮料和粮油分别适合怎么消化",
        "给一线业务员本周拜访老店提三条动作建议",
        "这个月费用花得值不值，哪里有压缩空间",
        "如何提高沉默门店的二次复购率",
        "哪些片区的铺货覆盖还有明显增长空间",
        "大客户最近订货频次变慢，应该怎么跟进维护",
        "怎么安排下周的重点客户巡店计划",
        "本周高危预警这么多，老板应该按什么顺序拍板",
        "毛利偏低的品类怎么通过调整搭赠来改善",
        "新开门店怎么做好首月动销跟进",
        "库存偏高的SKU要不要先暂停采购",
        "账期临近到期的客户提前几天提醒回款最合适",
        "周末促销备货应该重点关注哪几个核心单品",
        "最近动销变慢的烟酒店怎么激活",
        "怎么考核业务员的铺货质量比较合理",
        "配送退货里因为临期退回来的怎么提前拦截",
        "这个月返利政策怎么配合门店冲量效果更好",
        "中小夫妻店怎么提升单店月均拿货额",
        "当前库存结构健不健康，给个简明评估",
        "哪类商品最适合作为敲门砖去开发新网点",
        "回款压力大的片区该怎么把控发货额度",
        "如何提升畅销品在重点门店的货架排面和复购",
        "这周销售和毛利表现帮我点评一下",
        "哪些客户既有高欠款又有高退货，应该怎么管控",
        "最近新进的SKU动销反馈怎么样，值不值得继续推",
        "怎么减少月底集中退货对毛利的冲击",
        "旺季前怎么给重点客户做提前锁货沟通",
        "淡季如何维持终端门店的基本开单频次",
        "仓库临期品超过警戒线了，本周怎么快速去化",
        "怎么帮业绩垫底的业务员找抓手提升开单率",
        "大客户要额外返点支持，怎么评估划不划算",
        "现在铺货率25%，下一步往哪类网点扩充更有效",
        "如何优化高周转商品的安全库存天数",
        "这几个欠款大户应该采取什么催收策略",
        "最近几个礼拜生意走势稳不稳，给点经营提醒",
        "哪些滞销品应该尽快做清仓处理别再占仓库",
        "怎么提升老客户对高毛利品项的接受度",
        "本周门店掉单苗头明显，应该安排什么动作",
        "配送损耗和退换货率怎么一起降下来",
        "给财务和业务部门本周配合收款提几条建议",
        "当前赊销比例是不是偏高了，怎么稳妥收紧",
        "如何挑出最有潜力的腰部客户做重点扶持",
        "这批快到期的调料品适合走餐饮还是社区团购消化",
        "最近饮料品类卖得不错，怎么趁势拉动搭售",
        "怎么防止业务员为了凑单把临期货塞给小店又退回来",
        "本月业绩进度落后，剩下十天重点抓什么最见效",
        "如何评估一个片区的真实赚钱能力",
        "哪些商品虽然销量高但其实拖累了整体毛利，怎么调整",
        "终端网点维护不过来，怎么按ABC等级分配拜访频次",
        "库存资金占用太高，下个月采购预算怎么控制",
        "新业务员上手慢开不了单，怎么带教最有效",
        "最近退货率波动大，应该重点核查哪些环节",
        "大客户拿货额下滑了，老板亲自拜访应该聊什么重点",
        "如何利用搭赠和阶梯返利提高门店单次起订量",
        "这周的经营风险提醒里哪三件事最不能拖",
        "粮油品项毛利薄，怎么靠其他品类把综合毛利拉上来",
        "如何避免月底冲业绩时出现大量低价亏本单",
        "门店铺货后不动销，业务员回访时应该检查什么",
        "当前账款回收节奏健康吗，有没有坏账苗头",
        "怎么给不同渠道的客户设定合理的信用额度",
        "这个月销量和毛利匹配度怎么样，点评一下",
        "快消旺季备货怎么平衡缺货风险和压仓风险",
        "哪些核心单品可以作为引流品带动高毛利品销售",
        "怎么梳理一批有潜力扩品的活跃老店清单并落地拜访",
        "本周经营复盘应该重点盯哪几个异常指标",
        "针对高退货客户怎么设置发货前复核机制",
        "最近采购进货节奏要不要放缓一点，给个判断",
        "如何让业务员在催收欠款的同时稳住客户继续拿货",
    ]
    queries.extend((q, "any_paid") for q in standard_advisory_queries)

    return queries


def test_v170_frozen_600_zero_false_deduct_benchmark() -> None:
    """红线 3（冻结禁扣题库 >= 600 条）：必须严格 0 / 600 误扣（zero auto_standard）。"""
    cases = _build_frozen_zero_false_deduct_queries()
    cat_counts: dict[str, int] = {}
    for cat, *_ in cases:
        cat_counts[cat] = cat_counts.get(cat, 0) + 1

    assert len(cases) >= 600, f"禁扣题库条数不足 600：{len(cases)}"
    assert cat_counts["software_support"] >= 100
    assert cat_counts["short_followup"] >= 50
    assert cat_counts["dialect_typo_free"] >= 50
    assert (
        cat_counts["chitchat_empty"]
        + cat_counts["pure_fact_lookup"]
        + cat_counts["pure_fact_or_negation"]
    ) >= 400

    false_deducts: list[tuple[str, str, str, str]] = []
    for cat, q, intent, prev_age, prev_intent in cases:
        res = route_advisor_message(
            q,
            intent=intent,
            prev_intent=prev_intent,
            prev_turn_age_seconds=prev_age,
            cloud_sensitive_signal_waiver=True,
            explicit_channel="auto",
        )
        if res.decision != "local_free":
            false_deducts.append((cat, q, res.decision, res.reason))

    assert len(false_deducts) == 0, (
        f"冻结禁扣题库出现 {len(false_deducts)}/{len(cases)} 条误触发（红线要求严格 0 误扣）:\n"
        + "\n".join(f"  [{c}] {q!r} -> {d} ({r})" for c, q, d, r in false_deducts[:20])
    )


def test_v170_frozen_150_high_value_recall_benchmark() -> None:
    """红线 3（冻结高价值召回题库 >= 150 条）：漏提醒/漏触发 <= 10%。"""
    queries = _build_frozen_high_value_recall_queries()
    assert len(queries) >= 150, f"高价值题库不足 150 条：{len(queries)}"

    missed: list[tuple[str, str, str, str]] = []
    for q, expected in queries:
        res = route_advisor_message(
            q,
            intent="overview",
            cloud_sensitive_signal_waiver=True,
            explicit_channel="auto",
        )
        if expected == "confirm_expert":
            if res.decision != "confirm_expert":
                missed.append((q, expected, res.decision, res.reason))
        else:
            if res.decision not in ("auto_standard", "confirm_expert"):
                missed.append((q, expected, res.decision, res.reason))

    miss_rate = len(missed) / len(queries)
    assert miss_rate <= 0.10, (
        f"高价值召回漏判率 {miss_rate:.2%}（{len(missed)}/{len(queries)}）超过 10% 红线:\n"
        + "\n".join(f"  {q!r} exp={e} got={d} ({r})" for q, e, d, r in missed[:20])
    )


def test_v170_router_6_step_boundary_invariants() -> None:
    """验证 6 步流水线每一步的精确边界与安全不变量。"""
    # Step 1：礼貌前缀剥离后为空串 → 直接 L0 0 分
    r_empty = route_advisor_message("请问一下，谢谢", intent="overview")
    assert r_empty.decision == "local_free"
    assert r_empty.reason == "empty_after_clean"

    # Step 1：整句否定后无归因词 → 强制 local_free；但否定后紧跟明确归因词不强制纯查数
    r_neg = route_advisor_message("不用分析，给我看看老店停购名单", intent="overview")
    assert r_neg.decision == "local_free"
    assert r_neg.force_local_fact is True

    r_neg_causal = route_advisor_message(
        "别废话，直接说为什么老店停购率突然暴涨怎么解决", intent="overview"
    )
    assert r_neg_causal.decision == "confirm_expert"

    # Step 2：精确闲聊严禁子串匹配；带问号不进 Step 2
    r_test = route_advisor_message("测试", intent="overview")
    assert r_test.decision == "local_free"
    assert r_test.reason == "exact_chitchat_or_test"

    r_not_substr = route_advisor_message(
        "请帮我分析一下测试期间退货率偏高怎么改善", intent="overview"
    )
    assert r_not_substr.decision in ("auto_standard", "confirm_expert")

    # Step 3：10 分钟内短追问继承 prev_intent 且绝不自动扣分
    r_f_causal = route_advisor_message(
        "为什么",
        intent="overview",
        prev_intent="alerts",
        prev_turn_age_seconds=120.0,
        cloud_sensitive_signal_waiver=True,
    )
    assert r_f_causal.decision == "confirm_expert"
    assert r_f_causal.inherited_context is True

    # 超过 600s 不继承 → 孤立短问直返 local_free
    r_f_expired = route_advisor_message(
        "为什么",
        intent="overview",
        prev_intent="alerts",
        prev_turn_age_seconds=601.0,
        cloud_sensitive_signal_waiver=True,
    )
    assert r_f_expired.decision == "local_free"
    assert r_f_expired.inherited_context is False

    # Step 4：prev_intent == help 时的短追问仍然被软件售后 OR 规则硬拦截为 L0 0 分
    r_f_help = route_advisor_message(
        "为什么",
        intent="overview",
        prev_intent="help",
        prev_turn_age_seconds=30.0,
        cloud_sensitive_signal_waiver=True,
    )
    assert r_f_help.decision == "local_free"
    assert r_f_help.reason == "software_support_or_help"

    # Step 4：未开启敏感授权时 _LOCAL_ONLY_INTENTS 必返 local_free
    r_local_only = route_advisor_message(
        "最近毛利率为什么一直下降怎么破局",
        intent="margin_waterfall",
        cloud_sensitive_signal_waiver=False,
    )
    assert r_local_only.decision == "local_free"
    assert r_local_only.reason == "local_only_intent_no_waiver"

    # 开启敏感授权后走 Step 6 confirm_expert
    r_waived = route_advisor_message(
        "最近毛利率为什么一直下降怎么破局",
        intent="margin_waterfall",
        cloud_sensitive_signal_waiver=True,
    )
    assert r_waived.decision == "confirm_expert"


def test_v170_frontend_confirmation_bar_and_auto_default_in_node() -> None:
    """Node 沙盒验证 v1.7.0 默认智能省分、确认条三按钮、改价确认与 team_expert_busy 两选一。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过前端沙盒测试")

    script = r"""
    const fs = require('fs');
    const vm = require('vm');
    const advSrc = fs.readFileSync(process.env.ADV_JS, 'utf8');

    const nodes = [];
    const posted = [];
    function mk(tag) {
      const n = {
        tagName: String(tag || 'DIV').toUpperCase(),
        id: '',
        className: '',
        textContent: '',
        value: '',
        type: '',
        title: '',
        disabled: false,
        checked: false,
        style: {},
        children: [],
        attributes: {},
        listeners: {},
        classList: {
          _s: new Set(),
          add(c) { this._s.add(c); },
          remove(c) { this._s.delete(c); },
          toggle(c, f) { if (f) this._s.add(c); else this._s.delete(c); },
          contains(c) { return this._s.has(c); },
        },
        appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
        removeChild(c) { this.children = this.children.filter((x) => x !== c); },
        replaceChildren(...a) { this.children = []; a.forEach((x) => this.appendChild(x)); },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        getAttribute(k) { return this.attributes[k] || null; },
        addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
        click() { (this.listeners.click || []).forEach((fn) => fn({ target: this })); },
        focus() {},
      };
      nodes.push(n);
      return n;
    }

    let postStep = 0;
    const body = mk('body');
    const sandbox = {
      URLSearchParams,
      Promise,
      setTimeout: (fn) => { return 0; },
      clearTimeout() {},
      Date,
      Math,
      Number,
      String,
      Boolean,
      Array,
      Object,
      console,
      window: null,
      SMBAPI: {
        get: async (p) => {
          if (p === '/api/workbench/advisor/cloud/status') {
            return {
              activated: true,
              cloud_enabled: true,
              can_manage: true,
              byok_enabled: false,
              tariffs: { standard: 15, expert: 50 },
              billing_policy: {
                standard: 15,
                expert: 50,
                economy: 5,
                per_user_daily_auto_standard_cap: 60,
                config_version: 3,
              },
              wallet: { balance_credits: 1880, tariff: { standard: 15, expert: 50 } },
            };
          }
          return {};
        },
        post: async (p, payload) => {
          posted.push({ path: p, payload });
          postStep += 1;
          if (postStep === 1) {
            return {
              intent: 'overview',
              intent_label: '经营总览',
              engine_mode: 'deterministic',
              role: 'boss',
              role_label: '老板全局',
              reply: '先给您本机精确账本数字。',
              metrics: [],
              bullets: [],
              cloud_cta: {
                kind: 'confirm_cloud_diagnosis',
                message:
                  '检测到复杂经营归因，是否请新经销专家深度诊断？' +
                  '（最多 50 分；未命中专家卡自动按 15 分计）',
                confirm_message_id: 'msg_test_1',
                expected_config_version: 3,
                tariffs: { standard: 15, expert: 50, economy: 5 },
                expert_confirm_token: 'tok_exp_signed',
                standard_confirm_token: 'tok_std_signed',
                original_message: '老店为什么不拿货了怎么破局',
                original_intent: '',
                original_prev_intent: '',
              },
            };
          }
          if (postStep === 2) {
            return {
              intent: 'overview',
              intent_label: '经营总览',
              engine_mode: 'deterministic',
              role: 'boss',
              role_label: '老板全局',
              reply: '同事正在用专家深度。',
              metrics: [],
              bullets: [],
              cloud_cta: {
                kind: 'team_expert_busy',
                message: '公司当前已有同事在使用专家深度诊断',
                confirm_message_id: 'msg_test_2',
                expected_config_version: 3,
                tariffs: { standard: 15, expert: 50, economy: 5 },
                expert_confirm_token: '',
                standard_confirm_token: 'tok_std_busy',
                original_message: '老店为什么不拿货了怎么破局',
              },
            };
          }
          return {
            intent: 'overview',
            intent_label: '经营总览',
            engine_mode: 'cloud_expert_pending',
            cloud_actual_tier: 'standard',
            cloud_job_token: 'jt_123',
            cloud_poll_after_ms: 1500,
            reply: '日常参谋启动中',
          };
        },
      },
      document: {
        readyState: 'complete',
        documentElement: { getAttribute: () => 'light' },
        body,
        createElement: mk,
        getElementById: (id) => nodes.find((n) => n.id === id) || null,
        querySelectorAll: () => [],
        addEventListener() {},
      },
    };
    sandbox.window = sandbox;
    vm.runInNewContext(advSrc, sandbox);
    sandbox.SMBAIAdvisor.init({ getRole: () => 'boss', isDemo: () => false });
    sandbox.SMBAIAdvisor.open();

    (async () => {
      await Promise.resolve();
      await Promise.resolve();
      // 1) 默认模式必须是 auto（智能省分）
      await sandbox.SMBAIAdvisor.ask('老店为什么不拿货了怎么破局', '');
      if (posted.length !== 1 || posted[0].payload.advisor_channel !== 'auto') {
        throw new Error('默认通道应为 auto，实际: ' + JSON.stringify(posted));
      }
      // 2) 确认条必须渲染 3 个按钮
      const expBtn = nodes.find((n) => n.attributes['data-confirm-tier'] === 'expert');
      const stdBtn = nodes.find((n) => n.attributes['data-confirm-tier'] === 'standard');
      const freeBtn = nodes.find((n) => n.attributes['data-confirm-tier'] === 'local');
      if (!expBtn || !stdBtn || !freeBtn) {
        throw new Error('确认条缺少预期按钮');
      }
      if (expBtn.textContent !== '请专家团会诊' || stdBtn.textContent !== '请资深专家分析') {
        throw new Error('确认条档位文案异常: ' + expBtn.textContent + ' / ' + stdBtn.textContent);
      }
      const hasBtnScore = [expBtn, stdBtn, freeBtn].some((b) => /\d+分/.test(b.textContent));
      if (hasBtnScore) {
        throw new Error('确认条按钮不应暴露具体积分数字');
      }
      // 3) 点击专家确认必须发送 trigger_source=user_confirmed + confirm_token + chosen_tier=expert
      expBtn.click();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
      if (posted.length !== 2) throw new Error('点击确认未发起请求');
      const p2 = posted[1].payload;
      if (
        p2.trigger_source !== 'user_confirmed' ||
        p2.confirm_token !== 'tok_exp_signed' ||
        p2.chosen_tier !== 'expert' ||
        p2.expected_config_version !== 3
      ) {
        throw new Error('确认请求载荷不匹配: ' + JSON.stringify(p2));
      }
      // 4) 第二次返回 team_expert_busy：应只有日常参谋与 0 分按钮，绝不渲染专家按钮
      const busyStdBtns = nodes.filter((n) => n.attributes['data-confirm-tier'] === 'standard');
      const busyExpBtns = nodes.filter((n) => n.attributes['data-confirm-tier'] === 'expert');
      if (busyExpBtns.length !== 1 || busyStdBtns.length !== 2) {
        throw new Error(
          'team_expert_busy 应仅新增日常与0分按钮，实际 exp=' +
            busyExpBtns.length +
            ' std=' +
            busyStdBtns.length,
        );
      }
      // 5) 点击第二个日常按钮后返回 pending 态且徽标显示 日常参谋（≤15分）研判中…
      busyStdBtns[1].click();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
      if (
        posted.length !== 3 ||
        posted[2].payload.confirm_token !== 'tok_std_busy' ||
        posted[2].payload.chosen_tier !== 'standard'
      ) {
        throw new Error('team_expert_busy 转日常载荷错误: ' + JSON.stringify(posted[2]));
      }
      const hasStdPending = nodes.some(
        (n) => n.textContent && n.textContent.includes('资深专家研判中'),
      );
      if (!hasStdPending) throw new Error('资深专家 pending 态未显示「资深专家研判中」');
      if (nodes.some((n) => n.textContent && n.textContent.includes('≤15分'))) {
        throw new Error('pending 态不应暴露具体积分数字');
      }
      console.log('V170_FRONTEND_CONFIRM_OK');
    })().catch((e) => { console.error(e); process.exit(1); });
    """
    res = subprocess.run(
        [node, "-e", script],
        env={
            **os.environ,
            "PATH": str(Path(node).parent),
            "ADV_JS": str(_STATIC_COCKPIT / "ai_advisor.js"),
        },
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"v1.7.0 前端沙盒测试失败:\n{res.stdout}\n{res.stderr}"
    assert "V170_FRONTEND_CONFIRM_OK" in res.stdout


def test_v170_router_audit_edge_cases() -> None:
    """复审回归：500业务句不误判售后、名单怎么查0分、短追问保留'呢'、prev_intent防伪造。"""
    # 1) 含 500 的业务增长句绝不被软件报错码规则拦截为售后
    r_500 = route_advisor_message(
        message="销量500箱怎么提升，给几个渠道抓手",
        intent="overview",
        explicit_channel="auto",
    )
    assert r_500.reason != "software_support_local_free"
    assert r_500.decision in {"confirm_expert", "auto_standard"}

    # 2) 纯查数/名单怎么查严禁自动扣分
    r_list = route_advisor_message(
        message="前十大客户名单怎么查",
        intent="overview",
        explicit_channel="auto",
    )
    assert r_list.decision == "local_free"

    # 3) 短追问「还有呢」在 5 分钟内必须保留“呢”并命中短追问承接（0 扣分）
    r_more = route_advisor_message(
        message="还有呢",
        intent="overview",
        prev_intent="overview",
        prev_turn_age_seconds=12.0,
        explicit_channel="auto",
    )
    assert r_more.decision == "local_free"
    assert r_more.inherited_context is True

    # 4) 伪造 prev_intent 绝不能绕过本地敏感意图保护
    r_spoof_1 = route_advisor_message(
        message="怎么接ERP系统",
        intent="connector_help",
        prev_intent="overview",
        prev_turn_age_seconds=10.0,
        explicit_channel="auto",
    )
    assert r_spoof_1.decision == "local_free"
    r_spoof_2 = route_advisor_message(
        message="给个建议",
        intent="overview",
        prev_intent="connector_help",
        prev_turn_age_seconds=10.0,
        explicit_channel="auto",
    )
    assert r_spoof_2.decision == "local_free"
