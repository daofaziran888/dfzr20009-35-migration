# 非遗工坊传承平台

非遗传承人、大师和学员在工坊传承平台中管理谱系关系、技艺步骤与授徒考核，确保手工技艺按代际脉络完整传承。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/periods.py       展期解析、版本历史、借出记录与存量迁移
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 展览排期与作品借出

展期不再是自由文本，而是「可排期的起止日期版本」：

- 服务启动时把 `exhibition` 模块里存量的 `展期起止` 字符串就地迁移成结构化版本
  （`exhibition_periods` 表）。原文字逐字保留在 `展期起止原文`、`迁移前展期起止`
  等字段里，列表里的 `展期起止` 换成规范日期，部署后仍可逐条核对原值。
- 展期解析不出唯一起止（缺年份、缺结束日期、起止倒置、夹带说明文字等）时，
  只保留原文并标记 `展期核对状态=待修订` / `可排期=false`，不会默认成可签出的档期；
  由 `修订展期` 补上明确起止后新增一个版本再确认。
- 每次提交/修订都会留下一个展期版本，旧版本在接续版本确认后退出排期但永久保留。
  `GET /api/exhibition/{id}/history` 可回查已结束展览迁移前实际公开的日期、原文和
  原作品关联；`{id}` 支持原自增 id 或 `登记编号`（如 `EXHI-0001`）。
- 确认动作幂等：迟到回执、切换中断后用原编号继续确认都不会重复建版本。
  `POST /api/exhibition/by-code/{登记编号}/actions` 可以不带内部 id 直接继续确认。
- 窗口内借出改在作品收录模块登记：`登记借出` / `登记还件`。借出必须挂在一个
  已确认、仍可排期的展期版本上，交接前会再次核对版本是否仍有效；同一作品不得
  出现两笔覆盖相同日期的借出。`GET /api/artifact/{id}/loans` 列出可选展期版本和
  已有借出，`GET /api/artifact/{id}/history` 汇总借出与关联展览原文。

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
| 工坊名录 | `workshop` | 工坊 | 工坊名称、所属流派、创办年份 |
| 谱系脉络 | `lineage` | 谱系节点 | 师承关系、代际层数、入门年份 |
| 技艺步骤 | `technique` | 技艺条目 | 工序名称、使用工具、标准时长 |
| 授徒记录 | `apprentice` | 授徒档案 | 学员姓名、入门时间、所学技艺 |
| 作品收录 | `artifact` | 作品 | 作品名称、创作年份、所用技法 |
| 展览排期 | `exhibition` | 展项 | 展览名称、展期起止、参展作品 |
| 评级申报 | `review` | 申报材料 | 申报级别、技艺类别、推荐单位 |
| 传承经费 | `funding` | 经费记录 | 拨款来源、金额、用途说明 |
| 培训课程 | `training` | 课程 | 课程名称、授课师傅、学时安排 |
| 考核评估 | `assessment` | 考核记录 | 考核项目、参评学员、评分结果 |
| 媒体报道 | `media` | 报道记录 | 媒体名称、报道标题、发布时间 |
| 档案归档 | `archive` | 档案 | 档案分类、存放位置、密级标识 |
| 交流访问 | `exchange` | 交流记录 | 来访单位、交流主题、接待日期 |
| 技艺对比 | `comparison` | 对比记录 | 对比对象、差异要点、参考流派 |
| 原料采购 | `material` | 采购记录 | 原料名称、产地来源、采购数量 |
| 工具养护 | `tool_maintenance` | 养护记录 | 工具名称、养护方式、养护周期 |
| 成果发布 | `publish` | 发布记录 | 成果类型、发布平台、发布日期 |
| 社区推广 | `community` | 推广活动 | 活动名称、受众群体、举办日期 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
