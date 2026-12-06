# 部署指南 —— 代码 / 数据 / 工程 三层分离

本项目的设计前提是：**一份代码，多人多机部署，各自接自己的工程项目**。
因此仓库里只有代码，**不含任何业务数据**；数据位置由部署方自行指定。

---

## 一、设计原则

| 层次 | 内容 | 是否入库 | 由谁决定 |
|------|------|----------|----------|
| 代码根 | `src/`、`scripts/`、`config/default.yaml` 等 | ✅ 入库 | 仓库本身，`__file__` 推导 |
| 数据根 | 主数据库、原件副本、解析结果、向量库、日志 | ❌ 不入库 | `CADKB_DATA_ROOT` 或 `config/local.yaml` |
| 工程根 | 某一项目的现场资料、实体图、台账 | ❌ 不入库 | `projects.json` 或 `CADKB_PROJECT_DIR` |

关键点：**代码中不存在任何绝对路径**。所有路径统一从 `src/core/paths.py` 获取。

---

## 二、五分钟部署

### 1. 取得代码

```bash
git clone https://github.com/hufanrong/cad-knowledge-base.git
cd cad-knowledge-base
```

### 2. 安装依赖

```bash
python -m venv venv
# Windows
venv\Scripts\activate
# Linux / macOS
source venv/bin/activate

pip install -r requirements.txt
```

要求 Python ≥ 3.10（推荐 3.11 / 3.13）。

### 3. 一键初始化

```bash
# 全部用默认（数据落在 <仓库>/data/knowledge_base）
python scripts/deploy_init.py
```

若要把数据放到大盘 / NAS / 移动硬盘，并接入自己的工程：

```bash
# Windows
python scripts/deploy_init.py --data-root D:/CadData --project-dir D:/MyProject --project-id myproj --project-name 我的项目

# Linux
python scripts/deploy_init.py --data-root /mnt/data/cadkb --project-dir /home/me/projects/myproj --project-id myproj
```

脚本会依次完成：环境自检 → 写本机配置 → 建数据目录骨架 → 生成工程注册表 → 初始化空库 → 探测可选工具。

### 4. 启动

```bash
python start_local.py          # Windows，自动释放 8000/8100 端口并打开浏览器
```

或手动启动 API：

```bash
uvicorn src.api.app:app --host 0.0.0.0 --port 8100
```

### 5. 导入自己的图纸

```bash
python -m src.cli.main import <你的目录或文件> -r
python -m src.cli.main status                 # 确认入库数量
python -m src.cli.main rebuild-index --embeddings   # 建向量索引（语义检索必需）
```

---

## 三、配置优先级

同一配置项按以下顺序取第一个有值的来源：

```
环境变量  >  config/local.yaml  >  config/default.yaml  >  代码内置默认
```

- `config/default.yaml`：**随代码入库**，只放相对路径与通用默认值。不要在里面写本机绝对路径。
- `config/local.yaml`：**不入库**（已 gitignore），放本机差异：绝对路径、LLM 密钥、私有目录。
- 环境变量：适合容器、CI、临时覆盖。

路径字段支持的写法：

| 写法 | 含义 |
|------|------|
| `data/knowledge_base` | 相对**代码仓库根** |
| `D:/CadData` 或 `/mnt/data` | 绝对路径，照用 |
| `~/cadkb` | 用户主目录展开 |
| `${CADKB_DATA_ROOT:-data/kb}` | 取环境变量，缺省用冒号后默认值 |

### 常用环境变量

| 变量 | 作用 |
|------|------|
| `CADKB_DATA_ROOT` | 数据根，一处设定全局生效 |
| `CADKB_DB_PATH` | 单独指定主库文件 |
| `CADKB_PROJECT_DIR` | 默认工程根（兼容旧变量 `SITE_PROJECT_DIR`） |
| `CADKB_PROJECTS_REGISTRY` | 工程注册表 `projects.json` 位置 |
| `CADKB_ODA_PATH` | ODAFileConverter.exe 路径 |
| `CADKB_TESSDATA` | Tesseract 语言包目录 |
| `CADKB_LLM_BASE_URL` / `_API_KEY` / `_MODEL` | AI 问答所用模型 |
| `CADKB_LLM_TIMEOUT` | LLM 请求超时秒数（默认 60） |
| `CADKB_SITE_CHAT_DB` | 群聊档案库位置 |

---

## 四、接入自己的工程项目

`projects.json` 描述「本部署有哪些工程、各自根目录在哪」。模板见 `projects.example.json`。

```json
{
  "default": "myproj",
  "projects": [
    {
      "id": "myproj",
      "name": "我的项目",
      "aliases": ["我的", "myproj"],
      "root": "Projects/myproj",
      "record_dir": "06_现场记录",
      "site_dir": "05_现场资料",
      "entity_dir": "02_数据库/entity_graph"
    }
  ]
}
```

- `root` 可为相对路径（相对代码根）或绝对路径。
- `default` 决定未指定 `?project=` 时使用哪个工程。
- 工程根下的目录约定：`02_数据库`（实体图、群聊档案）、`04_输出`、`05_现场资料`、`06_现场记录`。

API 支持按工程切换：`GET /api/entities/workshops?project=myproj`。

---

## 四之二、竣工制作模板体系（templates/）

仓库自带 21 套竣工表模板与生成器，clone 后即可跑通「设备重量确认单 → 九类竣工表」的生成流程。

### 目录构成

