# fundigraph-keepalive

用 GitHub Actions 定时保活 FundiGraph 的**两个网页**和一个数据库实例（无需自己的服务器）：

- **站点一 `SITE_URL`**：FundiGraph Studio (RAG) — `https://fundigraph-rag.onrender.com/`，带登录/聊天/问答，需要检查可访问性 + 管理员登录。
- **站点二 `SITE_URL_EXTRA`**：原版 FundiGraph 知识图谱浏览站 — `https://fundigraph-github-io.onrender.com/`，无登录接口，仅做可访问性检查（唤醒休眠服务）。

| 时间（北京时间） | UTC cron | 执行内容 |
| --- | --- | --- |
| 每天 08:00 | `0 0 * * *` | ① 检查 Neo4j Aura 实例，**已暂停就自动 resume 并等到 running，已在运行则跳过**；② 访问两个 Render 站点确认可正常打开；③ **登录 Studio 管理员账号** |
| 每天 20:00 | `0 12 * * *` | ① 访问两个 Render 站点确认可正常打开（唤醒可能休眠的服务）；② **登录 Studio 管理员账号** |

> **管理员登录保活**：每次定时都会用管理员账号调用 `/api/auth/login` 并用 `/api/auth/me` 验证会话，
> 既能唤醒可能休眠的 Render 服务，也能产生登录事件、保持管理员会话活跃。账号密码只存在仓库 Secrets 中。

> GitHub Actions 的 `schedule` 使用 **UTC** 时间，北京时间 = UTC+8，所以 08:00 / 20:00 对应 `0 0 * * *` 和 `0 12 * * *`。

## 目录结构

```
.
├── .github/workflows/keepalive.yml   # 定时工作流（cron 定义在这里）
├── keepalive.py                      # 实际执行逻辑（仅用 Python 标准库）
└── README.md
```

## 配置步骤（只需做一次）

### 1. 获取 Neo4j Aura API 凭据

1. 登录 [Neo4j Aura 控制台](https://console.neo4j.io/)；
2. 在账户 / 组织设置中找到 **API credentials**（Aura API 密钥）页面，创建一个凭据；
3. 记下生成的 **Client ID** 和 **Client Secret**（Secret 只显示一次）。

### 2. 在 GitHub 仓库里添加 Secrets

仓库 → **Settings → Secrets and variables → Actions → New repository secret**：

| 名称 | 必填 | 说明 |
| --- | --- | --- |
| `AURA_CLIENT_ID` | 是 | Aura API Client ID |
| `AURA_CLIENT_SECRET` | 是 | Aura API Client Secret |
| `ADMIN_USERNAME` | 是 | 管理员账号用户名（Render 上 `FUNDIGRAPH_ADMIN_USERNAME` 的值） |
| `ADMIN_PASSWORD` | 是 | 管理员账号密码（Render 上 `FUNDIGRAPH_ADMIN_PASSWORD` 的值） |

### 3. 可选：仓库 Variables（不配置则使用脚本默认值）

在同一个页面切到 **Variables** 标签添加：

| 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `AURA_PROJECT_ID` | `10b1b43b-f017-4800-8f8a-a93d16c557a6` | Aura 项目 ID（即 console 链接里的 project id） |
| `AURA_INSTANCE_ID` | 空 | 指定实例 ID；留空表示检查该项目下的**所有**实例 |
| `SITE_URL` | `https://fundigraph-rag.onrender.com/` | 站点一：Studio (RAG) 地址，需要登录 |
| `SITE_EXPECT_TEXT` | `FundiGraph` | Studio 页面中应出现的文字（防止 200 空页/错误页）；设为 `-` 可关闭该检查 |
| `SITE_URL_EXTRA` | `https://fundigraph-github-io.onrender.com/` | 站点二：原版浏览站地址，仅检查可访问性；设为 `-` 可跳过 |
| `SITE_EXPECT_TEXT_EXTRA` | `FundiGraph` | 浏览站页面中应出现的文字；设为 `-` 可关闭该检查 |

## 工作逻辑

**Neo4j Aura（`keepalive.py aura`）**

1. 用 Client ID / Secret 向 `https://api.neo4j.io/oauth/token` 换取 Bearer Token；
2. `GET /v1/instances?tenantId=<项目ID>` 查询实例状态：
   - `running` → 直接跳过，不做任何操作；
   - `paused` / `suspended` 等非运行状态 → `POST /v1/instances/{id}/resume`；
   - `resuming` / `restoring` / `creating` → 直接进入等待；
3. 每 10 秒轮询一次，最多等 10 分钟，直到状态变为 `running`；超时或实例 `failed` 则任务失败。

**Render 站点（`keepalive.py site`）**

- 依次检查**两个站点**：Studio (`SITE_URL`) 和原版浏览站 (`SITE_URL_EXTRA`)；
- 带浏览器 UA 请求站点，要求 **HTTP 200 且页面包含 `FundiGraph`**；
- 失败（含 502/503/超时，Render 冷启动常见）自动重试，共 4 次、间隔 15 秒，每次超时 60 秒；
- 任一站点全部失败则任务失败，GitHub 会按你的通知设置发邮件提醒。

**管理员登录（`keepalive.py login`）**

- 用 CookieJar 向 `/api/auth/login` POST 管理员账号密码，再用 `/api/auth/me` 验证会话已建立；
- 网络错误/Render 冷启动导致失败时自动重试，共 3 次、间隔 15 秒；
- 账号密码从 Secrets 读取，不会写入日志或代码；
- `site-login` 是「站点检查 + 管理员登录」的组合任务（20:00 定时使用）。

## 手动触发 / 本地运行

- 手动触发：仓库 **Actions → FundiGraph Keepalive → Run workflow**，可选 `all` / `aura` / `site` / `login` / `site-login`。
- 本地运行（需要 Python 3.9+，无第三方依赖）：

```bash
# 只测站点（当前站点在线，应输出 OK）
python keepalive.py site

# 测 Aura（需先设置环境变量）
export AURA_CLIENT_ID=xxx AURA_CLIENT_SECRET=yyy
python keepalive.py aura

# 测管理员登录
export ADMIN_USERNAME=你的管理员账号 ADMIN_PASSWORD=你的管理员密码 SITE_URL=https://你的站点.onrender.com
python keepalive.py login
```

## 注意事项

- **定时精度**：GitHub Actions 的 cron 在高峰期可能延迟几分钟到几十分钟，这是平台行为，无法保证精确到分秒。
- **60 天不活跃自动停用**：公开仓库 60 天没有任何提交时，GitHub 会自动停用定时工作流；偶尔提交一次或手动 Run workflow 即可恢复。
- **Render 免费服务休眠**：免费 Web Service 闲置约 15 分钟后会休眠，本方案只在每天 08:00 和 20:00 唤醒并确认可访问；如果想全天在线，需要把 cron 改成更高频率（例如每 10 分钟，注意免费额度）或升级 Render 套餐。
- **Aura 计费/账户问题**：如果实例因欠费等原因处于 `suspended` 且 API 拒绝 resume，日志会输出 Aura 返回的错误信息，需要到 console.neo4j.io 手动处理。
- 工作流文件只在**默认分支**上生效；修改 cron 后记得提交到默认分支。
