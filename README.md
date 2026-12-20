# 双站动画榜

默认对 Bangumi 和 MyAnimeList 的站内评分等权取平均。网页可调整两站权重、按评分人数加权、搜索中日英文片名、筛选播出年份和起止日期，或按播出时间排序。个人权重只保存在自己的浏览器中。按人数加权时，每部动画将两站评分分别乘以各自评分人数，相加后除以两站评分人数之和。

日期筛选包含起始日和结束日，也可只填一端。如果条目只记录到月份或年份，只有整个已知月份或年份都落在选定区间内才会纳入结果。

候选取两站名次前 10,000 的并集。Bangumi 使用账户授权按名次区间抓取，覆盖普通和 R18 条目。MyAnimeList 按排名分页。用 [BangumiExtLinker](https://github.com/Rhilip/BangumiExtLinker) 的 ID 关联条目，排除非一对一映射、集数明显不符和没有双站评分的作品。榜单页面保留两站原分、评分人数和条目链接。

## 接入 MyAnimeList

1. 登录 MyAnimeList，在 [API 配置页](https://myanimelist.net/apiconfig) 选择 **Create ID**。应用名可填 `双站动画榜`，用途填写个人动画评分排行榜。若表单要求填写主页或回调 URL，可填本项目的 Pages URL `https://genlier.github.io/anime-scoreboard/`。本项目只请求公开评分，不使用用户登录回调。
2. 在 GitHub 仓库进入 [Settings → Secrets and variables → Actions](https://github.com/genlier/anime-scoreboard/settings/secrets/actions)，创建同名为 `MAL_CLIENT_ID` 的 **Repository secret**，将 MyAnimeList 显示的 Client ID 填入值。流程无需 Client Secret。

## 接入 Bangumi

1. 登录 Bangumi，在 [个人访问令牌页](https://next.bgm.tv/demo/access-token) 创建令牌。使用本身有 R18 查询权限的账号。
2. 在同一 GitHub Actions Secrets 页面创建 `BANGUMI_ACCESS_TOKEN`，粘贴令牌本身。
3. 打开 [更新动画榜并发布网页](https://github.com/genlier/anime-scoreboard/actions/workflows/publish.yml)，点击 **Run workflow**。任务会先检查令牌能否查到 R18 条目。

GitHub Actions 每周一在北京时间 10:17 附近触发，也可手动运行。候选抓完后，两站分别分批补查另一站的评分，每个来源维持单个抓取线程。刷新成功后发布到 [GitHub Pages](https://genlier.github.io/anime-scoreboard/)。抓取失败时保留上次发布的数据。GitHub 的实际触发时间可能晚于计划时间。

## 本地预览

在项目目录执行 `python -m http.server 8765 --bind 127.0.0.1 --directory site`，再打开 `http://127.0.0.1:8765`。需要在本机刷新评分时，在当前终端设置 `MAL_CLIENT_ID` 和 `BANGUMI_ACCESS_TOKEN` 后运行 `python update.py`。本机刷新会改写 `site/data.json`，提交代码前检查是否有意包含该快照。
