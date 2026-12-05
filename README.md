# 海洋牧场监测管理平台

养殖企业登记养殖区、记录水质检测与投喂数据，追踪鱼苗投放到收获的全周期。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/views/WeighingView.vue        饲料采购过磅导入/凭据/供应商付款页
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装（backend-service.ts、weighing.ts）
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/weighing.py  过磅导入/计价/银行核实/退款抵扣接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/weighing.py        过磅计价领域服务（度量归一/更正/付款/差额）
│   ├── app/services/weighing_demo.py   W6 标准场景编排
│   ├── app/services/base.py     共享服务骨架
│   ├── app/store.py          sqlite JSON 文档仓库与示例数据
│   ├── scripts/w6_scenario.py   W6 全链路 HTTP 验证脚本
│   └── tests/test_weighing.py  过磅链路业务不变量测试
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 养殖区登记 | `aquafarm` | 养殖区 | 海域编号、养殖品种、投放密度 |
| 水质检测 | `water_test` | 水质记录 | 监测点位、pH值、溶解氧 |
| 投喂记录 | `feed_log` | 投喂批次 | 饲料类型、投喂量、投喂时间 |
| 鱼苗投放 | `fry_batch` | 鱼苗批次 | 鱼苗品种、投放数量、来源苗场 |
| 收获批次 | `harvest` | 收获批次 | 收获日期、养殖区、出塘规格 |
| 设备维护 | `equip_maint` | 养殖设备 | 设备名称、安装位置、型号 |
| 疫病防治 | `disease_ctrl` | 防治记录 | 养殖区、病症描述、用药名称 |
| 环境观测 | `env_observe` | 环境数据 | 观测日期、气温、海风等级 |
| 人员排班 | `schedule` | 值班记录 | 值班日期、值班人员、负责区域 |
| 销售合同 | `sale_contract` | 销售合同 | 合同编号、收购商、品种 |
| 船只调度 | `ship_schedule` | 作业船只 | 船名、船号、作业类型 |
| 环境评估 | `env_assess` | 评估报告 | 评估日期、评估区域、评估指标 |
| 溯源链 | `trace_link` | 溯源码 | 产品批次、溯源码、养殖区 |
| 巡塘记录 | `patrol` | 巡塘日志 | 巡塘日期、巡塘区域、异常现象 |
| 饲料采购 | `feed_purchase` | 采购记录 | 采购日期、供应商、饲料类型 |
| 质量检测 | `quality` | 质检报告 | 检测日期、检测批次、检测项目 |
| 证照管理 | `certificate` | 资质证照 | 证照名称、发证机关、有效期 |
| 亲本管理 | `parent_fish` | 亲本档案 | 亲本编号、品种、来源 |
| 成本核算 | `cost_calc` | 成本科目 | 科目名称、费用类型、金额 |
| 合规检查 | `audit_check` | 检查记录 | 检查日期、检查部门、检查内容 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 饲料采购：过磅清单导入与过磅计价

饲料采购模块新增「过磅清单入口」：`/feed_purchase` 页面顶部横幅与按钮、左侧导航「过磅计价·付款」，
或直接访问 `/feed_purchase/weighing`（`frontend/src/views/WeighingView.vue`）。

### 业务规则（与验收叙述一一对应）

- 导入供应商交接文件（JSON `rows`、JSON `content` 的 CSV 文本、`multipart` 文件上传或原始 CSV 均可），
  逐行解析实际度量并统一换算 kg：`0.8t=800kg`、`350kg=350kg`，同车两行合计 **1150kg**；
  缺单位/不可解析的行逐行返回 `rejected`，不生成凭据、不参与计价。
- 每个磅单行身份为 `(供应商, 磅单号, 行号)`，生成过磅入账凭据（`VCH-W6-2-v1`）与应付单（`AP-W6-2`），
  计价结论同时写入 `cost_calc` 成本核算台账（带凭据号/磅单号/行号）与 `feed_purchase` 镜像记录。
- 同一磅单行重复上传返回 `duplicate`，**不新增应付、不重复写台账**。
- 同身份不同重量按**更正**处理：新版本凭据（`VCH-W6-2-v2`）`correction_of` 指向原版本，
  350kg→300kg 记录 `-50kg / -100 元`，成本台账登记 `-100` 更正分录，凭据可由成本核算复核。
- 已被银行确认扣款的应付金额**锁定不改写**：更正只生成差额事项（`CR-W6-2`，100 元）；
  付款尚在途时更正只生成「待银行核实」差额，**凭更正不能记为退款事实**。
- 付款中断后恢复必须先凭**原付款号**调用银行核实（`verify-bank`），再 `resume` 按核实结果结转；
  银行侧事实通过 `POST /api/feed_purchase/weighing/bank/events` 登记（真实环境对应银行回单/回调）。
- 100 元溢付两条闭环：① 凭原付款号**原路退款**（退款单 + 银行核实到账）；
  ② 核实后发起抵扣协议，**供应商与财务双方确认**后抵扣**同一供应商**下一张未结清应付；
  跨供应商抵扣在服务层直接拒绝。

### 主要接口（前缀 `/api/feed_purchase/weighing`）

| 方法与路径 | 作用 |
| --- | --- |
| `POST /import`（兼容 `/feed_purchase/import_weighing`、`/weighing/import`） | 导入交接文件，返回逐行磅单处理结果与合计重量 |
| `GET /state` / `GET /supplier-page?supplier=` | 全量工作台状态 / 某供应商付款页（应付、付款、差额、指引） |
| `GET /lines` / `/vouchers` / `/payables` / `/payments` / `/credits` | 磅单行版本、凭据链、应付、付款、差额事项 |
| `POST /payables/{no}/open` | 财务打开首批应付单 |
| `POST /payments` | 发起付款（可带原付款号；已有在途付款时拒绝重复发起） |
| `POST /payments/{no}/interrupt` | 标记付款中断 |
| `POST /payments/{no}/verify-bank` / `/resume` | 凭原付款号银行核实 / 核实后恢复入账 |
| `POST /bank/events` | 登记银行扣款/退款事实（模拟银行台账） |
| `POST /vouchers/{no}/review` | 成本核算凭凭据复核更正 |
| `POST /credits/{no}/verify` | 核实原凭据与差额，解锁退款/抵扣 |
| `POST /credits/{no}/refund` + `POST /refunds/{no}/verify-bank` | 原路退款与到账核实 |
| `POST /credits/{no}/offset` + `POST /offsets/{no}/confirm`（party=`supplier|finance`）/ `/cancel` | 同供应商抵扣协议与双方确认 |
| `POST /demo/w6` | 一键装载 W6 标准场景（含 1150kg、重复导入、700 元实扣、300kg 更正、100 元差额、W8/W9） |

### 验证

```bash
cd backend
.venv/bin/pip install -r requirements-dev.txt   # pytest、httpx（TestClient）
.venv/bin/python -m pytest tests/ -q            # 原 22 条 + 过磅链路 6 条
.venv/bin/python scripts/w6_scenario.py          # 走真实 HTTP 编排 W6 全链路并打印结果
```

W6 场景的标准时序与数字由 `app/services/weighing_demo.py` 与 `tests/test_weighing.py` 固化：
W6 两行 0.8t 与 350kg 合计 1150kg；W6#2 按 2 元/kg 首批应付 700 元；
银行凭 `PAY-W6-001` 实际扣 700 元后，第二份文件将该行更正为 300kg，差额 100 元；
该 100 元只能退款或抵扣同供应商 W8 应付，不能用于其他供应商 W9 应付。
