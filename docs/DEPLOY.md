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