| 路径 | 内容 | 说明 |
|------|------|------|
| `templates/jg_master/` | 9 套主模板 | 生成器直接读写的样式骨架，单文件含多张表 |
| `templates/jg_completion/` | 12 套竣工表 | 变量形式 `{{project_name}}`，供模板库渲染 |
| `templates/shared/` | 分部分项清单、试运转句式库、标准说明 | 纯配置，无项目数据 |
| `src/jg/gen_jg_docs.py` | 九类表生成器 | 按确认单设备清单填表 |
| `src/jg/jg_bridge.py` | 平台桥接层 | 配置驱动 + 自动发现车间 + 生成/下载 |
| `config/jg/config.example.json` | 配置模板 | 复制为 `config/jg/config.json` 后修改 |

### 模板已脱敏

仓内模板不含任何具体工程数据。项目名、业主、监理、承包商、人名、位号、图号、供货厂家
已全部替换为 `XX项目` / `XX安装单位` / `XX设备制造厂` 等占位符或 `{{变量}}`。
**成品中的真实信息来自你的配置，不来自模板。**

### 接上自己的项目

```bash
cp config/jg/config.example.json config/jg/config.json
```

1. 改 `presets.root`：指向你的竣工资料目录（按车间分子目录，每个车间含 `*重量确认单*.xlsx`）
2. 改 `overrides`：各车间的 `shop`（车间名）、`gapn`（图号）、`pos`（设备位号规则：`[设备名关键字, 规格关键字, 位号]`）
3. 改 `meta`：项目名、安装单位、监理、项目经理等

```python
from src.jg import jg_bridge as B

B.status()                                     # 模板与配置自检
B.workshops("concentration")                   # 自动发现车间（扫描确认单）
B.preview("concentration", "你的车间键")          # 只读预览设备清单（键取自 workshops 返回值）
B.generate("concentration", "你的车间键",
           out_override="D:/out/试运行")         # 生成九类表
```

### 换成自己的模板

模板为可替换资产，不必迁就仓内样式：

1. 把公司/甲方规定的表格另存为 docx 放入 `templates/jg_master/`，
   **文件名与 `config.json` 的 `table_types[].file` 一致**即可被复用
2. 保留表格中的**标签列文字**（「设备名称」「施工图号」「生产厂家」「规格型号」
   「单位(子单位)工程名称」「设备位号」等），生成器按标签定位填值；值列内容会被覆盖
3. 模板可放仓库之外：设 `CADKB_JG_TPL_DIR` 指向你的模板目录

> 模板中若出现「XX车间」占位，生成时替换为配置的车间名。
> 若使用自有模板且占位写法不同，用 `CADKB_JG_SHOP_PLACEHOLDERS` 指定（逗号分隔）。

### 字段覆盖范围

- 生成器自动填：设备名称、位号、图号、厂家、规格型号、单位/分部工程、检查项目与规范条款
- 由 `meta` 填：项目名、安装单位、监理、项目经理、技术负责人、质量负责人
- **签字、日期、实测偏差一律留空；统计数字按实际行数计算，不写死、不代填**

---

## 五、典型部署形态

**单机自用**：全部默认，数据在仓库内 `data/`。最省事，但 `git clean` 前务必确认数据已备份。

**数据与代码分离（推荐）**：代码在 SSD，数据在机械盘/NAS。设 `CADKB_DATA_ROOT` 即可，代码仓库保持干净，随时可 `git pull`。

**多人共用一台服务器**：每人一个数据根 + 一个注册表，用不同端口启动；或各自 clone 到不同目录。

**容器**：见 `docker-compose.yml`。需挂载数据卷并注入 `CADKB_DATA_ROOT`。

---

## 六、迁移与换机的坑

1. **向量库不能直接拷贝**。HNSW 索引文件与 chromadb 版本强绑定，版本不符会在加载时按损坏的文件头算出天量 `max_elements`，导致内存分配失败、进程被 abort。换机器后请在新环境重建：

   ```bash
   python -m src.cli.main rebuild-index --embeddings
   ```

   业务数据（`cadkb.db`）可以直接拷贝，体积大，注意 SQLite 需在无写入时复制。

2. **主数据库文件必须在服务停止时复制**。运行中复制可能得到不一致的快照。

3. **`config/local.yaml` 与 `projects.json` 不会随 clone 带来**，换机后需重新生成（`deploy_init.py`）。

4. **FTS 中文检索能力有限**。当前分词器为 `unicode61`，中文只能整词命中；语义检索依赖向量通道，因此 `rebuild-index --embeddings` 不可省略。

---

## 七、可选组件

| 组件 | 作用 | 缺失后果 |
|------|------|----------|
| ODA File Converter | DWG → DXF | 只能解析 DXF，DWG 无法导入 |
| Tesseract + chi_sim | 扫描件 OCR | 装箱单等扫描 PDF 的文字通道不可用 |
| LLM（任意 OpenAI 兼容端点） | AI 问答自然语言生成 | 进入「证据模式」：只返回检索结果，不生成回答 |

ODA 会自动探测常见安装路径，装在别处时设 `CADKB_ODA_PATH`。

---

## 八、排查

| 现象 | 原因与处理 |
|------|------------|
| 启动报找不到数据库 | 数据根未初始化，重跑 `python scripts/deploy_init.py` |
| 查不到数据 / 数量为 0 | 确认 `python -m src.cli.main status` 中的库路径是否是你期望的那个 |
| 语义检索无结果但全文有 | 向量索引未建，执行 `rebuild-index --embeddings` |
| AI 问答只给证据不说话 | 未配置 LLM 密钥，检查 `CADKB_LLM_API_KEY` |
| 工程相关接口 500 | 工程根下缺少 `02_数据库/entity_graph`，检查 `projects.json` 的 `root` |
| 端口冲突 | 8100 为 API，8000 为现场记录门户；`start_local.py` 会自动释放 |
